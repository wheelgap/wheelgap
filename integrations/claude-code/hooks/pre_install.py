"""Warn about wheel gaps before a simple dependency install. Never run or block the install."""

from __future__ import annotations

import configparser
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path

TIME_LIMIT = 20
INSTALLERS = (("uv", "add"), ("uv", "pip", "install"), ("pip", "install"), ("poetry", "add"), ("pdm", "add"))
SPEC = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?:==[A-Za-z0-9][A-Za-z0-9._+-]*)?")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+!-]*")
PYTHON = re.compile(r"[0-9]+\.[0-9]+t?|next(?:-t)?")
PLATFORM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
INDEX_KEYS = {"index", "sources", "index-url", "extra-index-url", "find-links", "no-index", "default-index", "source"}
INCOMPLETE = "wheelgap: dependency check did not finish; wheel compatibility is not confirmed."
TIMED_OUT = "wheelgap: dependency check did not finish within 20 seconds; wheel compatibility is not confirmed."


def packages(command: object) -> list[str]:
    """Only a literal install command and literal specs, not a shell program."""
    if not isinstance(command, str) or any(ch.isspace() and ch not in " \t" for ch in command):
        return []
    words = command.split()
    for prefix in INSTALLERS:
        if tuple(words[: len(prefix)]) != prefix:
            continue
        specs = []
        for word in words[len(prefix) :]:
            if len(word) > 2 and word[0] in "'\"" and word[-1] == word[0]:
                word = word[1:-1]
            if not SPEC.fullmatch(word):
                return []
            specs.append(word)
        return list(dict.fromkeys(specs))
    return []


def table(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("not a table")
    return value


def read_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}


def custom_index() -> bool:
    """Do not send names from an alternate or offline installer configuration to PyPI."""
    if any(
        os.environ.get(key)
        for key in (
            "PIP_EXTRA_INDEX_URL",
            "PIP_FIND_LINKS",
            "PIP_NO_INDEX",
            "PIP_CONFIG_FILE",
            "UV_INDEX",
            "UV_EXTRA_INDEX_URL",
            "UV_FIND_LINKS",
            "UV_NO_INDEX",
            "UV_OFFLINE",
            "UV_CONFIG_FILE",
            "WHEELGAP_INDEX_URL",
            "PDM_PYPI_URL",
            "PDM_PYPI_PASSWORD",
        )
    ):
        return True
    return any(
        os.environ.get(key, "").rstrip("/") not in ("", "https://pypi.org/simple")
        for key in ("PIP_INDEX_URL", "UV_INDEX_URL", "UV_DEFAULT_INDEX")
    )


def index_settings(config: dict) -> bool:
    """Look for index settings in installer config, including nested or dotted tables."""
    return any(
        key.split(".")[0] in INDEX_KEYS | {"pypi", "repositories"}
        or (isinstance(value, dict) and index_settings(value))
        for key, value in config.items()
    )


