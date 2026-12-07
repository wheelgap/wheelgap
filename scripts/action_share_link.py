"""The checker link the Action puts at the end of a public repository's job summary.

The link must rerun exactly this check on the repo checker page, or not be there at all. So it is built from
wheelgap's own `--json` report of the run (the targets it resolved from aliases, groups, `next`, `[tool.wheelgap]`,
`.python-version` or the runner's Python, and the file it read), in the query the page's `toQuery` builds
(wheelgap/tracker site/check/check-logic.mjs), and only when the page can check the same thing:

- a public repository on github.com, with the `share` input "true";
- args with at most one input and only -p/--python, -t/--target, --explain and -q/--quiet/--no-quiet, so no
  --dist, --dockerfile, `diff`, --glibc, --ignore, --extra or any other flag the page has no setting for;
- no [tool.wheelgap] setting other than python, targets and quiet beside the input;
- one file read, in a checkout of this same repository (its origin remote), which goes in `lock=`;
- every Python and platform one the page's queryTargets keeps, and the targets every Python on every platform.

`--check ARGS...` exits 0 when the inputs and args allow a link, so the step can skip the `--json` run otherwise.
`ARGS...` with that run's JSON on stdin prints the link, or nothing. It runs on the runner's own Python (3.9+).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

CHECK_URL = "https://wheelgap.github.io/tracker/check/"
SERVER = "https://github.com"
# check-logic.mjs PLATFORMS, and queryTargets' rule for a Python (PYTHONS are all 3.1x).
CHECKER_PLATFORMS = (
    "linux-x86_64",
    "linux-aarch64",
    "musl-x86_64",
    "musl-aarch64",
    "macos-arm64",
    "macos-x86_64",
    "win-amd64",
    "win-arm64",
)
CHECKER_PYTHON = re.compile(r"3\.1[0-9]t?")
VALUE_FLAGS = ("-p", "--python", "-t", "--target")
PLAIN_FLAGS = ("--explain", "-q", "--quiet", "--no-quiet")
CONFIG_KEYS = ("python", "targets", "quiet")
REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")


def enabled(environ) -> bool:
    """A public github.com repository with share on (the step passes `github.*` values through env)."""
    return (
        environ.get("WHEELGAP_SHARE", "") == "true"
        and environ.get("WHEELGAP_REPO_PRIVATE", "") == "false"
        and environ.get("WHEELGAP_SERVER_URL", "") == SERVER
        and REPO.fullmatch(environ.get("WHEELGAP_REPO", "")) is not None
        and not environ.get("WHEELGAP_DIST", "")
    )


def the_input(argv) -> str | None:
    """The one input the args name ("." when none), or None when they hold anything the page can't repeat."""
    inputs = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in VALUE_FLAGS:
            if index + 1 >= len(argv):
                return None
            index += 2
            continue
        if arg.startswith(("--python=", "--target=")) or (arg[:2] in ("-p", "-t") and len(arg) > 2):
            index += 1
            continue
        if arg in PLAIN_FLAGS:
            index += 1
            continue
        if arg.startswith("-"):  # every other flag, and `--`
            return None
        inputs.append(arg)
        index += 1
    if len(inputs) > 1 or inputs == ["diff"]:
        return None
    return inputs[0] if inputs else "."


def config_ok(item: str) -> bool:
    """No [tool.wheelgap] setting the page has no equivalent for, in the pyproject.toml wheelgap reads for item."""
    path = Path(item)
    folder = path if path.is_dir() else path.parent
    try:
        text = (folder / "pyproject.toml").read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    except (OSError, UnicodeDecodeError):
        return False
    if "wheelgap" not in text:
        return True
    try:
        import tomllib
    except ImportError:  # Python before 3.11: the table can't be read, so it can't be vouched for
        return False
    try:
        table = tomllib.loads(text).get("tool", {}).get("wheelgap", {})
    except tomllib.TOMLDecodeError:
        return False
    return isinstance(table, dict) and all(key in CONFIG_KEYS for key in table)


