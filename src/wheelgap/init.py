"""`wheelgap init`: write the [tool.wheelgap] table and a pull request gate workflow in one command.

It finds the input as `wheelgap DIR` does (sources.load_directory) and the Pythons and platforms as `--suggest-targets`
does (suggest_targets.suggest, plus .python-version), shows what it would write, and asks before it writes. It never
edits what is already there: the table is appended as text after the last byte of pyproject.toml, so the rest of the
file stays byte for byte, and it refuses when pyproject.toml already has a [tool.wheelgap] table or the workflow file
already exists. With no platform found in CI or Dockerfiles it refuses rather than guess one.
"""

from __future__ import annotations

import argparse
import copy
import os
import re
import shlex
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .cli import read_python_version
from .sources import _COMMENT_RE, SourceError, _line_include, load_directory
from .suggest_targets import Suggestions, snippet, suggest
from .targets import TargetError, build_targets, parse_python_pin

WORKFLOW = ".github/workflows/wheelgap.yml"
# The Action splits args on spaces and doesn't read shell quotes, so only plain paths go in it.
PLAIN_PATH = re.compile(r"[A-Za-z0-9._/-]+", re.ASCII)
RELEASE = re.compile(r"\d+\.\d+\.\d+", re.ASCII)
ACTION_USE = re.compile(r"uses:\s*['\"]?wheelgap/wheelgap@", re.IGNORECASE)
# Published universal wheels for the plain GitHub runner. Refresh both pins and the docs example together.
# The tools `init --no-action` pins by hash. Update both lines (and docs/ci.md, which a test keeps equal to the
# generated workflow) to the new release's wheels when releasing wheelgap.
PLAIN_REQUIREMENTS = (
    "wheelgap==0.19.0 --hash=sha256:52b5849d9fd3f30658db4f9a80038b54d73378037cc974c867c64c88f99effbc",
    "packaging==26.3 --hash=sha256:d7193f7c8e4e93f444fde0262bf90af30e16fa0ad0ad44cb553c87339b23cd1c",
)
LIBC_FLAGS = (("glibc", "--glibc"), ("musl", "--musl"), ("macos", "--macos"))


class InitError(Exception):
    """Nothing can be planned: say why and stop."""


@dataclass
class Plan:
    root: Path
    input: str  # the file `wheelgap DIR` reads, relative to root, with forward slashes
    pythons: list[str]
    python_from: str
    platforms: list[str]
    platforms_from: str
    config: dict[str, object]  # what goes in [tool.wheelgap]; empty when there's no pyproject.toml to add it to
    pyproject: Path | None  # where the table goes, None when it goes nowhere
    addition: bytes = b""  # the bytes appended to pyproject.toml
    original: bytes = b""  # pyproject.toml as it was read for the plan: the table goes on only if it's still that
    args: str = ""  # the Action's args (and the GitLab job's command line after `uvx wheelgap@VERSION`)
    workflow: str | None = None  # the workflow file's text, None for a GitLab-only project
    gitlab: str | None = None  # the GitLab job to paste, for a project with a .gitlab-ci.yml
    notes: list[str] = field(default_factory=list)
    includes: list[str] = field(default_factory=list)  # -r/-c files the gate follows too, relative to root
    refused: list[str] = field(default_factory=list)  # what is already there, so nothing is written


def make_parser(prog: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Write [tool.wheelgap] (python, targets) into pyproject.toml and a GitHub Actions workflow that fails a "
            "pull request that adds a wheel gap. Shows what it will write and asks first; never changes a file "
            "or table that is already there."
        ),
    )
    parser.add_argument("dir", nargs="?", default=".", metavar="DIR", help="the repository's root (default: here)")
    parser.add_argument(
        "-p", "--python", action="append", default=[], help="the Pythons to check, instead of the ones found"
    )
    parser.add_argument(
        "-t", "--target", action="append", default=[], help="the platforms to check, instead of the ones found"
    )
    parser.add_argument(
        "--no-action", action="store_true", help="use a hash-pinned wheelgap install instead of the wheelgap Action"
    )
    how = parser.add_mutually_exclusive_group()
    how.add_argument("-y", "--yes", action="store_true", help="write without asking")
    how.add_argument("--dry-run", action="store_true", help="only print what would be written")
    return parser


def _split(values: list[str]) -> list[str]:
    return list(dict.fromkeys(v.strip() for item in values for v in item.split(",") if v.strip()))


