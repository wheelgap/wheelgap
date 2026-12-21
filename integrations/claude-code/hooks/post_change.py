"""Report new wheel gaps after dependency changes. Never execute or block the agent's tool."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import hook_common as shared

TIME_LIMIT = shared.TIME_LIMIT
CONFIG_FILES = ("pyproject.toml", ".python-version", "uv.toml", "Dockerfile", "pdm.toml", "poetry.toml", "Pipfile")
LOCKFILES = ("uv.lock", "pylock.toml", "poetry.lock", "pdm.lock", "Pipfile.lock", "requirements.lock")
REQUIREMENTS = re.compile(r"requirements[A-Za-z0-9_.-]*\.(?:txt|in|lock)")
SAFE_PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
MAX_INPUTS = 32
MAX_FILE = 4 * 1024 * 1024
MAX_STATE = 64 * 1024
GAPS = {"source", "missing"}
PYPI = "https://pypi.org/simple"
# A Dockerfile that installs from another index or configures one: its names may not be PyPI's.
DOCKER_INDEX = re.compile(
    rb"index-url|find-links|--index\b|--default-index\b|PIP_INDEX|PIP_EXTRA_INDEX|PIP_FIND_LINKS|PIP_CONFIG_FILE"
    rb"|pip\.conf|UV_INDEX|UV_DEFAULT_INDEX|UV_EXTRA_INDEX|UV_FIND_LINKS|UV_CONFIG_FILE"
    rb"|PDM_PYPI_URL|PDM_SOURCE|POETRY_REPOSITORIES|POETRY_SOURCE|poetry\s+source\s+add"
    # pip's short -i/-f, only before a URL: a bare -i would match `sed -i` and switch the hook off almost everywhere.
    rb"|(?:^|\s)-[if]\s*=?\s*['\"]?[a-z][a-z0-9+.-]*://",
    re.IGNORECASE,
)
OPT_OUT = ("0", "false", "no", "off")
STATE_DAYS = 30
NOT_COMPARED = (
    "wheelgap: some targets weren't compared (the input doesn't cover them); "
    "wheel compatibility there is not confirmed."
)


def git(root: Path, deadline: float, *args: str, optional: bool = False) -> bytes | None:
    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired("git", TIME_LIMIT)
    done = subprocess.run(["git", *args], cwd=root, capture_output=True, check=False, timeout=left)
    if done.returncode:
        if optional:
            return None
        raise ValueError("git failed")
    return done.stdout


def input_name(name: str) -> bool:
    path = Path(name)
    if not SAFE_PATH.fullmatch(name) or ".." in path.parts:
        return False
    if len(path.parts) == 1:
        return (
            name in LOCKFILES
            or bool(REQUIREMENTS.fullmatch(name))
            or (name.startswith("pylock.") and name.endswith(".toml"))
        )
    return (
        len(path.parts) == 2
        and path.parts[0] == "requirements"
        and path.suffix in (".txt", ".in", ".lock")
        and not path.stem.lower().startswith(("constraint", "readme", "license", "licence", "notice"))
    )


def tracked_inputs(root: Path, deadline: float) -> list[str]:
    raw = git(
        root,
        deadline,
        "ls-files",
        "-z",
        "--",
        *LOCKFILES,
        ":(glob)requirements*.txt",
        ":(glob)requirements*.in",
        ":(glob)requirements*.lock",
        ":(glob)pylock.*.toml",
        ":(glob)requirements/*.txt",
        ":(glob)requirements/*.in",
        ":(glob)requirements/*.lock",
    )
    names = sorted({name for name in raw.decode("utf-8").split("\0") if input_name(name)})
    if len(names) > MAX_INPUTS:
        raise ValueError("too many inputs")
    return names


def old_files(root: Path, head: str, names: list[str], deadline: float) -> dict[str, bytes | None]:
    """Read size-bounded tracked regular files with git show against the checked HEAD."""
    listing = git(root, deadline, "ls-tree", "-r", "-l", "-z", head, "--", *names)
    result: dict[str, bytes | None] = dict.fromkeys(names)
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, raw_name = entry.split(b"\t", 1)
        mode, kind, _, size = metadata.split()
        name = raw_name.decode("utf-8")
        if name not in result or mode not in (b"100644", b"100755") or kind != b"blob" or int(size) > MAX_FILE:
            raise ValueError("unsupported baseline input")
        result[name] = git(root, deadline, "show", f"{head}:{name}")
    return result


def current_file(root: Path, name: str) -> bytes | None:
    path = root / name
    if any(part.is_symlink() for part in (path, *path.parents) if part != root and part.is_relative_to(root)):
        raise ValueError("symlink input")
    if not path.resolve().is_relative_to(root):
        raise ValueError("outside project")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > MAX_FILE:
        raise ValueError("unsupported input")
    with path.open("rb") as stream:
        data = stream.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("large input")
    return data


def toml(data: bytes | None) -> dict:
    return shared.tomllib.loads(data.decode("utf-8-sig")) if data is not None else {}


def public_url(value: object) -> bool:
    return isinstance(value, str) and value.rstrip("/") == PYPI


def public_input(name: str, data: bytes | None) -> bool:
    """Conservative input screening before diff can make any index lookup."""
    if data is None:
        return False
    if REQUIREMENTS.fullmatch(Path(name).name) or name.startswith("requirements/"):
        # Includes, constraints, arbitrary URLs, options and unpinned ranges need more context.
        lines = [line.split("#", 1)[0].strip() for line in data.decode("utf-8-sig").splitlines()]
        return any(lines) and all(
            not line or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*==[A-Za-z0-9][A-Za-z0-9._+!-]*", line)
            for line in lines
        )
    if name == "Pipfile.lock":
        lock = shared.table(json.loads(data))
        sources = shared.table(lock.get("_meta", {})).get("sources", [])
        if not sources or not all(public_url(source.get("url")) for source in sources):
            return False
        indexes = {source["name"] for source in sources}
        return all(
            not any(key in package for key in ("git", "hg", "svn", "bzr", "path", "file", "editable"))
            and ("index" not in package or package["index"] in indexes)
            for section, packages in lock.items()
            if section != "_meta"
            for package in shared.table(packages).values()
        )
    lock = toml(data)
    packages = lock.get("packages" if name.startswith("pylock.") else "package")
    if not isinstance(packages, list) or not packages:
        return False
    for package in packages:
        package = shared.table(package)
        source = package.get("source")
        if name == "uv.lock":
            if source in ({"virtual": "."}, {"editable": "."}):
                continue
            if not isinstance(source, dict) or set(source) != {"registry"} or not public_url(source["registry"]):
                return False
        elif name.startswith("pylock."):
            if not public_url(package.get("index")) or any(key in package for key in ("vcs", "directory", "archive")):
                return False
        elif name == "poetry.lock":
            if source is not None and (
                not isinstance(source, dict) or source.get("type") != "legacy" or not public_url(source.get("url"))
            ):
                return False
        elif name == "pdm.lock":
            if any(key in package for key in ("git", "hg", "svn", "bzr", "path", "url", "file", "source", "index")):
                return False
        else:
            return False
    # Refuse any alternate URL embedded in the supported lock formats. The CLI's
    # own per-package provenance checks still govern fix advice.
    return all(
        url.startswith(("https://pypi.org/", "https://files.pythonhosted.org/"))
        for url in re.findall(r"https?://[^\s\"'<>]+", data.decode("utf-8-sig"))
    )


def safe_side(files: dict[str, bytes | None]) -> bool:
    if not shared.safe_config(toml(files["pyproject.toml"]), toml(files["uv.toml"])):
        return False
    if any(shared.index_settings(toml(files[name])) for name in ("pdm.toml", "poetry.toml")):
        return False
    if files["Dockerfile"] is not None and DOCKER_INDEX.search(files["Dockerfile"]):
        return False
    pipfile = toml(files["Pipfile"])
    return all(public_url(source.get("url")) for source in pipfile.get("source", []))


def state_path(root: Path, session: str) -> Path:
    # Store hashes and gap identities, never the project's files, in the user's cache.
    key = hashlib.sha256((str(root) + "\0" + session).encode("utf-8")).hexdigest()
    return Path.home() / ".cache" / "wheelgap" / "post-tool-use" / f"{key}.json"


def load_state(path: Path) -> dict:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_STATE:
            return {}
        with path.open(encoding="utf-8") as stream:
            return shared.table(json.loads(stream.read(MAX_STATE + 1)))
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    data = json.dumps(state)
    if len(data) > MAX_STATE:
        return
    temporary = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.parent.is_symlink():
            return
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        temporary.replace(path)
        cutoff = time.time() - STATE_DAYS * 86400
        for stale in path.parent.glob("*.json"):
            if stale != path and stale.stat().st_mtime < cutoff:
                stale.unlink(missing_ok=True)
    except OSError:
        pass  # caching is optional; never interfere with the edit
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def fingerprint(head: str, files: dict[str, bytes | None]) -> str:
    values = {name: None if data is None else hashlib.sha256(data).hexdigest() for name, data in files.items()}
    return hashlib.sha256(json.dumps([head, values], sort_keys=True).encode()).hexdigest()


def python_values(data: bytes | None) -> list[str]:
    return shared.strings(data.decode("utf-8").splitlines(), shared.PYTHON) if data else []


def target_options(
    root: Path, config: dict, old: dict[str, bytes | None], new: dict[str, bytes | None], deadline: float
) -> list[str] | None:
    explicit_python = shared.strings(config.get("python"), shared.PYTHON)
    explicit_platforms = shared.strings(config.get("targets"), shared.PLATFORM)
    if ("python" in config and not explicit_python) or ("targets" in config and not explicit_platforms):
        return None
    local_python = python_values(new[".python-version"])
    if not explicit_python or not explicit_platforms:
        discovered = shared.query(["--suggest-targets", str(root), "--json"], root, deadline)
        if discovered.get("unreadable"):
            return None
        config = shared.table(discovered.get("config", {})) | config
        # Only a changed .python-version replaces the Pythons found in CI and Dockerfiles; an unchanged one
        # would hide gaps on the Pythons the project deploys and tests on.
        if (
            not explicit_python
            and local_python
            and old["Dockerfile"] == new["Dockerfile"]
            and (
                old[".python-version"] != new[".python-version"]
                or not shared.strings(config.get("python"), shared.PYTHON)
            )
        ):
            config["python"] = local_python
    args = shared.target_args(config)
    if not args:
        return None

    # The diff can compare old and new Python versions itself; passing -p would flatten the move.
    old_config = shared.table(shared.table(toml(old["pyproject.toml"]).get("tool", {})).get("wheelgap", {}))
    old_python = shared.strings(old_config.get("python"), shared.PYTHON)
    if "python" in old_config and not old_python:
        return None
    old_python = old_python or python_values(old[".python-version"])
    new_python = explicit_python or local_python
    docker_changed = old["Dockerfile"] != new["Dockerfile"]
    if docker_changed:
        if old["Dockerfile"] is None or new["Dockerfile"] is None:
            return None
        # Explicit project settings take precedence. If the image supplies the platform,
        # don't silently compare a guessed matrix or mask an Alpine/Debian move.
        if not explicit_platforms and len(shared.strings(config.get("targets"), shared.PLATFORM)) != 1:
            return None
        if not explicit_python and len(shared.strings(config.get("python"), shared.PYTHON)) != 1:
            return None
        omit = set()
        if not explicit_python:
            omit.add("-p")
        if not explicit_platforms:
            omit.add("-t")
        args = [
            part
            for flag, value in zip(args[::2], args[1::2], strict=True)
            if flag not in omit
            for part in (flag, value)
        ]
        return [*args, "--dockerfile", "Dockerfile"]

    if old_python and new_python and old_python != new_python:
        args = [
            part for flag, value in zip(args[::2], args[1::2], strict=True) if flag != "-p" for part in (flag, value)
        ]
    elif old[".python-version"] != new[".python-version"] and not explicit_python:
        return None  # neither a runtime default nor a one-sided guess is a baseline
    return args


def gap_cells(report: dict) -> dict[tuple[str, str, str, str], str]:
    """Read only proven new/source regressions, never raw output or suggested shell commands. For a dependency, name
    the packages that bring it in instead of an upgrade, as the pre-install hook does: its upgrade can need theirs."""
    targets = {}
    for target in report["targets"]:
        python, platform = target["python"], target["platform"]
        if (
            isinstance(python, str)
            and shared.PYTHON.fullmatch(python)
            and isinstance(platform, str)
            and shared.PLATFORM.fullmatch(platform)
        ):
            targets[target["label"]] = f"Python {python} on {platform}"
    cells = {}
    for kind in ("new", "worse"):
        for entry in report[kind]:
            name = entry["name"]
            versions = entry["versions" if kind == "new" else "new_versions"]
            if not isinstance(name, str) or len(name) > 100 or not shared.NAME.fullmatch(name):
                continue
            if (
                not isinstance(versions, list)
                or not versions
                or not all(isinstance(v, str) and len(v) <= 80 and shared.VERSION.fullmatch(v) for v in versions)
            ):
                continue
            version = ", ".join(versions)
            direct = shared.table(entry.get("direct", {}))
            for label, cell in shared.table(entry["targets"]).items():
                status = cell.get("status" if kind == "new" else "new_status")
                if status not in GAPS or label not in targets:
                    continue
                if kind == "worse" and cell.get("old_status") not in ("wheel", "bundled", "n/a", "source"):
                    continue
                target = targets[label]
                line = f"{name} {version}: {status} on {target}"
                parents = direct.get(label)
                if parents:
                    shown = [p for p in parents if isinstance(p, str) and len(p) <= 100 and shared.NAME.fullmatch(p)]
                    if len(shown) != len(parents):
                        continue  # don't report a dependency without naming what brings it in
                    line += f" (needed by {', '.join(shown)})"
                fix = cell.get("fix")
                if isinstance(fix, dict) and not parents:
                    upgrade = fix.get("version")
                    if (
                        fix.get("kind") == "upgrade"
                        and isinstance(upgrade, str)
                        and len(upgrade) <= 80
                        and shared.VERSION.fullmatch(upgrade)
                        and not fix.get("prerelease")
                        and not fix.get("exclude_newer")
                        and not fix.get("constraint")
                        # None means a project requirement holds the release back in a way wheelgap can't name.
                        and fix.get("edits") == []
                    ):
                        line += f"; upgrade to {upgrade} (has a wheel)"
                cells[name, version, target, status] = line
    return cells


def check(event: dict) -> list[str]:
    deadline = time.monotonic() + TIME_LIMIT
    if os.environ.get("WHEELGAP_POST_TOOL_USE", "").strip().lower() in OPT_OUT or shared.tomllib is None:
        return []
    tool = event.get("tool_name")
    cwd, session = event.get("cwd"), event.get("session_id")
    if tool not in ("Edit", "Write", "Bash") or not isinstance(cwd, str) or not isinstance(session, str):
        return []
    if not session or len(session) > 200 or not Path(cwd).is_dir():
        return []
    if any(
        os.environ.get(key)
        for key in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_COMMON_DIR",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        )
    ):
        return []
    directory = Path(cwd).resolve()
    if tool in ("Edit", "Write"):
        path = shared.table(event.get("tool_input", {})).get("file_path")
        if not isinstance(path, str):
            return []
        candidate = Path(path)
        if candidate.name not in CONFIG_FILES and not (
            input_name(candidate.name) or input_name("requirements/" + candidate.name)
        ):
            return []
        edited = (directory / path).resolve()
        if not edited.is_relative_to(directory):
            return []
        directory = edited.parent.parent if edited.parent.name == "requirements" else edited.parent
    found = shared.project(directory)
    if found is None:
        return []
    root, config = found
    prefix = git(root, deadline, "rev-parse", "--show-prefix", optional=True)
    if prefix is None or prefix.strip():
        return []  # nested projects need their own baseline, not the repository root's
    if tool in ("Edit", "Write") and not edited.is_relative_to(root):
        return []
    raw_head = git(root, deadline, "rev-parse", "--verify", "HEAD", optional=True)
    if raw_head is None:
        return []
    head = raw_head.decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
        return []
    inputs = tracked_inputs(root, deadline)
    if not inputs:
        return []
    names = [*CONFIG_FILES, *inputs]
    new = {name: current_file(root, name) for name in names}
    path = state_path(root, session)
    mark = fingerprint(head, new)
    previous = load_state(path)
    # A timed-out check gets one retry. Anything else is checked once per state of the files, finished or not, so a
    # check that can't finish doesn't run again (and say so again) after every tool call.
    retry = previous.get("retry") is True and previous.get("fingerprint") == mark
    if previous.get("fingerprint") == mark and not retry:
        return []
    prior = previous.get("gaps", []) if previous.get("head") == head else []
    seen = (
        {
            tuple(item)
            for item in prior
            if isinstance(item, list) and len(item) == 4 and all(isinstance(part, str) for part in item)
        }
        if isinstance(prior, list)
        else set()
    )

    def remember(gaps: list, timed_out: bool = False) -> None:
        save_state(path, {"head": head, "fingerprint": mark, "gaps": gaps, "retry": timed_out and not retry})

    # Until a changed public input is being compared, a failure stays silent: nothing was going to be reported.
    started = False
    cells: dict[tuple[str, str, str, str], str] = {}
    try:
        old = old_files(root, head, names, deadline)
        if old == new:
            remember([])
            return []
        if not safe_side(old) or not safe_side(new):
            remember(sorted(seen))
            return []
        config_changed = any(old[name] != new[name] for name in CONFIG_FILES)
        candidates = [
            name
            for name in inputs
            if (config_changed or old[name] != new[name]) and old[name] is not None and new[name] is not None
        ]
        if not candidates or any(
            not public_input(name, old[name]) or not public_input(name, new[name]) for name in candidates
        ):
            remember(sorted(seen))
            return []
        started = True
        options = target_options(root, config, old, new, deadline)
        if options is None:
            remember(sorted(seen))
            return []
        incomplete = False
        skipped_targets = False
        expired = False
        with tempfile.TemporaryDirectory(prefix="wheelgap-before-") as tmp:
            baseline = Path(tmp)
            # Keep the old configuration beside the old input, just as the diff CLI does
            # for REF:PATH. Do not use the changed pyproject as the old side's settings.
            for name in CONFIG_FILES:
                if old[name] is not None:
                    (baseline / name).write_bytes(old[name])
            if "--dockerfile" in options:
                options += ["--old-dockerfile", str(baseline / "Dockerfile")]
            for name in candidates:
                # Requirements subdirectories may carry their own config; don't ignore it.
                if "/" in name and any((root / "requirements" / config_name).exists() for config_name in CONFIG_FILES):
                    continue
                old_path = baseline / name
                old_path.parent.mkdir(parents=True, exist_ok=True)
                old_path.write_bytes(old[name])
                args = ["diff", str(old_path), name, *options, "--json"]
                try:
                    report = shared.query(args, root, deadline)
                    if report.get("running_python"):
                        incomplete = True
                        continue
                    found = gap_cells(report)
                    incomplete |= bool(report.get("unchecked"))
                    skipped_targets |= bool(report.get("not_compared"))
                    if found:
                        # Only a regression needs the slower --fix lookup, and the gap stands without it.
                        try:
                            enriched = gap_cells(shared.query([*args, "--fix"], root, deadline))
                            found.update({key: enriched[key] for key in found.keys() & enriched.keys()})
                        except subprocess.TimeoutExpired:
                            expired = True
                            cells.update(found)
                            break
                        except (OSError, ValueError, KeyError, TypeError):
                            incomplete = True
                    cells.update(found)
                except subprocess.TimeoutExpired:
                    expired = True
                    break
                except (OSError, ValueError, KeyError, TypeError):
                    incomplete = True

        # If inputs changed during the check, do not cache or describe a stale result.
        if any(current_file(root, name) != data for name, data in new.items()):
            return []
        try:
            if git(root, deadline, "rev-parse", "--verify", "HEAD").decode().strip() != head:
                return []
            timed_out = False
        except subprocess.TimeoutExpired:
            # The optional fix lookup may have consumed the budget. The comparison
            # is still evidence against its immutable baseline, not against a later HEAD.
            timed_out = True
    except subprocess.TimeoutExpired:
        remember(sorted(seen), timed_out=True)
        return [shared.TIMED_OUT] if started else []
    except Exception:
        # Advisory: never pass on details, which could quote untrusted filenames or private data.
        remember(sorted(seen))  # gaps found but never reported must not count as seen
        return [shared.INCOMPLETE] if started else []
    fresh = [line for key, line in cells.items() if key not in seen]
    timed_out |= expired
    # A finished check's gaps replace the old ones, so a regression that was undone can be reported again.
    remember(sorted(seen | cells.keys()) if timed_out or incomplete else list(cells), timed_out=timed_out)
    lines = ["wheelgap: new or worsened wheel gaps compared with the checked HEAD:", *fresh[:12]] if fresh else []
    if len(fresh) > 12:
        lines.append(f"{len(fresh) - 12} more gap cells; run wheelgap diff for details.")
    if timed_out:
        lines.append(shared.TIMED_OUT)
    elif incomplete:
        lines.append(shared.INCOMPLETE)
    elif skipped_targets:
        lines.append(NOT_COMPARED)
    return lines


def main() -> int:
    try:
        lines = check(shared.table(json.load(sys.stdin)))
    except Exception:
        # Failing before a changed input was compared (no git, a symlinked or unsupported input, too many inputs):
        # there was nothing to report, and saying so after every tool call would only add noise.
        lines = []
    if lines:
        print(
            json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "\n".join(lines)}})
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
