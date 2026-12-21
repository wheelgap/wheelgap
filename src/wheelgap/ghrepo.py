"""`wheelgap gh:OWNER/NAME[@REF]` (#966): check a public GitHub repository without cloning it.

The files `wheelgap DIR` reads at a repository's root are fetched at one commit into a fresh temporary folder, which is
then checked exactly as `wheelgap DIR` checks a checkout. Which files: the same root files as the repo checker's
`plan()` lists (wheelgap/tracker site/check/driver.py and check-logic.mjs): every lockfile name in LOCKFILES,
pyproject.toml and the requirements files `wheelgap DIR` reads under other names (requirements*.txt and *.in, and
those in requirements/), with the settings wheelgap reads beside them (uv.toml, pdm.toml, .python-version, and
setup.py or setup.cfg, whose presence makes the root a project of its own). The pick among them is wheelgap's own
(`sources.load_directory`), which the checker's `pickLockfile`/`autoPick` mirror, so both check the same file.

What the root alone can't answer is refused (exit 2), never guessed: an input only a subfolder has, a file with nothing
to check, a requirements file that includes a file that wasn't fetched, a symlink, and settings that would send
lookups somewhere else. Nothing in the files runs. No token is sent, so only public repositories can be read.

Its GitHub Actions workflows are fetched too (`.github/workflows/*.yml` and `*.yaml`), because `--suggest-targets`
reads them from a checkout and the repo checker page reads them to pick the Pythons and platforms to check. They only
suggest: a fetch that fails is a note, and the check goes on with what `-p`, `-t` and `[tool.wheelgap]` say.
"""

from __future__ import annotations

import http.client
import re
import sys
import tomllib
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path

from . import pypi
from .sources import LOCKFILES, SourceError, _nothing_to_check, load_directory

PREFIX = "gh:"
# GitHub's own rules: a user or organisation name is letters, digits and single hyphens (up to 39); a repository name
# is letters, digits, `.`, `-` and `_` (up to 100).
SPEC = re.compile(r"gh:([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9._-]{1,100})(?:@(.*))?", re.ASCII)
# A branch, tag or commit, as the checker's validRef() takes it: no empty, `.` or `..` segment.
REF = re.compile(r"[A-Za-z0-9._/-]{1,200}", re.ASCII)
SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
INPUTS = (*LOCKFILES, "pyproject.toml")
SETTINGS = ("uv.toml", "pdm.toml", ".python-version", "setup.py", "setup.cfg")
REQUIREMENTS_SUFFIXES = (".txt", ".in")
PLAIN_NAME = re.compile(r"[A-Za-z0-9._-]{1,200}", re.ASCII)
WORKFLOW_SUFFIXES = (".yml", ".yaml")  # the names GitHub Actions runs
MAX_FILES = 60
MAX_WORKFLOW_FILES = 20  # enough for a repository's CI, and the file list's cap still applies on top
MAX_TOTAL_BYTES = 64 * 1024 * 1024
# [tool.wheelgap] keys that would send lookups to, or read, a place the repository names.
FOLLOWS = ("index-url", "pyodide-lock")


class GitHubError(Exception):
    """The repository can't be read, or the files at its root can't give a sure answer."""


@dataclass
class Fetched:
    repo: str  # OWNER/NAME
    ref: str  # as given, or the default branch
    commit: str  # the full SHA everything was read at
    files: list[str] = field(default_factory=list)  # fetched, from the root, with /
    notes: list[str] = field(default_factory=list)  # what couldn't be read, but didn't stop the check

    def json(self) -> dict[str, object]:
        return {"repo": self.repo, "ref": self.ref, "commit": self.commit, "files": self.files}


def is_spec(item: str) -> bool:
    """`gh:...`, unless a file or folder here has that name (then it's that input, as `./gh:...` would be)."""
    # A Windows file name can't hold ':' (and Windows would read gh:acme/.. as the current folder).
    return item.startswith(PREFIX) and (sys.platform == "win32" or not Path(item).exists())


def parse(spec: str) -> tuple[str, str | None]:
    """(OWNER/NAME, REF or None) of `gh:OWNER/NAME[@REF]`."""
    match = SPEC.fullmatch(spec)
    if match is None or match[2] in (".", ".."):
        raise GitHubError(f"{spec}: expected gh:OWNER/NAME or gh:OWNER/NAME@REF (a branch, tag or commit)")
    ref = match[3]
    if ref is not None and (not REF.fullmatch(ref) or any(part in ("", ".", "..") for part in ref.split("/"))):
        raise GitHubError(f"{spec}: {ref!r} isn't a branch, tag or commit name wheelgap can ask GitHub for")
    return f"{match[1]}/{match[2]}", ref