def _python_key(version: str) -> tuple[int, int, bool]:
    major, minor, threaded, _ = parse_python_pin(version)
    return major, minor, threaded


def _sources(paths: list[str]) -> str:
    """Where suggestions came from, in a few words: "CI", "Dockerfile" or both."""
    kinds = ["CI" if path.startswith(".github/") or path == ".gitlab-ci.yml" else "Dockerfile" for path in paths]
    return " and ".join(dict.fromkeys(sorted(kinds)))


def _included_paths(root: Path, files: tuple[Path, ...]) -> list[tuple[Path, str]]:
    """Every -r/-c file a requirements file reads, with the include as it's written, following nested includes.
    sources.Source.read_files leaves -c files out (--fix names them through the input), but the gate must watch and
    compare them too (#1025). A file outside `root` is returned rather than followed: the caller refuses it, since the
    gate reads each include from git as well."""
    out: list[tuple[Path, str]] = []
    seen: set[Path] = set()

    def walk(path: Path) -> None:
        resolved = path.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        try:
            text = path.read_text(encoding="utf-8-sig")
        except OSError:  # the checker already refuses an include it can't read
            return
        for raw in text.splitlines():
            line = _COMMENT_RE.split(raw, 1)[0].strip()
            if not line.startswith("-"):
                continue
            try:
                tokens = shlex.split(line)
            except ValueError:
                continue
            include = _line_include(tokens, path.name)
            if include is None:
                continue
            child = Path(os.path.abspath(path.parent / include[1]))
            out.append((child, include[1]))
            if child.resolve().is_relative_to(root.resolve()):
                walk(child)

    for path in files:
        walk(path)
    return out


def _pythons(args_python: list[str], pinned: list[str], found: Suggestions) -> tuple[list[str], str]:
    if args_python:
        return _split(args_python), "-p"
    # .python-version's entry wins over CI's for the same Python (3.12.4 over 3.12): both would be checked as 3.12.
    chosen: dict[tuple[int, int, bool], str] = {}
    for version in [*pinned, *(f.value for f in found.pythons)]:
        try:
            chosen.setdefault(_python_key(version), version)
        except TargetError:
            continue
    where = ([".python-version"] if pinned else []) + (
        [_sources([f.path for f in found.pythons])] if found.pythons else []
    )
    return [chosen[key] for key in sorted(chosen)], " and ".join(where)


def _append(raw: bytes, pyproject: Path, config: dict[str, object]) -> tuple[bytes, str | None]:
    """The bytes to append to pyproject.toml (whose bytes are `raw`) for the table, or why it can't be added."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return b"", f"{pyproject} isn't UTF-8"
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        return b"", f"{pyproject} isn't valid TOML ({e})"
    tool = data.get("tool", {})
    if not isinstance(tool, dict):
        return b"", f"{pyproject}: tool isn't a table"
    if "wheelgap" in tool:
        return b"", (
            f"{pyproject} already has a [tool.wheelgap] table, and init never edits one: change it by hand, "
            "or take it out and run init again"
        )
    newline = "\r\n" if "\r\n" in text else "\n"
    lead = "" if not text else newline if text.endswith("\n") else newline * 2
    added = lead + newline.join(snippet(config)) + newline
    # Read the result back: the file must say exactly what it said before, plus the table (a `tool = {...}` inline
    # table, for one, can't take a [tool.wheelgap] header after it).
    expected = copy.deepcopy(data)
    expected.setdefault("tool", {})["wheelgap"] = config
    try:
        same = tomllib.loads(text + added) == expected
    except tomllib.TOMLDecodeError:
        same = False
    if not same:
        return b"", f"adding [tool.wheelgap] at the end of {pyproject} would change what the rest of it says"
    return added.encode("utf-8"), None


def _workflow(args: str, version: str) -> str:
    # docs/ci.md's GitHub Action workflow.
    return f"""name: wheelgap
on: pull_request
permissions:
  contents: read
  pull-requests: write  # for the comment only
jobs:
  wheels:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0  # the base branch's lockfile is read from git
          persist-credentials: false
      - uses: wheelgap/wheelgap@v{version}
        with:
          args: {args}
          compare-to: base  # fail only on gaps this pull request adds or makes worse
          comment: true  # one comment when something got worse, edited on later pushes