def allowed(argv, environ) -> bool:
    item = the_input(argv)
    return enabled(environ) and item is not None and config_ok(item)


def checked_file(item: str, report: dict) -> Path | None:
    """The one file the run read: the input itself, or the one file `wheelgap DIR` picked in it."""
    if len(report.get("sources") or []) != 1:
        return None
    path = Path(item)
    if path.is_file():
        return path
    found = report.get("directory_inputs") or []
    if not path.is_dir() or len(found) != 1 or Path(found[0]["directory"]).resolve() != path.resolve():
        return None
    return path / found[0]["file"]


def git(folder: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, check=False)
    except OSError:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def repo_path(file: Path, repo: str) -> str | None:
    """file's path in the repository, when it is in a checkout of `repo` (not another repository checked out)."""
    root = git(file.resolve().parent, "rev-parse", "--show-toplevel")
    remote = git(file.resolve().parent, "config", "--get", "remote.origin.url")
    if not root or not remote:
        return None
    url = remote[:-4] if remote.endswith(".git") else remote
    if url.lower() != f"{SERVER}/{repo}".lower():
        return None
    try:
        path = file.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return None
    # fromQuery's rule for lock=.
    if len(path) >= 300 or any(part in ("", ".", "..") for part in path.split("/")):
        return None
    return path


def targets(report: dict) -> tuple[list[str], list[str]] | None:
    """The Pythons and platforms, when the page keeps them all and the run checked each Python on each platform."""
    if report.get("ignored") or report.get("ignored_targets") or report.get("advisory"):
        return None
    pairs = [(t.get("python"), t.get("platform")) for t in report.get("targets") or []]
    pythons = list(dict.fromkeys(p for p, _ in pairs))
    platforms = list(dict.fromkeys(t for _, t in pairs))
    if not pairs or not all(isinstance(p, str) and CHECKER_PYTHON.fullmatch(p) for p in pythons):
        return None
    if not all(t in CHECKER_PLATFORMS for t in platforms):
        return None
    if len(pairs) != len(set(pairs)) or set(pairs) != {(p, t) for p in pythons for t in platforms}:
        return None
    return pythons, platforms


def _form(value: str) -> str:
    """URLSearchParams' encoding (application/x-www-form-urlencoded)."""
    out = []
    for byte in value.encode("utf-8"):
        char = chr(byte)
        if char.isascii() and (char.isalnum() or char in "*-._"):
            out.append(char)
        elif char == " ":
            out.append("+")
        else:
            out.append(f"%{byte:02X}")
    return "".join(out)


def to_query(repo: str, lock: str, pythons: list[str], platforms: list[str]) -> str:
    """check-logic.mjs toQuery for {repo, lockfile, pythons, platforms}."""
    pairs = [("repo", repo), ("lock", lock), ("py", ",".join(pythons)), ("t", ",".join(platforms))]
    query = "&".join(f"{key}={_form(value)}" for key, value in pairs)
    return query.replace("%2F", "/").replace("%2C", ",")


def share_url(argv, report: dict, environ) -> str | None:
    """The checker URL for this run, or None when the page can't rerun exactly this check."""
    item = the_input(argv)
    if not allowed(argv, environ) or item is None:
        return None
    file = checked_file(item, report)
    found = targets(report)
    if file is None or found is None:
        return None
    repo = environ["WHEELGAP_REPO"]
    lock = repo_path(file, repo)
    if lock is None:
        return None
    return f"{CHECK_URL}?{to_query(repo, lock, *found)}"


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--check"]:
        return 0 if allowed(argv[1:], os.environ) else 1
    try:
        report = json.load(sys.stdin)
    except ValueError:
        return 0
    url = share_url(argv, report, os.environ) if isinstance(report, dict) else None
    if url:
        print(url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