def _ask(call, what: str, missing: str):
    """Call a pypi.fetch_github_* function, turning its failures into a GitHubError that says what happened."""
    try:
        return call()
    except urllib.error.HTTPError as e:
        if e.code in (404, 422):  # 422: a commit SHA, or a name, GitHub can't resolve
            raise GitHubError(missing) from None
        if e.code in (403, 429):
            raise GitHubError(
                f"GitHub refused {what} (HTTP {e.code}). Without a token it allows 60 requests an hour from one "
                "address, and each gh: check uses 3 or 4, plus one per CI workflow file; try again later"
            ) from None
        raise GitHubError(f"GitHub answered HTTP {e.code} for {what}") from None
    except pypi.ResponseTooLarge:
        raise GitHubError(f"{what}: the answer is too large to read") from None
    # HTTPException and EOFError: a response cut short (IncompleteRead, a gzip stream that stops early).
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException, EOFError) as e:
        raise GitHubError(f"couldn't read {what} from GitHub: {getattr(e, 'reason', None) or e}") from None


def _entries(tree: object, what: str) -> list[dict]:
    if not isinstance(tree, dict) or not isinstance(tree.get("tree"), list):
        raise GitHubError(f"GitHub's answer for {what} isn't a file list")
    if tree.get("truncated"):
        raise GitHubError(f"GitHub cut the file list of {what} short")
    entries = [e for e in tree["tree"] if isinstance(e, dict)]
    if len(entries) != len(tree["tree"]) or not all(isinstance(e.get("path"), str) for e in entries):
        raise GitHubError(f"GitHub's answer for {what} isn't a file list")
    return entries


def _wanted(folder: str, name: str) -> bool:
    if folder:  # requirements/
        return name.endswith(REQUIREMENTS_SUFFIXES)
    # requirements*.lock too: `wheelgap DIR` names one beside a pyproject.toml it read (other_requirements).
    other_requirements = name.startswith("requirements") and name.endswith((*REQUIREMENTS_SUFFIXES, ".lock"))
    return name in INPUTS or name in SETTINGS or (other_requirements and not name.endswith(".py.lock"))


def _tree_of(entries: list[dict], name: str) -> str | None:
    """The sha of the folder `name` among `entries`, or None when there's no such folder (a file of that name, or
    nothing at all, is the same here: there's nothing to read inside it)."""
    for entry in entries:
        if entry["path"] == name and entry.get("type") == "tree" and isinstance(entry.get("sha"), str):
            return entry["sha"]
    return None


def _workflows(repo: str, commit: str, listing: object, at: str, notes: list[str]) -> list[tuple[str, bytes]]:
    """The GitHub Actions workflows at `commit`: `.github/workflows/*.yml` and `*.yaml`, read through two more tree
    listings and one request per file. `--suggest-targets` reads the same files from a checkout, so a `gh:` check can
    name the Pythons and platforms a repository's CI does, as the repo checker page does.

    Whatever fails here is a note and nothing more: the workflows only suggest targets, so a repository whose CI can't
    be read is still checked, with the answer `-p` and `-t` (or the defaults) give."""
    try:
        dot_github = _tree_of(_entries(listing, f"the root of {at}"), ".github")
        if dot_github is None:
            return []
        inside = _entries(
            _ask(
                lambda: pypi.fetch_github_json(f"/repos/{repo}/git/trees/{dot_github}"),
                f".github in {at}",
                f"GitHub has no file list for .github in {at}",
            ),
            f".github in {at}",
        )
        if (workflows := _tree_of(inside, "workflows")) is None:
            return []
        found = _entries(
            _ask(
                lambda: pypi.fetch_github_json(f"/repos/{repo}/git/trees/{workflows}"),
                f".github/workflows in {at}",
                f"GitHub has no file list for .github/workflows in {at}",
            ),
            f".github/workflows in {at}",
        )
    except GitHubError as e:
        notes.append(f"{e}: its CI isn't read, so pass -p and -t (or say both in [tool.wheelgap])")
        return []
    wanted = [
        entry
        for entry in found
        if entry.get("type") == "blob"
        and isinstance(entry.get("path"), str)
        and entry["path"].endswith(WORKFLOW_SUFFIXES)
        and PLAIN_NAME.fullmatch(entry["path"]) is not None
        and entry.get("mode") != "120000"
    ]
    if len(wanted) > MAX_WORKFLOW_FILES:
        notes.append(
            f".github/workflows in {at} has {len(wanted)} workflow files; its first {MAX_WORKFLOW_FILES} are read "
            "for targets"
        )
        wanted = wanted[:MAX_WORKFLOW_FILES]
    files: list[tuple[str, bytes]] = []
    for entry in wanted:
        path = f".github/workflows/{entry['path']}"
        try:
            data = _ask(
                lambda: pypi.fetch_github_file(repo, commit, path),  # noqa: B023 (called here)
                f"{path} in {at}",
                f"{path} in {at}",
            )
        except GitHubError as e:
            notes.append(f"{e}: the workflows read so far still stand")
            continue
        if isinstance(data, bytes):
            files.append((path, data))
    return files