def configured_index(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        if path.suffix == ".toml":
            return index_settings(read_toml(path))
        parser = configparser.RawConfigParser()
        with path.open(encoding="utf-8-sig") as stream:
            parser.read_file(stream)
        return any(
            INDEX_KEYS.intersection(settings)
            for settings in [parser.defaults(), *(parser[section] for section in parser.sections())]
        )
    except (OSError, ValueError, configparser.Error):
        # Unreadable config cannot establish that a name is public.
        return True


def external_config(root: Path) -> bool:
    home = Path.home()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    paths = [
        Path("/etc/pip.conf"),
        Path("/etc/uv/uv.toml"),
        home / ".pip/pip.conf",
        home / "Library/Application Support/pip/pip.conf",
        home / "Library/Application Support/pypoetry/config.toml",
        xdg / "pip/pip.conf",
        xdg / "uv/uv.toml",
        xdg / "pdm/config.toml",
        xdg / "pypoetry/config.toml",
        root / "pdm.toml",
        root / "poetry.toml",
    ]
    for directory in os.environ.get("XDG_CONFIG_DIRS", "/etc/xdg").split(os.pathsep):
        if directory:
            paths.extend(Path(directory) / name for name in ("pip/pip.conf", "uv/uv.toml", "pdm/config.toml"))
    for key in ("APPDATA", "PROGRAMDATA", "VIRTUAL_ENV", "CONDA_PREFIX"):
        if directory := os.environ.get(key):
            paths.extend(
                Path(directory) / name
                for name in (
                    "pip/pip.ini",
                    "pip.ini",
                    "pip.conf",
                    "uv/uv.toml",
                    "pypoetry/config.toml",
                    "pdm/config.toml",
                )
            )
    return any(configured_index(path) for path in paths)


def project(cwd: Path) -> tuple[Path, dict] | None:
    """Nearest project, refusing known alternate indexes and unreadable configuration."""
    if custom_index():
        return None
    root = cwd
    config: dict | None = None
    # Check ancestors too: uv workspaces and inherited config can name a private index.
    for folder in (cwd, *cwd.parents):
        uv = read_toml(folder / "uv.toml")
        if INDEX_KEYS.intersection(uv) or INDEX_KEYS.intersection(table(uv.get("pip", {}))):
            return None
        path = folder / "pyproject.toml"
        if path.is_file():
            tools = table(read_toml(path).get("tool", {}))
            for installer in ("uv", "poetry", "pdm"):
                settings = table(tools.get(installer, {}))
                if INDEX_KEYS.intersection(settings) or INDEX_KEYS.intersection(table(settings.get("pip", {}))):
                    return None
            wheelgap = table(tools.get("wheelgap", {}))
            if any(
                wheelgap.get(key)
                for key in (
                    "index-url",
                    "offline",
                    "no-cache",
                    "online",
                    "pyodide-lock",
                    "notes",
                    "conda-forge",
                    "piwheels",
                    "fix",
                    "build-info",
                )
            ):
                return None
            if config is None:
                root, config = folder, wheelgap
        if config is None and (folder / ".git").exists():
            root, config = folder, {}
    # The installers can also take their indexes from machine/user configuration.
    if external_config(root):
        return None
    return root, config or {}


def strings(value: object, pattern: re.Pattern) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return []
    items = [part.strip() for item in value for part in item.split(",")]
    return list(dict.fromkeys(items)) if all(pattern.fullmatch(item) for item in items) else []


def target_args(config: dict) -> list[str]:
    pythons, platforms = strings(config.get("python"), PYTHON), strings(config.get("targets"), PLATFORM)
    if not pythons or not platforms:
        return []
    args = [item for python in pythons for item in ("-p", python)]
    args += ["-t", ",".join(platforms)]
    for key, pattern in (
        ("glibc", r"[0-9]+\.[0-9]+"),
        ("musl", r"[0-9]+\.[0-9]+"),
        ("macos", r"[0-9]+\.[0-9]+"),
        ("ios", r"[0-9]+\.[0-9]+"),
        ("android-api", r"[0-9]+"),
        ("distro", r"[A-Za-z0-9_.-]+"),
    ):
        if key in config:
            value = str(config[key])
            if not re.fullmatch(pattern, value) or value.startswith("-"):
                return []
            args.extend(("--" + key, value))
    return args


def query(args: list[str], cwd: Path, deadline: float) -> dict:
    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired("wheelgap", TIME_LIMIT)
    # Do not use a project's uv tool/index config to fetch and execute the checker itself.
    result = subprocess.run(
        ["uvx", "--no-config", "wheelgap@latest", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=left,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise ValueError("wheelgap failed")
    report = table(json.loads(result.stdout))
    if "error" in report:
        raise ValueError("wheelgap failed")
    return report


def warnings(report: dict) -> list[str]:
    """One line per package, including each affected Python/platform and any newer wheel suggestion."""
    targets = {}
    for target in report["targets"]:
        python, platform = target["python"], target["platform"]
        if (
            isinstance(python, str)
            and isinstance(platform, str)
            and PYTHON.fullmatch(python)
            and PLATFORM.fullmatch(platform)
        ):
            targets[target["label"]] = f"Python {python} on {platform}"
    lines: dict[str, list[str]] = {}
    unknown = False
    for package in report["packages"]:
        name, version = package["name"], package["version"]
        if (
            not isinstance(name, str)
            or not NAME.fullmatch(name)
            or not isinstance(version, str)
            or not VERSION.fullmatch(version)
        ):
            unknown = True
            continue
        groups: dict[str | None, list[str]] = {}
        for label, status in table(package["results"]).items():
            if status == "unknown":
                unknown = True
            if status not in ("source", "missing"):
                continue
            if label not in targets:
                unknown = True
                continue
            suggestion = table(package.get("suggest", {})).get(label)
            if not isinstance(suggestion, str) or not VERSION.fullmatch(suggestion):
                suggestion = None
            groups.setdefault(suggestion, []).append(targets[label])
        if groups:
            parts = []
            for suggestion, affected in groups.items():
                part = "no wheel for " + ", ".join(affected)
                if suggestion:
                    part += f"; {suggestion} has one"
                parts.append(part)
            lines.setdefault(name, []).append(f"{version}: " + "; ".join(parts))
    result = [f"{name} {'; '.join(parts)}" for name, parts in lines.items()]
    if unknown:
        result.append(INCOMPLETE)
    return result


def check(event: dict) -> list[str]:
    deadline = time.monotonic() + TIME_LIMIT
    if event.get("tool_name") != "Bash":
        return []
    tool_input = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return []
    specs = packages(tool_input.get("command"))
    cwd = event.get("cwd")
    if not specs or not isinstance(cwd, str) or not Path(cwd).is_dir():
        return []
    found = project(Path(cwd))
    if found is None:
        return []
    root, config = found
    if not config.get("python") or not config.get("targets"):
        discovered = query(["--suggest-targets", str(root), "--json"], root, deadline)
        # An unreadable input can hide a deployment target; do not turn a partial suggestion into certainty.
        if discovered.get("unreadable"):
            return []
        config = table(discovered.get("config", {})) | {key: value for key, value in config.items() if value}
    args = target_args(config)
    if not args:
        return []
    report = query([*specs, *args, "--deps", "--explain", "--suggest", "--json"], root, deadline)
    return warnings(report)


def main() -> int:
    try:
        lines = check(table(json.load(sys.stdin)))
    except subprocess.TimeoutExpired:
        lines = [TIMED_OUT]
    except Exception:  # a hook failure must not deny the install or expose the command in a traceback
        lines = [INCOMPLETE]
    if lines:
        print(
            json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "\n".join(lines)}})
        )
    # Do not set permissionDecision or change the tool's input; ordinary permission checks still apply.
    return 0


if __name__ == "__main__":
    sys.exit(main())
