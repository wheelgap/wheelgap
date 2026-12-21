"""The checker link for a run: the link the Action puts at the end of a public repository's job summary, and `--share`
prints.

The link must rerun exactly this check on the repo checker page, or not be there at all. So it is built from
wheelgap's own `--json` report of the run (the targets it resolved from aliases, groups, `next`, `[tool.wheelgap]`,
`.python-version` or the runner's Python, and the file it read), in the query the page's `toQuery` builds
(wheelgap/tracker site/check/check-logic.mjs), and only when the page can check the same thing:

- a public repository on github.com (the caller checks that: the Action's `share` input, or --share's GitHub lookup);
- args with at most one input and only -p/--python, -t/--target, --explain and -q/--quiet/--no-quiet, so no
  --dist, --dockerfile, `diff`, --glibc, --ignore, --extra or any other flag the page has no setting for;
- no [tool.wheelgap] setting other than python, targets and quiet beside the input;
- one file read, in a checkout of that same repository (its origin remote), which goes in `lock=`;
- every Python and platform one the page's queryTargets keeps, and the targets every Python on every platform.

This module uses the standard library only and imports nothing from the rest of wheelgap: the Action's helper
(scripts/action_share_link.py) loads it by path on the runner's own Python (3.9+), where the package can't be imported.
"""

from __future__ import annotations

import re
import subprocess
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
# The remote URLs of a github.com repository: https (no credentials), ssh:// and scp-like (git@github.com:OWNER/NAME).
GITHUB_REMOTE = re.compile(
    r"https://github\.com/|ssh://(?:[^@/]+@)?github\.com/|(?:[^@/]+@)?github\.com:",
    re.IGNORECASE,
)


def github_repo(remote: str) -> str | None:
    """OWNER/NAME of a github.com remote URL (with or without .git), or None when it isn't one."""
    match = GITHUB_REMOTE.match(remote.strip())
    if match is None:
        return None
    path = remote.strip()[match.end() :]
    if path.endswith(".git"):
        path = path[:-4]
    if REPO.fullmatch(path) is None or any(part in (".", "..") for part in path.split("/")):
        return None
    return path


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


def args_allowed(argv) -> bool:
    """The args name one input the page can repeat, with no [tool.wheelgap] setting it lacks."""
    item = the_input(argv)
    return item is not None and config_ok(item)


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
    remote_repo = github_repo(remote)
    if remote_repo is None or remote_repo.lower() != repo.lower():
        return None
    try:
        path = file.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return None
    # fromQuery's rule for lock=.
    if len(path) >= 300 or any(part in ("", ".", "..") for part in path.split("/")):
        return None
    return path


def same_as_branch(argv, report: dict, repo: str, branch: str) -> bool:
    """--share: the file the run read is the one on `branch` of origin as last fetched (refs/remotes/origin/BRANCH),
    which the checker page reads for a link with no ref=. So an edit not committed, a commit not pushed, a file on
    another branch only, or one git doesn't track gives no link. Compared as git stores them (git hash-object)."""
    item = the_input(argv)
    file = checked_file(item, report) if item is not None else None
    lock = repo_path(file, repo) if file is not None else None
    if file is None or lock is None:
        return False
    root = git(file.resolve().parent, "rev-parse", "--show-toplevel")
    if not root:
        return False
    theirs = git(Path(root), "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}:{lock}")
    ours = git(Path(root), "hash-object", "--", lock)
    return bool(theirs) and theirs == ours


def targets(report: dict) -> tuple[list[str], list[str]] | None:
    """The Pythons and platforms, when the page keeps them all and the run checked each Python on each platform."""
    if report.get("ignored") or report.get("ignored_targets") or report.get("advisory"):
        return None
    # A pinned patch (-p 3.13.1, .python-version): the page checks the minor version only.
    if any(isinstance(t, dict) and t.get("python_patch") for t in report.get("targets") or []):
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


def share_url(argv, report: dict, repo: str) -> str | None:
    """The checker URL for this run of `repo` (a public github.com repository, checked by the caller), or None when
    the page can't rerun exactly this check."""
    item = the_input(argv)
    if item is None or not config_ok(item):
        return None
    file = checked_file(item, report)
    found = targets(report)
    if file is None or found is None:
        return None
    lock = repo_path(file, repo)
    if lock is None:
        return None
    return f"{CHECK_URL}?{to_query(repo, lock, *found)}"