def fetch(spec: str, root: Path) -> Fetched:
    """Read the files at the root of the repository `spec` names into `root` (an empty folder), at one commit, and
    check they can answer on their own (verify). `root` gets a .git folder, so that wheelgap's search for settings
    files stops there, as it does at a checkout's root."""
    repo, ref = parse(spec)
    info = _ask(
        lambda: pypi.fetch_github_json(f"/repos/{repo}"),
        repo,
        f"{repo} isn't a public repository on GitHub (without a token, a private one looks the same as none)",
    )
    if not isinstance(info, dict) or info.get("private") is not False:
        raise GitHubError(f"GitHub didn't say {repo} is public, and gh: reads public repositories only")
    if ref is None:
        branch = info.get("default_branch")
        if not isinstance(branch, str) or not REF.fullmatch(branch):
            raise GitHubError(f"GitHub didn't name {repo}'s default branch")
        ref = branch
    named: str = ref
    commit = _ask(
        lambda: pypi.fetch_github_commit(repo, named),
        f"{named} in {repo}",
        f"{named} isn't a branch, tag or commit in {repo}",
    )
    if not isinstance(commit, str) or not SHA.fullmatch(commit):
        raise GitHubError(f"GitHub didn't answer with a commit for {ref} in {repo}")
    at = f"{repo} at {commit[:12]}"
    listing = _ask(
        lambda: pypi.fetch_github_json(f"/repos/{repo}/git/trees/{commit}"),
        f"the root of {at}",
        f"GitHub has no file list for {at}",
    )
    wanted: list[tuple[str, dict]] = []
    for entry in _entries(listing, f"the root of {at}"):
        if entry["path"] == "requirements" and entry.get("type") == "tree" and isinstance(entry.get("sha"), str):
            tree_sha = entry["sha"]
            sub = _ask(
                lambda: pypi.fetch_github_json(f"/repos/{repo}/git/trees/{tree_sha}"),  # noqa: B023 (called here)
                f"requirements/ in {at}",
                f"requirements/ in {at}",
            )
            wanted += [("requirements/", e) for e in _entries(sub, f"requirements/ in {at}")]
        else:
            wanted.append(("", entry))
    files: list[tuple[str, int]] = []
    for folder, entry in wanted:
        name = entry["path"]
        if not _wanted(folder, name):
            continue
        path = folder + name
        if entry.get("mode") == "120000":
            raise GitHubError(f"{path} in {at} is a symlink, which gh: doesn't follow; clone the repository instead")
        if entry.get("type") != "blob":
            continue
        if not PLAIN_NAME.fullmatch(name):
            raise GitHubError(
                f"{path!r} in {at}: gh: fetches only files with plain names; clone the repository instead"
            )
        size = entry.get("size")
        if not isinstance(size, int) or size > pypi.GITHUB_FILE_MAX_BYTES:
            raise GitHubError(f"{path} in {at} is too large to fetch ({size} bytes)")
        files.append((path, size))
    files.sort(key=lambda item: (item[0].count("/"), item[0]))  # the root's files first
    if not any(not path.startswith("requirements/") and path not in SETTINGS for path, _ in files):
        raise GitHubError(
            f"no lockfile, requirements file or pyproject.toml at the root of {at}. gh: reads only the root: "
            "clone the repository to check a subfolder"
        )
    if len(files) > MAX_FILES or sum(size for _, size in files) > MAX_TOTAL_BYTES:
        raise GitHubError(f"{at} has too many files at its root for gh: to fetch; clone the repository instead")

    (root / ".git").mkdir(parents=True)
    for path, _ in files:
        data = _ask(
            lambda: pypi.fetch_github_file(repo, commit, path),  # noqa: B023 (called here)
            f"{path} in {at}",
            f"{path} in {at}",
        )
        if not isinstance(data, bytes):
            raise GitHubError(f"couldn't read {path} in {at}")
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    notes: list[str] = []
    for path, data in _workflows(repo, commit, listing, at, notes):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        files.append((path, len(data)))
    fetched = Fetched(repo, named, commit, [path for path, _ in files], notes)
    verify(root, at)
    return fetched


