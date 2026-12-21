"""Warn about wheel gaps before a simple dependency install. Never run or block the install."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import hook_common as shared

INSTALLERS = (("uv", "add"), ("uv", "pip", "install"), ("pip", "install"), ("poetry", "add"), ("pdm", "add"))
SPEC = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:==[A-Za-z0-9][A-Za-z0-9._+-]*)?")
# Only flags that leave the requested package specs unchanged, at the installer level that accepts them.
PIP_FLAGS = {"-U", "--upgrade", "-q", "--quiet"}
UV_ADD_VALUES = {"--group", "--optional"}
CD_PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*/?")


def literal(word: str) -> str:
    if len(word) > 2 and word[0] in "'\"" and word[-1] == word[0]:
        return word[1:-1]
    return word


def packages(command: object) -> list[str]:
    """Only a literal install, with a small installer-specific flag allowlist."""
    if not isinstance(command, str) or any(ch.isspace() and ch not in " \t" for ch in command):
        return []
    words = command.split()
    for prefix in INSTALLERS:
        if tuple(words[: len(prefix)]) != prefix:
            continue
        specs = []
        rest = iter(words[len(prefix) :])
        for word in rest:
            if prefix == ("uv", "add"):
                if word == "--dev":
                    continue
                flag, equals, value = word.partition("=")
                if flag in UV_ADD_VALUES:
                    value = literal(value if equals else next(rest, ""))
                    if not shared.NAME.fullmatch(value):
                        return []
                    continue
            if prefix in (("pip", "install"), ("uv", "pip", "install")) and word in PIP_FLAGS:
                continue
            word = literal(word)
            if not SPEC.fullmatch(word):
                return []
            specs.append(word)
        return list(dict.fromkeys(specs))
    return []


def install(command: object) -> tuple[str | None, list[str]]:
    """Recognise one optional literal cd DIR && prefix; never interpret a shell program."""
    if not isinstance(command, str) or any(ch.isspace() and ch not in " \t" for ch in command):
        return None, []
    words = command.split(maxsplit=3)
    if words and words[0] == "cd":
        if len(words) != 4 or words[2] != "&&":
            return None, []
        folder = words[1]
        if (
            not CD_PATH.fullmatch(folder)
            or folder.startswith("-")
            or ".." in folder.split("/")
            or os.environ.get("CDPATH")
        ):
            return None, []
        return folder, packages(words[3])
    return None, packages(command)


def warnings(report: dict) -> list[str]:
    """One line per package, including each affected Python/platform and any newer wheel suggestion."""
    targets = {}
    for target in report["targets"]:
        python, platform = target["python"], target["platform"]
        if (
            isinstance(python, str)
            and isinstance(platform, str)
            and shared.PYTHON.fullmatch(python)
            and shared.PLATFORM.fullmatch(platform)
        ):
            targets[target["label"]] = f"Python {python} on {platform}"
    lines: dict[str, list[str]] = {}
    unknown = False
    for package in report["packages"]:
        name, version = package["name"], package["version"]
        if (
            not isinstance(name, str)
            or not shared.NAME.fullmatch(name)
            or not isinstance(version, str)
            or not shared.VERSION.fullmatch(version)
        ):
            unknown = True
            continue
        groups: dict[str | None, list[str]] = {}
        parent: str | None = None
        for label, status in shared.table(package["results"]).items():
            if status == "unknown":
                unknown = True
            if status not in ("source", "missing"):
                continue
            if label not in targets:
                unknown = True
                continue
            suggestion = shared.table(package.get("suggest", {})).get(label)
            if not isinstance(suggestion, str) or not shared.VERSION.fullmatch(suggestion):
                suggestion = None
            # `direct` names, per target, the installed packages that bring a dependency in. The package that requires
            # it may pin it (pydantic pins pydantic-core exactly), so a newer release of it alone can't be promised:
            # name what brings it in instead.
            brought_by = (package.get("direct") or {}).get(label) if isinstance(package.get("direct"), dict) else None
            if isinstance(brought_by, list) and brought_by:
                suggestion = None
                names = [n for n in brought_by if isinstance(n, str) and shared.NAME.fullmatch(n) and n != name]
                if names:
                    parent = ", ".join(names)
            groups.setdefault(suggestion, []).append(targets[label])
        if groups and parent:
            name_shown = f"{name} (needed by {parent})"
        else:
            name_shown = name
        if groups:
            parts = []
            for suggestion, affected in groups.items():
                part = "no wheel for " + ", ".join(affected)
                if suggestion:
                    part += f"; {suggestion} has one"
                parts.append(part)
            lines.setdefault(name_shown, []).append(f"{version}: " + "; ".join(parts))
    result = [f"{name} {'; '.join(parts)}" for name, parts in lines.items()]
    if unknown:
        result.append(shared.INCOMPLETE)
    return result


def check(event: dict) -> list[str]:
    deadline = time.monotonic() + shared.TIME_LIMIT
    if event.get("tool_name") != "Bash":
        return []
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return []
    folder, specs = install(tool_input.get("command"))
    cwd = event.get("cwd")
    if not specs or not isinstance(cwd, str) or not Path(cwd).is_dir():
        return []
    if shared.tomllib is None:
        return [shared.OLD_PYTHON]
    directory = Path(cwd).resolve()
    found = shared.project(directory)
    if found is None:
        return []
    root, config = found
    if folder is not None:
        # Resolve symlinks before checking the boundary; a directory outside the project is not our input.
        try:
            target = (directory / folder).resolve(strict=True)
        except (OSError, RuntimeError):
            return []
        if not target.is_dir() or not target.is_relative_to(root.resolve()):
            return []
        found = shared.project(target)
        if found is None or shared.external_config(target):
            return []
        root, config = found
        directory = target
    # wheelgap reads an argument that names a file or folder as an input, not a package: `pip install docker` beside
    # a docker/ folder would check that folder's requirements. pip and uv read it as a name, so leave those out.
    specs = [s for s in specs if not any((base / s.split("==")[0]).exists() for base in (root, directory))]
    if not specs:
        return []
    if not config.get("python") or not config.get("targets"):
        discovered = shared.query(["--suggest-targets", str(root), "--json"], root, deadline)
        # An unreadable input can hide a deployment target; do not turn a partial suggestion into certainty.
        if discovered.get("unreadable"):
            return []
        config = shared.table(discovered.get("config", {})) | {key: value for key, value in config.items() if value}
    args = shared.target_args(config)
    if not args:
        return []
    # From the project root, as for a plain command there: wheelgap reads the rest of [tool.wheelgap] (ignore,
    # advisory) from its working directory's pyproject.toml, and a subfolder with none of its own has to keep them.
    report = shared.query([*specs, *args, "--deps", "--explain", "--suggest", "--json"], root, deadline)
    return warnings(report)


def main() -> int:
    try:
        lines = check(shared.table(json.load(sys.stdin)))
    except subprocess.TimeoutExpired:
        lines = [shared.TIMED_OUT]
    except Exception:  # a hook failure must not deny the install or expose the command in a traceback
        lines = [shared.INCOMPLETE]
    if lines:
        print(
            json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "\n".join(lines)}})
        )
    # Do not set permissionDecision or change the tool's input; ordinary permission checks still apply.
    return 0


if __name__ == "__main__":
    sys.exit(main())