"""


def _plain_workflow(args: str) -> str:
    lockfile, *options = args.split()
    quoted_lockfile = shlex.quote(lockfile)
    diff_args = shlex.join(options)
    diff_tail = f" {diff_args}" if diff_args else ""
    requirements = "\n".join(f"          {line}" for line in PLAIN_REQUIREMENTS)
    return f"""name: wheelgap
on: pull_request
permissions:
  contents: read
jobs:
  wheels:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
        with:
          fetch-depth: 0  # the base branch's lockfile is read from git
          persist-credentials: false
      - name: Install wheelgap
        shell: bash
        run: |
          python3 -I -m venv "$RUNNER_TEMP/wheelgap"
          "$RUNNER_TEMP/wheelgap/bin/python" -I -m pip --isolated install --index-url https://pypi.org/simple \\
            --require-hashes --only-binary=:all: -r /dev/stdin <<'REQUIREMENTS'
{requirements}
          REQUIREMENTS
      - name: Check for new wheel gaps
        shell: bash
        env:
          HEAD_SHA: ${{{{ github.event.pull_request.head.sha }}}}
        run: |
          lockfile={quoted_lockfile}
          # The checkout is the pull request merged into its base branch; its first parent is that base, so the
          # comparison is exactly what merging changes (as the Action's compare-to: base does).
          parents=($(git cat-file commit HEAD | awk '/^$/ {{ exit }} /^parent / {{ print $2 }}'))
          if [[ "$(git rev-parse HEAD)" != "$GITHUB_SHA" || "${{#parents[@]}}" != 2 \\
                || "${{parents[1]}}" != "$HEAD_SHA" ]]; then
            echo "::error::Expected actions/checkout's merge commit of the pull request"
            echo 'Wheelgap could not find the base commit. See the check log.' >> "$GITHUB_STEP_SUMMARY"
            exit 2
          fi
          old="${{parents[0]}}:./$lockfile"
          test ! -e "$old" && test ! -L "$old" \\
            || {{ echo "::error::A file in the checkout shadows the base lockfile"; exit 2; }}
          report=$(mktemp "$RUNNER_TEMP/wheelgap.XXXXXX")
          trap 'rm -f "$report"' EXIT
          result=0
          "$RUNNER_TEMP/wheelgap/bin/python" -I -m wheelgap.diff "$old" "./$lockfile"{diff_tail} --json \\
            > "$report" || result=$?
          if [[ "$result" == 0 || "$result" == 1 ]]; then
            "$RUNNER_TEMP/wheelgap/bin/python" -I - "$report" <<'PYTHON' || result=2
          import json
          import sys

          with open(sys.argv[1], encoding="utf-8") as f:
              report = json.load(f)
          if "running_python" in report:
              sys.exit("Specify a project Python in pyproject.toml, .python-version, or with -p.")
          print(json.dumps(report, indent=2))
          PYTHON
          fi
          case "$result" in
            0) echo 'No new or worse wheel gaps.' >> "$GITHUB_STEP_SUMMARY" ;;
            1) echo '::error file={lockfile}::Wheelgap found new or worse gaps; see the check log.'
               echo 'New or worse wheel gaps. See the check log.' >> "$GITHUB_STEP_SUMMARY" ;;
            *) echo '::error::Wheelgap could not compare the lockfiles; see the check log.'
               echo 'Wheelgap could not compare the lockfiles. See the check log.' >> "$GITHUB_STEP_SUMMARY" ;;
          esac
          exit "$result"
"""


def _gitlab(args: str, version: str, changes: list[str]) -> str:
    # docs/ci.md's GitLab CI job.
    listed = "".join(f"        - {path}\n" for path in changes)
    return f"""wheelgap:
  image: ghcr.io/astral-sh/uv:python3.13-bookworm-slim
  rules:
    - changes:
{listed}  script:
    - uvx wheelgap@{version} {args} --junit wheelgap-junit.xml
  artifacts:
    when: always
    reports:
      junit: wheelgap-junit.xml