def _shown(text: str, root: Path) -> str:
    """Messages name the files as they are in the repository, not in the temporary folder."""
    for prefix in {str(root.resolve()), str(root)}:
        text = text.replace(prefix + "/", "").replace(prefix + "\\", "").replace(prefix, ".")
    return text


class Relabel:
    """A stream that writes what it's given with the temporary folder's path taken out, so that wheelgap's notes name
    the files as the repository has them (uv.lock, not /tmp/wheelgap-gh-.../repo/uv.lock)."""

    def __init__(self, stream, root: Path) -> None:
        self._stream = stream
        self._root = root

    def write(self, text: str) -> int:
        self._stream.write(_shown(text, self._root))
        return len(text)

    def __getattr__(self, name: str):
        return getattr(self._stream, name)


_INCLUDE_LONG = ("--requirement", "--constraint")


def _include_values(text: str) -> list[str]:
    """The files a requirements file's -r and -c lines name (and --requirement, --constraint, their `=` forms and the
    abbreviations pip's optparse takes), read loosely: anything that may be one is listed, so it can be checked
    before the file is parsed."""
    values = []
    for line in text.replace("\\\r\n", " ").replace("\\\n", " ").splitlines():
        words = line.split("#", 1)[0].split() if not line.lstrip().startswith("#") else []
        for index, word in enumerate(words):
            nxt = words[index + 1] if index + 1 < len(words) else ""
            name, eq, attached = word.partition("=")
            if word in ("-r", "-c"):
                values.append(nxt)
            elif word.startswith(("-r", "-c")) and not word.startswith("--"):
                values.append(word[2:].removeprefix("="))
            elif word.startswith("--") and len(name) >= 3 and any(long.startswith(name) for long in _INCLUDE_LONG):
                values.append(attached if eq else nxt)
    return values


def _outside_include(root: Path) -> str | None:
    """A -r or -c in a fetched requirements file that points outside the fetched folder, at a URL or through an
    environment variable, before anything reads it: the error for a file that can't be parsed would quote it."""
    resolved = root.resolve()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or not (path.suffix in REQUIREMENTS_SUFFIXES or path.name.startswith("requirements")):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for value in _include_values(text):
            target = (path.parent / value.strip("\"'")).resolve() if value else path
            if "://" in value or "$" in value or not target.is_relative_to(resolved):
                return f"{path.relative_to(root).as_posix()} includes {value or 'a file'} with -r or -c"
    return None


def verify(root: Path, at: str) -> None:
    """Refuse what the fetched root can't answer for sure, before anything is looked up."""
    if (include := _outside_include(root)) is not None:
        raise GitHubError(f"{at}: {include}, outside the repository, which gh: never reads")
    try:
        source = load_directory(root)
    except SourceError as e:
        message = f"{at}: {_shown(str(e), root)}"
        if isinstance(e.__cause__, FileNotFoundError):
            message += (
                f". gh: fetched only the files at the root of {at} that wheelgap reads (and requirements/), "
                "so a file another one includes from elsewhere isn't there: clone the repository instead"
            )
        raise GitHubError(message) from None
    found = source.found
    if found is None or found.reason == "subfolder":
        raise GitHubError(f"no input at the root of {at}. gh: reads only the root: clone it to check a subfolder")
    name = found.path.relative_to(root).as_posix()
    if (why := _nothing_to_check(source)) is not None:
        raise GitHubError(
            f"{name} at {at} has nothing to check ({why}), so there's no answer to give. gh: reads only the root: "
            "clone the repository to check an input in a subfolder"
        )
    resolved = root.resolve()
    for path in (*source.read_files, *source.constraint_paths):
        if not (root / path).resolve().is_relative_to(resolved):
            raise GitHubError(f"{name} at {at} includes {path}, outside the repository, which gh: never reads")
    try:
        table = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8-sig"))["tool"]["wheelgap"]
    except (OSError, ValueError, KeyError, TypeError):
        return  # no table, or one the check itself will report on
    if isinstance(table, dict):
        for key in FOLLOWS:
            if key in table:
                raise GitHubError(
                    f"pyproject.toml at {at} sets {key} in [tool.wheelgap], which gh: doesn't follow; "
                    "clone the repository to check it with that setting"
                )