"""


def plan(
    root: Path, args_python: list[str], args_target: list[str], version: str = __version__, *, no_action: bool = False
) -> Plan:
    if not root.is_dir():
        raise InitError(f"{root}: not a folder")
    if not (root / ".git").exists():
        raise InitError(
            f"{root} isn't the root of a git repository (it has no .git): run wheelgap init at the root, "
            "where GitHub reads .github/workflows"
        )
    if not RELEASE.fullmatch(version):
        raise InitError(f"this wheelgap ({version}) isn't a release, so there's no Action version to pin")
    try:
        source = load_directory(root)
    except SourceError as e:
        raise InitError(str(e)) from None
    if source.found is None:  # load_directory always says what it read; this is only a guard
        raise InitError(f"couldn't tell which file wheelgap reads in {root}")
    read = source.found.path.relative_to(root).as_posix()
    if not PLAIN_PATH.fullmatch(read):
        raise InitError(f"{read}: the Action can't take a path with spaces or other special characters")
    # The gate follows -r/-c includes on both sides of compare-to (the old side from git, #1025). Keep the same
    # set of files the checker read in the plan, and refuse one that isn't a path inside this project.
    includes: list[str] = []
    followed = [*_included_paths(root, source.read_files), *((path, path.name) for path in source.constraint_paths)]
    for path, written in followed:
        if path.resolve() == source.found.path.resolve():
            continue
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            raise InitError(f"{read} includes {written}, outside the project: the gate reads it from git too") from None
        if not path.resolve().is_relative_to(root.resolve()) or not PLAIN_PATH.fullmatch(rel):
            raise InitError(f"{rel}: the gate can't take an include outside the project, or with special characters")
        if rel not in includes:
            includes.append(rel)
    folder = source.found.path.parent
    pinned = read_python_version(folder)
    found = suggest(root)
    notes = [
        f"couldn't read {u.path}{f':{u.line}' if u.line else ''} ({u.reason}), so nothing was taken from it"
        for u in found.unreadable
    ]
    if includes:
        notes.append(f"{read} includes {', '.join(includes)}; the gate follows them on both sides of compare-to")

    suggested = found.config()
    if args_target:
        platforms, platforms_from = _split(args_target), "-t"
        libc: dict[str, object] = {}
    else:
        platforms = list(suggested.get("targets", []))  # type: ignore[call-overload]
        platforms_from = _sources([f.path for f in found.targets])
        libc = {key: suggested[key] for key, _ in LIBC_FLAGS if key in suggested}
    pythons, python_from = _pythons(args_python, pinned, found)
    missing = []
    if not platforms:
        missing.append(
            "no platforms found in .github/workflows, .gitlab-ci.yml or a Dockerfile, and init doesn't guess. "
            "Say which you ship to with -t, such as -t linux-x86_64,macos-arm64 (wheelgap --list-targets lists them)"
        )
    if not pythons:
        missing.append("no Python found in .python-version or CI. Say which with -p, such as -p 3.13")
    if missing:
        raise InitError("; ".join(missing))
    try:
        build_targets(pythons, platforms, **{key: str(value) for key, value in libc.items()})
    except TargetError as e:
        raise InitError(str(e)) from None

    # The gate follows .python-version when it says the same, so a pull request that bumps it is checked on the
    # new Python; [tool.wheelgap] python would be read first and hold it still.
    python_in_config = sorted(pythons) != sorted(pinned)
    config: dict[str, object] = {}
    if python_in_config:
        config["python"] = pythons
    config["targets"] = platforms
    config.update(libc)

    refused = []
    pyproject = folder / "pyproject.toml"
    addition = original = b""
    if pyproject.is_file():
        original = pyproject.read_bytes()
        addition, why = _append(original, pyproject, config)
        if why:
            refused.append(why)
        args = read
    else:
        notes.append(
            f"there's no pyproject.toml beside {read}, so the Pythons and platforms go in the workflow's args "
            "(init doesn't create one)"
        )
        args = f"{read} -t {','.join(platforms)}"
        args += "".join(f" {flag} {libc[key]}" for key, flag in LIBC_FLAGS if key in libc)
        if python_in_config:
            args += f" -p {','.join(pythons)}"
        config = {}

    workflows = root / ".github" / "workflows"
    gitlab_only = (root / ".gitlab-ci.yml").is_file() and not (root / ".github").is_dir()
    if no_action and gitlab_only:
        raise InitError("--no-action selects a GitHub Actions workflow, but this is a GitLab-only project")
    workflow = None if gitlab_only else _plain_workflow(args) if no_action else _workflow(args, version)
    if workflow is not None:
        for path in sorted(workflows.glob("*.y*ml")) if workflows.is_dir() else []:
            name = path.relative_to(root).as_posix()
            if name == WORKFLOW:
                refused.append(f"{WORKFLOW} already exists, and init never overwrites a file")
                continue
            try:
                uses_action = bool(ACTION_USE.search(path.read_text(encoding="utf-8", errors="replace")))
            except OSError:
                continue
            if uses_action:
                refused.append(f"{name} already runs the wheelgap Action")
    gitlab = None
    if (root / ".gitlab-ci.yml").is_file():
        changes = [read, *includes] + ([pyproject.relative_to(root).as_posix()] if pyproject.is_file() else [])
        if pinned and not python_in_config:  # the job's Python comes from .python-version: run when it changes
            changes.append((folder / ".python-version").relative_to(root).as_posix())
        gitlab = _gitlab(args, version, changes)

    return Plan(
        root=root,
        input=read,
        pythons=pythons,
        python_from=python_from,
        platforms=platforms,
        platforms_from=platforms_from,
        config=config,
        pyproject=pyproject if config else None,
        addition=addition,
        original=original,
        args=args,
        workflow=workflow,
        gitlab=gitlab,
        notes=notes,
        includes=includes,
        refused=refused,
    )


def describe(p: Plan) -> list[str]:
    lines = [
        f"Found {p.input}. Pythons from {p.python_from}: {', '.join(p.pythons)}. "
        f"Platforms from {p.platforms_from}: {', '.join(p.platforms)}.",
    ]
    if p.pyproject is not None:
        where = p.pyproject.relative_to(p.root).as_posix()
        lines += ["", f"Add to the end of {where}:", ""]
        lines += [f"    {line}" for line in snippet(p.config)]
        if "python" not in p.config:
            lines += [
                "",
                "(No python key: the gate reads .python-version, so a pull request that bumps it is checked.)",
            ]
    if p.workflow is not None:
        lines += ["", f"Create {WORKFLOW}:", ""]
        lines += [f"    {line}" if line else "" for line in p.workflow.splitlines()]
    if p.gitlab is not None:
        lines += ["", "For GitLab CI, add this job to .gitlab-ci.yml yourself (init doesn't edit it):", ""]
        lines += [f"    {line}" for line in p.gitlab.splitlines()]
    return lines


def write(p: Plan) -> None:
    """Write the plan, saying what was written as it goes. The workflow first: "x" refuses a file made since the
    plan, and then pyproject.toml is left alone too. Before either, pyproject.toml must still be what the plan read:
    an edit made while the question waited could add its own [tool.wheelgap], and a second one would break the file."""
    if p.pyproject is not None and p.pyproject.read_bytes() != p.original:
        raise OSError(f"{p.pyproject} changed since it was read, so nothing was written: run wheelgap init again")
    if p.workflow is not None:
        path = p.root / WORKFLOW
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "x", encoding="utf-8", newline="\n") as f:
            f.write(p.workflow)
        print(f"Wrote {WORKFLOW} (fails a pull request that adds a wheel gap).")
    if p.pyproject is not None:
        with open(p.pyproject, "ab") as f:
            f.write(p.addition)
        print(f"Wrote [tool.wheelgap] to {p.pyproject.relative_to(p.root).as_posix()}.")


def main(argv: list[str], prog: str = "wheelgap init") -> int:
    args = make_parser(prog).parse_args(argv)
    try:
        p = plan(Path(args.dir), args.python, args.target, no_action=args.no_action)
    except InitError as e:
        print(f"wheelgap: error: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"wheelgap: error: {e}", file=sys.stderr)
        return 2
    for note in p.notes:
        print(f"wheelgap: note: {note}", file=sys.stderr)
    print("\n".join(describe(p)))
    if p.refused:
        for why in p.refused:
            print(f"wheelgap: error: {why}", file=sys.stderr)
        print("\nNothing was written.")
        return 2
    if p.pyproject is None and p.workflow is None:
        print("\nNothing to write here: add the job above to .gitlab-ci.yml.")
        return 0
    if args.dry_run:
        print("\nNothing was written (--dry-run).")
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            print("\nNothing was written: there's no terminal to ask, so pass --yes to write it.")
            return 2
        try:
            answer = input("\nWrite this? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing was written.")
            return 0
    print()
    try:
        write(p)
    except OSError as e:
        print(f"wheelgap: error: {e}", file=sys.stderr)
        return 2
    return 0
