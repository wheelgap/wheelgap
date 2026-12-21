"""`wheelgap lockdown` (`--lockdown`): the installer settings that stop every package from building from source at
install time, except the ones that have to, the way pnpm's allowlist stops dependency install scripts.

Building an sdist runs the package's own build code on the machine that installs it. uv and pip can refuse to:

- uv: `no-build = true` in `[tool.uv]`, with each package that must still build in `no-binary-package`. uv lets a
  package in no-binary-package build under no-build, and never gives it a wheel (BuildOptions.no_build_package and
  no_binary_package, uv 0.13.1). uv still builds the project's own workspace members under no-build (Lock::to_dist:
  "allow virtual packages and first-party workspace members"), but not a git, path, directory or sdist-URL
  dependency, so those must be listed too.
- pip (a requirements file): `--only-binary :all:`, then `--no-binary NAME` for each package that must still build.
  The order matters to pip: `--only-binary :all:` empties the no-binary list (FormatControl.handle_mutual_excludes),
  so a `--no-binary NAME` before it is dropped. uv pip reads the same two lines in either order. --only-binary only
  covers what pip finds on an index: pip still builds a requirement given by path, URL or `-e`. uv pip refuses to
  build a path or URL requirement under it (not an editable one) unless --no-binary names it.

- Poetry (a poetry.lock): `installer.only-binary = [":all:"]` in the project's poetry.toml, with each package that
  must still build in `installer.no-binary`. A name in no-binary wins over only-binary's `:all:` from Poetry 2.2.0
  on (python-poetry/poetry#10278; 2.0 and 2.1 refuse both files of a listed package, and 1.x has no only-binary).
  Poetry applies them only to packages from an index (Chooser.choose_for): it builds git, directory, file and url
  packages whatever they say (Executor._install), and installs what a build needs with its global settings, not
  poetry.toml's (IsolatedEnv.install uses Config.create()). POETRY_INSTALLER_ONLY_BINARY and
  POETRY_INSTALLER_NO_BINARY override the file. Checked with Poetry 2.5.2: with only-binary alone it skips an
  sdist-only package's sdist and stops; with the name in no-binary too it builds that one, and it builds a directory
  dependency either way.
- PDM (a pdm.lock): `only-binary = [":all:"]` in the project's `[tool.pdm.resolution]`, with each package that must
  still build in `no-binary`. A name in no-binary wins over only-binary's `:all:` from PDM 2.15.0 on
  (pdm-project/pdm#2819); earlier PDM reads only-binary from PDM_ONLY_BINARY alone. PDM applies them only to
  packages it finds on an index: it builds a git, path, file or URL dependency whatever they say. `PDM_ONLY_BINARY`
  and `PDM_NO_BINARY` override the file where they're set. Checked with PDM 2.29.8: with only-binary alone an
  sdist-only package is refused ("No candidate is found"), with its name in no-binary too it builds, and a path
  dependency builds either way. PDM installs a build's own requirements under the same keys, so they need wheels too.
  The keys change pdm.lock's content hash (PDM 2.16.0 on), so the lock needs a `pdm lock`.
- pylock.toml: the same `--only-binary :all:` and `--no-binary NAME` as pip options, on the install command, since
  the lock holds no options. pip reads `-r pylock.toml` from 26.1 and takes `--no-binary` with it from 26.3 (before,
  it got the sdist from the index instead of the lock's, or failed); the order matters as above. pip builds a
  directory, vcs or archive entry whatever the options say; uv pip refuses to unless --no-binary names it, and reads
  the options in either order. Checked with pip 26.3 and uv 0.13.13 (`--dry-run`, and pip's `--report`): the listed
  sdist-only package from its locked sdist, the rest as wheels; without the name, "No sources permitted" (pip) or
  "marked as --no-build" (uv); with pip's options the other way round, refused too.

Checked with pip 26.0.1 and uv 0.13.1 on throwaway packages, and again for --write with pip 26.3 (`pip install
--dry-run --report` on a file --write wrote: the listed package from its sdist, the rest as wheels; in the other
order, the listed one as a wheel too).

--write puts pip's lines in the requirements file pip reads, or in the .in source of a generated one, since
regenerating would drop them (compile_note); a file uv pip compile generates is refused (_requirements_target).

Because the listed packages never get a wheel, a package with a wheel on some targets and a build on others can't be
allowed exactly: listing it would make it build everywhere (needing a compiler where a wheel works today). Those are
reported apart, with --fix's way out, and the plan is incomplete until they're fixed. So is any package wheelgap
couldn't look up: the plan is never a guess.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import tempfile
import tomllib
from codecs import BOM_UTF8
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from packaging.utils import canonicalize_name

from . import fix
from .check import Row, Status, status_for
from .sources import (
    _COMMENT_RE,
    _PIP_FILE_OPTIONS,
    _UV_BUILD_RESTRICTIONS,
    _VIA_COMMENT_RE,
    Source,
    SourceError,
    _find_uv_settings,
    _input_folder,
    _lock_uv_layers,
    _numbered_lines,
    _uv_build_policy,
    file_kind,
    parse_requirements,
)
from .targets import PLATFORMS, Target

UV, PIP, POETRY, PDM = "uv", "pip", "poetry", "pdm"
PYLOCK = "pylock"  # a pylock.toml: pip's options, on the install command
# Non-index packages in a poetry.lock (its source type), a pdm.lock (its key) and a pylock.toml (its key) that the
# installer builds from their own source, unless they're a wheel.
_POETRY_SOURCE_TREES: tuple[str, ...] = ("git", "hg", "svn", "bzr", "directory", "file", "url")
_PDM_SOURCE_TREES: tuple[str, ...] = ("git", "hg", "svn", "bzr", "path", "file", "url")
_PYLOCK_SOURCE_TREES: tuple[str, ...] = ("vcs", "directory", "archive")
# Non-index packages in a uv.lock that uv builds from their own source unless no-build stops it.
_UV_SOURCE_TREES = ("git", "path", "directory", "url", "editable")
_TOOL_HEADER = rb"""\[\s*(?:tool|"tool"|'tool')\s*"""
_UV_HEADER = re.compile(_TOOL_HEADER + rb"""\.\s*(?:uv|"uv"|'uv')\s*\][ \t]*(?:\#.*)?$""")
_TOOL_TABLE = re.compile(_TOOL_HEADER + rb"""\][ \t]*(?:\#.*)?$""")
# pip's options that choose between a wheel and an sdist: a requirements file with any of them already has settings.
_PIP_BUILD_OPTIONS = ("--only-binary", "--no-binary", "--prefer-binary")


@dataclass
class Build:
    """A package that builds from source at install on `on`."""

    name: str
    version: str | None
    on: list[Target] = field(default_factory=list)
    wheel_on: list[Target] = field(default_factory=list)  # targets where it installs a wheel instead
    direct: str | None = None  # a non-index package (git, path, url, editable): built from its own source


@dataclass
class Plan:
    installer: str  # UV or PIP
    file: str  # where the settings go
    targets: list[Target]  # the targets the plan holds for (those that can build from source)
    table: str | None = None  # uv: the table the keys go in ("[tool.uv]" in a pyproject.toml; none in a uv.toml)
    shared: bool = False  # uv: the settings file is a parent folder's, so they apply to every project under it
    allowed: list[Build] = field(default_factory=list)  # must still build: listed by name
    split: list[Build] = field(default_factory=list)  # a wheel on some targets, a build on others
    unknown: list[str] = field(default_factory=list)  # couldn't be looked up: the plan can't be sure
    missing: list[Build] = field(default_factory=list)  # no wheel and no sdist on `on`: fails either way
    direct: list[Build] = field(default_factory=list)  # requirements: path, URL and -e lines pip builds anyway
    uncovered: str | None = None  # why some of what installs wasn't checked (a requirements file's dependencies)
    narrowed: bool = False  # uv, Poetry: --extra, --group... checked only some of the lock's extras and groups
    command: str | None = None  # pylock.toml: the install command the options go on (pip install -r pylock.toml)

    @property
    def complete(self) -> bool:
        return not self.split and not self.unknown and self.uncovered is None

    def _allowed_names(self) -> list[str]:
        return sorted({b.name for b in self.allowed}, key=str.lower)

    def settings(self) -> list[str]:
        """The lines to add: every listed name is a PEP 508 name, so it needs no TOML escaping beyond json.dumps."""
        names = self._allowed_names()
        if self.installer in (POETRY, PDM):
            # Poetry compares a list's names as they're written (PackageFilterPolicy), against canonical names.
            # PDM's finder canonicalizes both lists, so the same spelling works for either.
            lines = ['only-binary = [":all:"]']
            if names:
                canonical = dict.fromkeys(canonicalize_name(n) for n in names)
                lines.append(f"no-binary = [{', '.join(json.dumps(n) for n in canonical)}]")
            return lines
        if self.installer == UV:
            lines = ["no-build = true"]
            if names:
                lines.append(f"no-binary-package = [{', '.join(json.dumps(n) for n in names)}]")
            return lines
        return ["--only-binary :all:", *(f"--no-binary {n}" for n in names)]

    def env_settings(self, *, dockerfile: bool = False) -> list[str]:
        """The same plan as uv's environment variables, for a Dockerfile or a CI job's environment.

        uv reads a list setting like UV_NO_BINARY_PACKAGE as space-separated names. Checked with uv 0.13.12:
        a comma makes uv parse the whole value as one name and reject it; a space separates two names.
        """
        if self.installer != UV:
            raise ValueError("uv's environment variables can't be written for a pip plan")
        lines = ["ENV UV_NO_BUILD=1" if dockerfile else "UV_NO_BUILD=1"]
        if names := self._allowed_names():
            # Only a Dockerfile's ENV strips quotes: a Compose environment: list, docker run --env-file and
            # $GITHUB_ENV keep them as part of the value, so the plain form isn't quoted.
            value = " ".join(names)
            lines.append(f'ENV UV_NO_BINARY_PACKAGE="{value}"' if dockerfile else f"UV_NO_BINARY_PACKAGE={value}")
        return lines


def check_input(sources: list[Source], settings_format: str | None = None) -> Source:
    """The one input --lockdown can write settings for, or a SourceError saying why not. Decided before any lookup."""
    source = plannable(sources, settings_format)
    if (already := existing_settings(source)) is not None:
        raise SourceError(already)
    return source


def plannable(sources: list[Source], settings_format: str | None = None) -> Source:
    """The one input --lockdown can plan for (a project's uv.lock or a requirements file), whatever its settings."""
    if len(sources) != 1:
        raise SourceError(
            f"--lockdown writes the settings for one input, not {len(sources)} ({', '.join(s.label for s in sources)})"
        )
    source = sources[0]
    if source.kind not in (UV, "requirements", POETRY, PDM, PYLOCK) or (
        source.kind == UV and source.uv_script is not None
    ):
        why = ""
        if source.kind in ("pipfile", "pixi"):
            why = ": what its installer can be told to refuse at install time hasn't been checked yet"
        raise SourceError(
            "--lockdown writes settings for a project's uv.lock, a poetry.lock, a pdm.lock, a pylock.toml or a "
            f"requirements file, not {source.label}{why}"
        )
    if settings_format is not None and source.kind != UV:
        raise SourceError(
            f"--lockdown-format {settings_format} writes uv's environment variables, so it takes a uv.lock, not "
            f"{source.label}: whether pip's PIP_ONLY_BINARY and PIP_NO_BINARY keep --only-binary before "
            "--no-binary hasn't been checked"
        )
    return source


def existing_settings(source: Source) -> str | None:
    """Why --lockdown won't plan for this input because it already has build settings, or None when it has none."""
    already = f"{source.label}: --lockdown plans from an input without build settings, so remove them first (or run "
    already += "without --lockdown to check the input as it is)"
    if source.kind == UV:
        found = uv_settings_file(source)
        if found is not None and (keys := [k for k in _UV_BUILD_RESTRICTIONS if k in found[1]]):
            return f"{already}: {found[0]} sets {', '.join(keys)}"
    elif source.kind == POETRY:
        # Settings already in poetry.toml: like a uv project's, they'd make the check's view differ from the plan's.
        if keys := _poetry_build_settings(source):
            return f"{already}: poetry.toml sets {', '.join(f'installer.{k}' for k in keys)}"
    elif source.kind == PDM:
        # PDM reads these keys from pyproject.toml only (Project.get_setting); env vars override them but aren't read.
        if keys := _pdm_build_settings(source):
            return f"{already}: pyproject.toml sets {', '.join(f'tool.pdm.resolution.{k}' for k in keys)}"
    elif source.kind == PYLOCK:
        pass  # the options go on the command line: the lock holds none
    else:
        fc = source.format_control
        if fc is not None and (fc.no_binary or fc.only_binary):
            return f"{already}: it has --only-binary or --no-binary lines"
    if set_already := sorted({p.name for p in _packages(source) if p.no_binary or p.only_binary}, key=str.lower):
        return f"{already}: they apply to {', '.join(set_already[:3])}{', …' * (len(set_already) > 3)}"
    return None


def _poetry_build_settings(source: Source) -> list[str]:
    """The binary settings the poetry.toml beside the lock (where `poetry config --local` writes) has in [installer]:
    one that can't be read counts as having them."""
    if source.path is None:
        return []
    path = _input_folder(source.path) / "poetry.toml"
    if not path.exists():
        return []
    try:
        installer = tomllib.loads(path.read_text(encoding="utf-8-sig")).get("installer", {})
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return ["no-binary", "only-binary"]
    if not isinstance(installer, dict):
        return ["no-binary", "only-binary"]
    return [k for k in ("no-binary", "only-binary") if k in installer]


def _pdm_build_settings(source: Source) -> list[str]:
    """The binary settings PDM already reads from the project's pyproject.toml, where they'd clash with a plan:
    one that can't be read counts as having them."""
    if source.path is None:
        return []
    path = source.pdm_pyproject or _input_folder(source.path) / "pyproject.toml"
    if not path.exists():
        return []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return ["no-binary", "only-binary"]
    pdm = data.get("tool", {}).get("pdm", {}) if isinstance(data.get("tool", {}), dict) else {}
    resolution = pdm.get("resolution", {}) if isinstance(pdm, dict) else {}
    if not isinstance(resolution, dict):
        return ["no-binary", "only-binary"]
    return [k for k in ("no-binary", "only-binary") if k in resolution]


def _lock_tables(source: Source, key: str) -> list[dict]:
    """The lock's own package tables (poetry.lock's `package`, pylock.toml's `packages`), read again for what the
    check keeps no copy of: a non-index package's URL or path."""
    assert source.path is not None
    try:
        tables = tomllib.loads(source.path.read_text(encoding="utf-8")).get(key, [])
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise SourceError(f"{source.path}: couldn't read it again for --lockdown ({e})") from None
    return [t for t in tables if isinstance(t, dict)] if isinstance(tables, list) else []


def _source_trees(source: Source) -> list[Build]:
    """A poetry.lock's or pylock.toml's non-index packages that build from their own source: not a wheel's URL or
    path. One the lock doesn't say is a wheel counts as a build."""
    if source.path is None:
        return []
    if source.kind == PDM:
        key, kinds = "package", _PDM_SOURCE_TREES
    elif source.kind == POETRY:
        key, kinds = "package", _POETRY_SOURCE_TREES
    else:
        key, kinds = "packages", _PYLOCK_SOURCE_TREES
    tables: dict[tuple[str, object], list[dict]] = {}
    for t in _lock_tables(source, key):
        tables.setdefault((canonicalize_name(str(t.get("name", ""))), t.get("version")), []).append(t)
    out: list[Build] = []
    for p in _packages(source):
        if p.skip not in kinds:  # a package skipped as a private index is from an index: the settings cover it
            continue
        where: list[object] = []
        for t in tables.get((p.key, p.version), []):
            if source.kind == POETRY:
                src = t.get("source")
                where.append(src.get("url") if isinstance(src, dict) else None)
            elif source.kind == PDM:
                where += [t.get("url"), t.get("path")]
            elif isinstance(archive := t.get("archive"), dict):
                where += [archive.get("url"), archive.get("path")]
        if any(isinstance(w, str) and _is_wheel_name(w) for w in where):
            continue
        out.append(Build(p.name, p.version, direct=p.skip))
    return out


def uv_settings_file(source: Source) -> tuple[Path, dict] | None:
    """The file uv reads this uv.lock's project settings from, as uv finds it, and its settings."""
    if source.path is None:
        return None
    folder = _input_folder(source.path)
    return _find_uv_settings(folder, folder / "pyproject.toml")


@dataclass(frozen=True)
class WriteTarget:
    """The project-local file and its contents before any lookups for the plan."""

    path: Path
    original: bytes
    # pip: the generated requirements file whose .in source `path` is, with its contents when planned (a change to
    # either while planning stops the write), and what to say about regenerating it.
    compiled: Path | None = None
    compiled_original: bytes | None = None
    # The tool that generated it ("" when only its --hash or `# via` lines say so) and the command its header records.
    tool: str | None = None
    command: tuple[str, ...] | None = None


def write_target(source: Source) -> WriteTarget:
    """Select the settings file without editing it. Never write inherited or linked settings."""
    if source.kind == "requirements" and source.path is not None:
        return _requirements_target(source)
    if source.kind != UV or source.path is None:
        what = (
            "poetry.toml"
            if source.kind == POETRY
            else "[tool.pdm.resolution] in pyproject.toml"
            if source.kind == PDM
            else "the install command"
            if source.kind == PYLOCK
            else ""
        )
        raise SourceError(
            "--write takes a project's uv.lock or a requirements file"
            + (f": add what lockdown prints to {what} yourself" if what else "")
        )
    here = _input_folder(source.path)
    found = uv_settings_file(source)
    if found is not None and found[0].parent != here:
        raise SourceError(f"--write won't change or hide inherited uv settings from {found[0]}")
    path = found[0] if found is not None else here / "pyproject.toml"
    return WriteTarget(path, _replaceable(path, "settings file"))


def _replaceable(path: Path, what: str) -> bytes:
    """The file's bytes, if --write may replace it."""
    if path.is_symlink() or not path.is_file():
        raise SourceError(f"--write needs an existing, regular project {what}, not {path}")
    # The file is replaced, not edited in place: that would get around a read-only file and split a hard link.
    if not os.access(path, os.W_OK):
        raise SourceError(f"{path}: --write won't replace a read-only {what}")
    try:
        if path.stat().st_nlink > 1:
            raise SourceError(f"{path}: --write won't replace a {what} with other hard links to it")
        return path.read_bytes()
    except OSError as e:
        raise SourceError(f"{path}: couldn't read the {what} for --write ({e})") from None


def _requirements_text(path: Path, data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SourceError(f"{path}: --write edits only UTF-8 requirements files") from None


def _pip_build_option(text: str) -> str | None:
    """The first line that sets --only-binary, --no-binary or --prefer-binary, spelled out or as a prefix optparse
    may expand to one (`--no-b`, `--only-b`; older pips take `--o`), anywhere on the line."""
    for _, raw in _numbered_lines(text):
        line = _COMMENT_RE.split(raw, 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        try:
            tokens = shlex.split(line)
        except ValueError:
            tokens = line.split()
        for token in tokens:
            option = token.partition("=")[0]
            if option in _PIP_BUILD_OPTIONS or (
                len(option) > 2
                and option.startswith("--")
                and option not in _PIP_FILE_OPTIONS
                and any(name.startswith(option) for name in _PIP_BUILD_OPTIONS)
            ):
                return line
    return None


def _compiled_by(text: str, has_hashes: bool) -> tuple[str, list[str] | None] | None:
    """Whether a requirements file is generated, so regenerating it drops lines added to it: (the tool, the command
    its header records), or None. The tool is "" when only the file's --hash or `# via` lines say so."""
    header: list[str] = []
    for line in text.splitlines():
        if not line.strip().startswith("#"):
            break
        header.append(line.strip().lstrip("#").strip())
    said = " ".join(header).lower()
    tool = (
        "pip-compile"
        if "autogenerated by pip-compile" in said
        else "uv pip compile"
        if "uv pip compile" in said
        else ""
    )
    if tool:
        for line in header:
            if line.startswith(tool):
                try:
                    return tool, shlex.split(line)[len(tool.split()) :]
                except ValueError:
                    return tool, line.split()[len(tool.split()) :]
        return tool, None
    if has_hashes or any(_VIA_COMMENT_RE.match(line.lstrip()) for line in text.splitlines()):
        return "", None
    return None


def _compiled_from(tool: str, command: list[str] | None, compiled: Path, source_in: Path) -> bool:
    """Whether the header's command compiles `source_in`, as far as it says: it names the file, or it's pip-compile
    with no input named, which reads requirements.in."""
    if command is None:
        return True
    named = [Path(token.partition("=")[2] or token).name for token in command]
    if source_in.name in named:
        return True
    inputs = [n for n in named if Path(n).suffix in (".in", ".txt", ".toml", ".py", ".cfg") and n != compiled.name]
    return tool == "pip-compile" and not inputs and source_in.name == "requirements.in"


def compile_note(target: WriteTarget, plan: Plan) -> tuple[str, bool] | None:
    """For lines written to a .in: what regenerating the file pip reads does with them, and whether that's a warning.
    Only pip-compile's files get here: _requirements_target refuses the others. pip-tools 7.5.0 and later copy the
    lines `:all:` first (OutputWriter.write_format_controls; checked with 7.5.0 and 7.7.0); 6.14.0 to 7.4.1 put the
    --no-binary lines first, which pip 26.3 reads as refusing those packages. The header doesn't record the version.
    pip-compile resolves under the lines too, so it needs the wheels on the machine it runs on."""
    if target.compiled is None:
        return None
    regenerate = f"regenerate {target.compiled.name} to apply them"
    if target.command is not None and "--no-emit-options" in target.command:
        return f"{regenerate}: pip-compile leaves them out while its command has --no-emit-options", True
    resolves = (
        "pip-compile resolves under these lines too, so regenerate on one of the checked targets (or in CI on one): "
        "elsewhere it can fail, or pick other pins where a pin has no wheel"
    )
    if plan._allowed_names():
        return (
            f"{regenerate} with pip-tools 7.5.0 or later (check `pip-compile --version`): older versions write the "
            f"--no-binary lines before --only-binary :all:, which pip reads as refusing those packages. {resolves}",
            True,
        )
    return f"{regenerate}: pip-compile copies them into it. {resolves}", False


def _requirements_target(source: Source) -> WriteTarget:
    """The requirements file pip reads, or the .in source of a generated one, which a regenerate copies the lines
    from: a line added to the generated file itself would be dropped the next time."""
    assert source.path is not None
    path = source.path
    fc = source.format_control
    if fc is not None and fc.prefer_binary:
        raise SourceError(f"{path}: --write won't add build settings beside --prefer-binary ({fc.prefer_binary})")
    # Read only for now: a generated file isn't replaced (its .in is), so it may be read-only or linked.
    try:
        original = path.read_bytes()
    except OSError as e:
        raise SourceError(f"{path}: couldn't read the requirements file for --write ({e})") from None
    text = _requirements_text(path, original)
    if line := _pip_build_option(text):
        raise SourceError(f"{path}: --write won't add build settings beside existing ones ({line})")
    compiled = _compiled_by(text, source.compiled)
    if compiled is None:
        if _replaceable(path, "requirements file") != original:
            raise SourceError(f"{path}: the requirements file changed while reading it; run --write again")
        return WriteTarget(path, original)
    tool, command = compiled
    how = f"by {tool}"
    source_in = path.with_suffix(".in")
    # Checked with uv 0.13.1: uv pip compile copies the lines only with --emit-build-options, and then writes the
    # --no-binary lines before --only-binary :all:, which pip reads as refusing to build the listed packages. A file
    # with no header may be uv's (--no-header), so it's refused too.
    instead = (
        "add the lines lockdown prints without --write to its source yourself and install with uv pip install, which "
        "reads them in either order, or move to a uv.lock and run wheelgap lockdown on that"
    )
    if tool == "uv pip compile":
        raise SourceError(
            f"{path} is generated by uv pip compile, which on a regenerate drops these lines (without "
            "--emit-build-options) or writes --no-binary before --only-binary :all: (with it), so pip would refuse "
            f"the packages that have to build: {instead.replace('its source', source_in.name)}"
        )
    if not tool:
        raise SourceError(
            f"{path} looks generated (it pins every requirement with --hash or has `# via` lines) but doesn't say by "
            "what, and a uv pip compile regenerate would drop these lines or write --no-binary before --only-binary "
            ":all:, so pip would refuse the packages that have to build: if pip-compile makes it, add the lines "
            "lockdown prints without --write to its .in and regenerate with pip-tools 7.5.0 or later (older ones "
            f"write them in that wrong order too); otherwise {instead}"
        )
    if source_in == path or not (source_in.exists() or source_in.is_symlink()):
        raise SourceError(
            f"{path} is generated {how}, so regenerating it would drop lines added to it: add the lines lockdown "
            "prints without --write to whatever generates it"
        )
    if not _compiled_from(tool, command, path, source_in):
        raise SourceError(
            f"{path} is generated {how} from something other than {source_in.name} ({' '.join(command or [])}): add "
            "the lines lockdown prints without --write to its input"
        )
    in_original = _replaceable(source_in, "requirements file")
    in_text = _requirements_text(source_in, in_original)
    if line := _pip_build_option(in_text):
        raise SourceError(f"{source_in}: --write won't add build settings beside existing ones ({line})")
    # Its own -r and -c files too, which the compiler reads with it.
    in_source = parse_requirements(source_in)
    in_fc = in_source.format_control
    if in_fc is not None and (in_fc.no_binary or in_fc.only_binary or in_fc.prefer_binary):
        raise SourceError(
            f"{source_in}: --write won't add build settings beside existing ones in the files it includes"
        )
    # The plan read the generated file, so it covers what the .in and its includes require only if every one is in
    # it. A requirement with a marker may be left out for the compiler's own platform.
    checked = {p.key for p in source.packages}
    if stale := sorted({p.name for p in in_source.packages if not p.skip and not p.markers and p.key not in checked}):
        raise SourceError(
            f"{path} doesn't have {', '.join(stale[:3])}{', …' * (len(stale) > 3)} from {source_in.name}: regenerate "
            "it, then run --write again"
        )
    return WriteTarget(
        source_in,
        in_original,
        compiled=path,
        compiled_original=original,
        tool=tool,
        command=tuple(command) if command is not None else None,
    )


def _edited_settings(target: WriteTarget, settings: list[str]) -> bytes:
    """Insert new lines without reserializing TOML. Keep a candidate only if it parses to exactly the intended edit."""
    original = target.original
    start = len(BOM_UTF8) if original.startswith(BOM_UTF8) else 0
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    data = tomllib.loads(original.decode("utf-8-sig"))
    standalone = target.path.name == "uv.toml"
    uv = data if standalone else data.setdefault("tool", {}).setdefault("uv", {})
    if any(k in uv for k in _UV_BUILD_RESTRICTIONS):
        raise SourceError(f"{target.path}: --write won't replace existing build settings")
    uv.update(tomllib.loads("\n".join(settings)))

    def lines(prefix: str = "") -> bytes:
        return newline.join((prefix + setting).encode("utf-8") for setting in settings) + newline

    def insert(at: int, added: bytes) -> bytes:
        # If this is after a header without a final line ending, supply the separator it needs.
        sep = newline if at > start and original[at - 1 : at] != b"\n" else b""
        return original[:at] + sep + added + original[at:]

    def candidates() -> Iterator[bytes]:
        if standalone:
            yield insert(start, lines())
            return
        at = start
        for line in original[start:].splitlines(keepends=True):
            at += len(line)
            header = line.strip(b" \t\r\n")
            if _UV_HEADER.fullmatch(header):
                yield insert(at, lines())
            elif _TOOL_TABLE.fullmatch(header):
                # For an existing [tool] table with dotted uv keys.
                yield insert(at, lines("uv."))
        # An absent or implicit table can be opened explicitly. Root-level dotted keys need the same spelling.
        yield insert(len(original), newline + b"[tool.uv]" + newline + lines())
        yield insert(start, lines("tool.uv."))

    for proposed in candidates():
        try:
            if tomllib.loads(proposed.decode("utf-8-sig")) == data:
                return proposed
        except tomllib.TOMLDecodeError:
            pass
    raise SourceError(f"{target.path}: --write can't safely edit this TOML layout; add the printed settings by hand")


def _edited_requirements(target: WriteTarget, settings: list[str]) -> bytes:
    """The option lines inserted at the top, after any leading comment block (a compiler's header), keeping the
    file's bytes otherwise: its BOM, line endings, comments and a missing final newline."""
    original = target.original
    start = len(BOM_UTF8) if original.startswith(BOM_UTF8) else 0
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    at = start
    for line in original[start:].splitlines(keepends=True):
        # A comment line never continues onto the next one in pip (join_lines), so the block ends cleanly.
        if not line.lstrip().startswith(b"#"):
            break
        at += len(line)
    sep = newline if at > start and original[at - 1 : at] not in (b"\n", b"\r") else b""
    added = newline.join(setting.encode("utf-8") for setting in settings) + newline
    return original[:at] + sep + added + original[at:]


def _check_requirements(written: Path, out: Plan, source: Source, target: WriteTarget) -> None:
    """Read the written file (beside the original, so its -r and -c lines resolve the same) as pip would, and keep it
    only if pip gets exactly the plan from it: the same requirements as before, every package wheel-only except the
    listed ones, and (for the file pip reads) no package the plan didn't check, from any file it includes."""
    before, after = parse_requirements(target.path), parse_requirements(written)

    def shape(read: Source) -> list[tuple[object, ...]]:
        return [(p.key, p.version, p.spec, p.skip, p.markers) for p in read.packages]

    fc = after.format_control
    listed = {canonicalize_name(n) for n in out._allowed_names()}
    if fc is None or fc.only_binary != {":all:"} or fc.no_binary != listed or shape(after) != shape(before):
        raise SourceError(
            f"{target.path}: --write can't safely edit this requirements file; add the lines lockdown prints "
            "without --write by hand"
        )
    if target.compiled is None:
        checked = {p.key for p in source.packages}
        if unchecked := sorted({p.name for p in after.packages if not p.skip and p.key not in checked}):
            raise SourceError(
                f"{target.path}: the plan didn't check {', '.join(unchecked)}, which pip installs from it"
            )


def write_settings(out: Plan, source: Source, target: WriteTarget) -> None:
    """Apply a complete plan to the checked file with a same-directory atomic replacement."""
    what = "uv settings" if out.installer == UV else "the requirements file"
    if not out.complete or out.narrowed or out.missing:
        reason = (
            "packages are missing on a checked target"
            if out.missing
            else "only selected extras or groups were checked"
            if out.narrowed
            else "the lockdown plan is incomplete"
        )
        raise SourceError(f"--write won't change {what}: {reason}; run without --write to see the plan")

    def unchanged() -> None:
        if write_target(source) != target:
            changed = "uv settings" if out.installer == UV else "requirements"
            raise SourceError(f"{target.path}: {changed} changed while planning; run --write again")

    path = target.path
    temp: Path | None = None
    try:
        unchanged()
        if out.installer == UV:
            proposed = _edited_settings(target, out.settings())
        else:
            proposed = _edited_requirements(target, out.settings())
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
            temp = Path(handle.name)
            handle.write(proposed)
            handle.flush()
            os.fsync(handle.fileno())
        if out.installer == PIP:
            _check_requirements(temp, out, source, target)
        # Don't change the original's read/write permissions when replacing it with the temp file.
        temp.chmod(stat.S_IMODE(path.stat().st_mode))
        unchanged()
        os.replace(temp, path)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise SourceError(f"{path}: couldn't write {what} ({e})") from None
    finally:
        if temp is not None:
            with suppress(OSError):
                temp.unlink(missing_ok=True)


def _packages(source: Source) -> list:
    return [v for p in source.packages for v in p.variants]


def _is_wheel_name(name: str) -> bool:
    return name.split("?", 1)[0].split("#", 1)[0].lower().endswith(".whl")


def plan(source: Source, rows: list[Row], targets: list[Target]) -> Plan:
    """What builds where, and what the settings must allow. `rows`: every checked row, --ignore'd ones included,
    since an ignored package still installs."""
    can_build = [t for t in targets if t.builds_sdists]
    if not can_build:
        raise SourceError("--lockdown: none of the targets checked builds from source (Pyodide, iOS and Android don't)")
    if source.kind == UV:
        out = Plan(UV, "pyproject.toml", can_build, table="[tool.uv]", narrowed=source.uv_selection is not None)
        found = uv_settings_file(source)
        if found is not None and source.path is not None:
            config = found[0]
            # uv reads one settings file: a uv.toml beside the lock wins over pyproject.toml, and a parent folder's
            # file counts when the project has none of its own (adding a [tool.uv] table here would hide it).
            here = _input_folder(source.path)
            out.file = config.name if config.parent == here else str(config)
            out.shared = config.parent != here
            out.table = None if config.name == "uv.toml" else "[tool.uv]"
    elif source.kind == POETRY:
        # Poetry's binary settings go in the project's poetry.toml; a selection drops the lock's tables
        # (sources._select_poetry), so their absence says only some groups or extras were checked.
        out = Plan(POETRY, "poetry.toml", can_build, table="[installer]", narrowed=source.poetry_tables is None)
    elif source.kind == PDM:
        # PDM's binary keys go in the project's pyproject.toml; a group selection drops the lock's groups
        # (sources._select_pdm_groups), so their absence says only some groups were checked.
        out = Plan(PDM, "pyproject.toml", can_build, table="[tool.pdm.resolution]", narrowed=source.pdm_groups is None)
    elif source.kind == PYLOCK:
        out = Plan(PIP, source.shown, can_build, command=f"pip install -r {shlex.quote(source.shown)}")
    else:
        out = Plan(PIP, source.shown, can_build)
        if not source.compiled and source.deps_paths is None:
            out.uncovered = (
                "only the requirements in the file were checked, not what they install in turn: run with --deps, or "
                "on a file with a --hash for every requirement (pip-compile or uv pip compile --generate-hashes), "
                "which pip installs nothing beyond"
            )
    by_key: dict[str, list[Row]] = {}
    for r in rows:
        by_key.setdefault(r.package.key, []).append(r)
    checked: dict[str, Build] = {}
    for key, group in by_key.items():
        pkg = group[0].package
        build = Build(pkg.name, pkg.version)
        missing_on: list[Target] = []
        unknown = False
        for t in can_build:
            statuses = {r.results.get(t) for r in group}
            if Status.UNKNOWN in statuses:
                unknown = True
            if Status.SOURCE in statuses:
                build.on.append(t)
            if Status.WHEEL in statuses:
                build.wheel_on.append(t)
            if Status.MISSING in statuses:
                missing_on.append(t)
        versions = {r.package.version for r in group}
        build.version = versions.pop() if len(versions) == 1 else None
        checked[key] = build
        if unknown:
            out.unknown.append(pkg.name)
        elif build.on and build.wheel_on:
            out.split.append(build)
        elif build.on:
            out.allowed.append(build)
        if missing_on and not unknown:
            out.missing.append(Build(pkg.name, build.version, on=missing_on))
    if source.kind == UV:
        first_party = {source.packages[i].key for i in source.roots}
        listed = {canonicalize_name(b.name) for b in out.allowed}
        for entry in source.uv_packages or []:
            src = entry.get("source")
            kind = next((k for k in _UV_SOURCE_TREES if isinstance(src, dict) and k in src), None)
            key = canonicalize_name(str(entry.get("name", "")))
            # A git, path, directory or URL entry uv builds: one the lock records wheels for is a wheel, and the
            # project's own workspace members build under no-build anyway (uv's Lock::to_dist).
            if (
                kind is None
                or not isinstance(src, dict)
                or "registry" in src
                or entry.get("wheels")
                or key in first_party
                or key in listed
            ):
                continue
            name, version = str(entry.get("name")), entry.get("version")
            registry = checked.get(key)
            if registry is not None and registry.wheel_on:
                # The same name from an index has wheels: uv's settings go by name, so letting this one build
                # would take that one's wheels away everywhere. No setting allows only this one.
                out.split.append(Build(name, None, on=registry.on, wheel_on=registry.wheel_on, direct=kind))
                continue
            out.allowed.append(Build(name, version if isinstance(version, str) else None, direct=kind))
            listed.add(key)
    elif source.kind == POETRY:
        # Poetry builds them whatever its settings say, so no setting lists them.
        out.direct = _source_trees(source)
        # A package from another index that wasn't looked up (a source that gave Poetry no hashes, so the lock
        # records no files): only-binary covers it, and whether it has wheels isn't known.
        out.unknown += sorted({p.name for p in _packages(source) if p.skip == "private index"} - set(out.unknown))
    elif source.kind == PDM:
        # PDM builds them whatever these keys say, so no setting lists them.
        out.direct = _source_trees(source)
    elif source.kind == PYLOCK:
        # pip builds them anyway; uv pip only with --no-binary NAME, which pip doesn't mind for them: so listed.
        listed = {canonicalize_name(b.name) for b in out.allowed}
        for tree in _source_trees(source):
            key = canonicalize_name(tree.name)
            if key in listed:
                continue
            registry = checked.get(key)
            if registry is not None and registry.wheel_on:
                # As for uv.lock: --no-binary goes by name, so it would take the index package's wheels away too.
                out.split.append(Build(tree.name, None, on=registry.on, wheel_on=registry.wheel_on, direct=tree.direct))
                continue
            out.allowed.append(tree)
            listed.add(key)
    else:
        out.direct = [
            Build(p.name, p.version, direct=p.skip)
            for p in _packages(source)
            if p.skip in ("path", "url", "editable") and not _is_wheel_name(p.name)
        ]
        if out.direct and out.uncovered is None:
            out.uncovered = "what the path, URL and -e requirements install in turn wasn't checked"
    for builds in (out.allowed, out.split, out.missing):
        builds.sort(key=lambda b: b.name.lower())
    out.unknown.sort(key=str.lower)
    return out


def _floors(targets: list[Target]) -> str:
    """The libc and macOS versions the targets were checked at: a wheel for a newer one doesn't install on older."""
    floors = []
    families = {PLATFORMS[t.platform][0] for t in targets}
    if "manylinux" in families:
        floors.append("glibc " + ".".join(map(str, targets[0].glibc)))
    if "musllinux" in families:
        floors.append("musl " + ".".join(map(str, targets[0].musl)))
    if "macos" in families:
        floors.append("macOS " + ".".join(map(str, targets[0].macos)))
    return f"; {', '.join(floors)}" if floors else ""


def _count(targets: list[Target]) -> str:
    return "1 target" if len(targets) == 1 else f"{len(targets)} targets"


def _labels(targets: list[Target], multi_py: bool) -> str:
    return ", ".join(t.label(multi_py) for t in targets)


def _where(b: Build, plan: Plan, multi_py: bool) -> str:
    if b.direct:
        return f"built from its {b.direct} source"
    return "builds on every target" if len(b.on) == len(plan.targets) else f"builds on {_labels(b.on, multi_py)}"


def _fix_text(cells: list[fix.Cell], multi_py: bool) -> str:
    """One package's way out on the targets where it builds, from --fix's cells."""
    parts: dict[str, list[Target]] = {}
    for c in cells:
        if c.kind == fix.UPGRADE:
            what = f"upgrade to {c.version}"
            if c.held:  # #687: a uv.lock gap held back by packages that are upgraded with it
                what += f" with {', '.join(dict.fromkeys(p for p, _ in c.held))}"
        elif c.kind == fix.GAP_WHEEL:
            what = "a gap wheel (unofficial) from wheelgap's index"
        else:
            what = "no fix known"
        parts.setdefault(what, []).append(c.target)
    if len(parts) == 1:
        return next(iter(parts))
    return "; ".join(f"{what} on {_labels(on, multi_py)}" for what, on in parts.items())


def _cells(b: Build, fix_cells: list[fix.Cell] | None) -> list[fix.Cell]:
    on, key = set(b.on), canonicalize_name(b.name)
    return [c for c in fix_cells or [] if c.row.package.key == key and c.target in on]


def text_lines(
    plan: Plan,
    multi_py: bool,
    fix_cells: list[fix.Cell] | None,
    code: Callable[[str], str] = str,
    warn: Callable[[str], str] = str,
    dim: Callable[[str], str] = str,
    settings_format: str | None = None,
    written: WriteTarget | None = None,
) -> list[str]:
    out: list[str] = []
    builds = plan.allowed + plan.split
    n = len(builds)
    if n:
        what = "1 package builds" if n == 1 else f"{n} packages build"
        out.append(f"{what} from source when installed, running {'its' if n == 1 else 'their'} own build code:")
        width = max(len(f"{b.name} {b.version or ''}".strip()) for b in builds)
        for b in builds:
            name = f"{b.name} {b.version or ''}".strip().ljust(width)
            if b in plan.split and b.direct:
                by_name = "uv's settings go" if plan.installer == UV else "--no-binary goes"
                out.append(
                    f"  {name}  built from its {b.direct} source, and the index's {b.name} has wheels → {by_name} "
                    "by name, so none lets only this one build"
                )
            elif b in plan.split:
                if fix_cells is None:  # offline: --lockdown turns --fix on otherwise
                    way = "a way out needs PyPI: run without --offline"
                elif cells := _cells(b, fix_cells):
                    way = _fix_text(cells, multi_py)
                else:
                    way = "no fix looked up"
                out.append(f"  {name}  {_where(b, plan, multi_py)}, a wheel elsewhere → {way}")
            else:
                out.append(f"  {name}  {_where(b, plan, multi_py)} → allowed below")
    else:
        out.append(f"No package builds from source on the {_count(plan.targets)} checked.")
    out.append("")
    if written is not None and plan.installer == UV:
        table = f" ({plan.table})" if plan.table else ""
        out.append(f"Wrote these uv settings to {written.path}{table}:")
        settings = plan.settings()
    elif written is not None:
        source = f", the source {written.compiled.name} is compiled from" if written.compiled is not None else ""
        out.append(f"Wrote these lines to {written.path}{source}, in this order:")
        settings = plan.settings()
    elif settings_format is not None:
        where = "in a Dockerfile" if settings_format == "dockerfile" else "in a CI job's environment"
        out.append(f"To stop every other package from building, set these environment variables {where}:")
        settings = plan.env_settings(dockerfile=settings_format == "dockerfile")
    elif plan.command is not None:
        out.append(
            "To stop every other package from building, install from the lock's folder with these options, "
            "--only-binary :all: first (pip 26.3 or later; uv pip install -r takes the same options in either order):"
        )
        settings = [f"{plan.command} {' '.join(plan.settings())}"]
    elif plan.installer == POETRY:
        out.append(
            f"To stop every other package from building, add these keys to the {plan.table} table in {plan.file} "
            "beside the lock (start the table if there isn't one; Poetry "
            f"{'2.2.0' if plan.allowed else '2.0.0'} or later):"
        )
        settings = plan.settings()
    elif plan.installer == PDM:
        out.append(
            f"To stop every other package from building, add these keys to the {plan.table} table in {plan.file} "
            "beside the lock (start the table if there isn't one; PDM 2.15.0 or later):"
        )
        settings = plan.settings()
    elif plan.installer == UV and plan.table:
        out.append(
            f"To stop every other package from building, add these keys to the {plan.table} table in {plan.file} "
            "(start the table if there isn't one):"
        )
        settings = plan.settings()
    elif plan.installer == UV:
        out.append(f"To stop every other package from building, add these keys to {plan.file}:")
        settings = plan.settings()
    else:
        out.append(f"To stop every other package from building, add these lines to {plan.file}, in this order:")
        settings = plan.settings()
    out.append("")
    out.extend(f"  {code(line)}" for line in settings)
    out.append("")
    if written is not None and (note := compile_note(written, plan)):
        text = note[0][0].upper() + note[0][1:] + "."
        out.append(warn(f"! {text}") if note[1] else text)
    if plan.shared and settings_format is None:
        out.append(
            warn(
                f"! uv reads this project's settings from {plan.file}, a parent folder's file, so they apply to every "
                "project under that folder. A [tool.uv] table in the project's own pyproject.toml would hide that file."
            )
        )
    if plan.installer == POETRY:
        older = (
            "Poetry 2.0 and 2.1 let only-binary's :all: win over a name in no-binary, so they refuse the listed "
            "packages too, and 1.x has no only-binary. "
            if plan.allowed
            else "Poetry 1.x has no only-binary. "
        )
        out.append(
            dim(
                f"{older}POETRY_INSTALLER_ONLY_BINARY and POETRY_INSTALLER_NO_BINARY, where they're set, take the "
                "place of these keys."
            )
        )
    elif plan.installer == PDM:
        out.append(dim("PDM_ONLY_BINARY and PDM_NO_BINARY, where they're set, take the place of these keys."))
        out.append(
            "Then run `pdm lock` and commit pdm.lock: from PDM 2.16.0 on, the lock's content hash covers "
            "[tool.pdm.resolution], so `pdm install --check` fails on the old lock and `pdm install` rewrites it."
        )
    if plan.allowed and plan.installer == POETRY:
        out.append(
            dim(
                "A package in no-binary still builds, always from source. Poetry installs what its build needs "
                "(setuptools, cmake, ...) with its global settings, not poetry.toml's, so these keys don't stop that "
                "from building, and wheelgap doesn't check it."
            )
        )
    elif plan.allowed:
        listed = (
            "UV_NO_BINARY_PACKAGE"
            if settings_format is not None
            else "no-binary-package"
            if plan.installer == UV
            else "no-binary"
            if plan.installer == PDM
            else "--no-binary"
        )
        out.append(
            dim(
                f"A package in {listed} still builds, always from source. What its build needs (setuptools, cmake, "
                "...) then installs only from wheels, and wheelgap doesn't check that."
            )
        )
    if plan.command is not None and (trees := [b.name for b in plan.allowed if b.direct]):
        out.append(
            dim(
                f"pip builds a directory, vcs or archive entry whatever --only-binary says, and uv pip only when a "
                f"--no-binary option names it, so these are listed: {', '.join(trees)}."
            )
        )
    if plan.split:
        index = [b.name for b in plan.split if not b.direct]
        if index:
            one = len(index) == 1
            it, has, verb = ("it", "has", "builds") if one else ("them", "have", "build")
            out.append(
                warn(
                    f"! Not complete: {', '.join(index)} {has} a wheel on some targets and {verb} on others. Listing "
                    f"{it} would make {it} build everywhere, so give {it} a wheel first (the way out is above); until "
                    f"then these settings refuse to build {it}."
                )
            )
        if trees := [b.name for b in plan.split if b.direct]:
            out.append(warn(f"! Not complete: the settings can't let {', '.join(trees)} build (see above)."))
    if plan.unknown:
        out.append(
            warn(
                f"! Not complete: couldn't look up {', '.join(plan.unknown)}, so wheelgap can't say whether "
                f"{'it builds' if len(plan.unknown) == 1 else 'they build'}."
            )
        )
    if plan.uncovered:
        out.append(warn(f"! Not complete: {plan.uncovered}."))
    if plan.missing:
        names = ", ".join(f"{b.name} ({_labels(b.on, multi_py)})" for b in plan.missing[:5])
        if len(plan.missing) > 5:
            names += f" and {len(plan.missing) - 5} more"
        out.append(warn(f"! No wheel and no sdist, so these fail to install with or without the settings: {names}."))
    if plan.direct and plan.installer in (POETRY, PDM):
        out.append(
            dim(
                f"{'Poetry' if plan.installer == POETRY else 'PDM'} builds a git, path or URL dependency whatever "
                f"these keys say, so it isn't listed: {', '.join(b.name for b in plan.direct)}."
            )
        )
    elif plan.direct:
        names = ", ".join(b.name for b in plan.direct)
        out.append(
            dim(
                "pip still builds a requirement given by path, URL or -e (unless it's a wheel), whatever "
                f"--only-binary says, and what it installs in turn isn't checked here: {names}. uv pip refuses to "
                "build a path or URL one under these settings unless a --no-binary line names it."
            )
        )
    if plan.narrowed:
        out.append(
            dim(
                "These cover the extras and groups this run checked. Without --extra, --group, --no-dev or "
                "--only-group, wheelgap checks them all."
            )
        )
    out.append(
        dim(
            f"These hold for the {_count(plan.targets)} checked "
            f"({_labels(plan.targets, multi_py)}{_floors(plan.targets)}). "
            "On another platform, Python or an older glibc, a package may need a build these settings refuse: check "
            "every target you install on (-t, -p, --glibc, or [tool.wheelgap])."
        )
    )
    if settings_format is not None:
        # A parent folder's file applies to every project under it, so say so where the file is named.
        shared = ", a parent folder's file, so they'd apply to every project under it" if plan.shared else ""
        out.append(
            dim(
                "wheelgap reads build settings from the project's files, not the environment, so `wheelgap --fail-on "
                "missing` can't see these: to gate a change that adds a build, put the same settings in "
                f"{plan.file}{shared} too (run --lockdown without --lockdown-format)."
            )
        )
        out.append(
            dim(
                "Environment variables reach every uv command that runs with them, not only this project's: a later "
                "`uvx` or `uv tool install` that needs a build fails too."
            )
        )
        return out
    if plan.installer == PDM or plan.command is not None:
        what = (
            "pyproject.toml's [tool.pdm.resolution] keys" if plan.installer == PDM else "an install command's options"
        )
        out.append(
            dim(
                f"wheelgap doesn't read {what}, so `wheelgap --fail-on missing` can't be the gate for these: run "
                "wheelgap lockdown again when the lock changes, and a package that newly has to build is in its list."
            )
        )
        return out
    if plan.installer == POETRY:
        out.append(
            dim(
                'Once they\'re in poetry.toml, `wheelgap --fail-on missing` (or fail-on = "missing" in '
                "[tool.wheelgap]) is the gate: the packages listed still show as source, and a change that adds an "
                "index package needing a build shows it as missing and fails. wheelgap reads poetry.toml only, not "
                "POETRY_INSTALLER_ONLY_BINARY, POETRY_INSTALLER_NO_BINARY or Poetry's global config, and doesn't "
                "check git, path or URL dependencies."
            )
        )
        return out
    out.append(
        dim(
            'Once they\'re in, `wheelgap --fail-on missing` (or fail-on = "missing" in [tool.wheelgap]) is the gate: '
            "the packages listed still show as source, and a change that adds an index package needing a build "
            "shows it as missing and fails. wheelgap doesn't check git, path or URL dependencies."
        )
    )
    return out


def to_json(
    plan: Plan, multi_py: bool, fix_cells: list[fix.Cell] | None, settings_format: str | None = None
) -> dict[str, object]:
    def build_json(b: Build) -> dict[str, object]:
        out: dict[str, object] = {"name": b.name, "version": b.version}
        if b.direct:
            out["source"] = b.direct
        else:
            out["builds_on"] = [t.label(multi_py) for t in b.on]
        return out

    out: dict[str, object] = {
        "complete": plan.complete,
        "installer": plan.installer,
        "file": plan.file,
        "table": plan.table,
        "shared": plan.shared,
        "settings": "\n".join(
            plan.env_settings(dockerfile=settings_format == "dockerfile")
            if settings_format is not None
            else plan.settings()
        )
        + "\n",
        "targets": [t.label(multi_py) for t in plan.targets],
        "allowed": [build_json(b) for b in plan.allowed],
        "split": [
            {
                **build_json(b),
                "builds_on": [t.label(multi_py) for t in b.on],
                "wheel_on": [t.label(multi_py) for t in b.wheel_on],
                "fix": {c.target.label(multi_py): fix.to_json(c) for c in _cells(b, fix_cells)}
                if fix_cells is not None
                else None,
            }
            for b in plan.split
        ],
        "unknown": plan.unknown,
        "missing": [
            {"name": b.name, "version": b.version, "on": [t.label(multi_py) for t in b.on]} for b in plan.missing
        ],
        "direct": [{"name": b.name, "source": b.direct} for b in plan.direct],
        "uncovered": plan.uncovered,
        "narrowed": plan.narrowed,
    }
    if settings_format is not None:
        out["format"] = settings_format
    if plan.command is not None:
        out["command"] = f"{plan.command} {' '.join(plan.settings())}"
    return out


# The GitHub Action's `lockdown` input (#922) runs the plain check with `--fail-on missing` and, through this
# variable, asks for `gate` in its --json report (`lockdown_gate`), and for `settings_in_force` on each side of
# `wheelgap diff --json` (`build_settings`). Neither is a public interface: the Action and wheelgap ship together.
ACTION_VARIABLE = "_WHEELGAP_ACTION_LOCKDOWN"


def settings_in_force(path: Path) -> dict[str, object] | None:
    """The build settings uv sync applies to a uv.lock, or pip to a requirements file, in a form two can be compared
    in (the Action, with compare-to: did the change edit them?). None for any other input, or one that can't be
    read: then the two sides never compare as the same."""
    try:
        kind = file_kind(path)
        if kind == UV:
            policy = _uv_build_policy(_lock_uv_layers(path))

            def on(value: str | bool | None) -> bool | None:
                return True if isinstance(value, str) else value

            return {
                "installer": UV,
                "no-build": on(policy.no_build),
                "no-binary": on(policy.no_binary),
                "no-build-package": sorted(policy.no_build_package),
                "no-binary-package": sorted(policy.no_binary_package),
            }
        if kind == "requirements":
            source = parse_requirements(path)
            fc = source.format_control
            return {
                "installer": PIP,
                "only-binary": sorted(fc.only_binary) if fc is not None else [],
                "no-binary": sorted(fc.no_binary) if fc is not None else [],
            }
    except (OSError, ValueError, SourceError):
        pass
    return None


def gate(
    sources: list[Source],
    rows: list[Row],
    targets: list[Target],
    fix_cells: list[fix.Cell] | None,
    multi_py: bool,
    advisory: frozenset[Target] = frozenset(),
) -> dict[str, object]:
    """For the Action's lockdown input: with build settings in, the packages `--fail-on missing` fails because the
    settings refuse to build them (`blocked`), those with no wheel and no sdist at all (`missing`), and the lines that
    would allow the blocked ones that can be allowed exactly (`allow`). Without settings, `settings` is None and the
    Action shows the lockdown plan instead; an input lockdown can't plan for is `refused`, with the reason."""
    try:
        source = plannable(sources)
    except SourceError as e:
        return {"refused": str(e)}
    if source.kind not in (UV, "requirements"):
        # A pdm.lock's settings are in pyproject.toml, which the check doesn't apply, and a pylock.toml's go on the
        # install command, which nothing here reads: the gate couldn't see them, so it would pass every build. The
        # check applies a poetry.lock's poetry.toml, but this input doesn't plan its allow lines yet.
        return {
            "refused": f"{source.label}: the Action's lockdown input takes a project's uv.lock or a requirements file; "
            "run wheelgap lockdown on it for the plan"
        }
    if existing_settings(source) is None:
        return {"settings": None}
    can_build = [t for t in targets if t.builds_sdists]
    if source.kind == UV:
        found = uv_settings_file(source)
        uv = found[1] if found is not None else {}
        here = _input_folder(source.path) if source.path is not None else None
        settings: dict[str, object] = {
            "installer": UV,
            "file": None if found is None else found[0].name if found[0].parent == here else str(found[0]),
            "table": None if found is None or found[0].name == "uv.toml" else "[tool.uv]",
        }
        # A name in no-binary-package builds under no-build = true, but not while no-binary is set at all (uv's
        # NoBinary::from_args ignores the list then) or while no-build-package names it.
        blanket = uv.get("no-build") is True and "no-binary" not in uv
        listed = uv.get("no-binary-package", [])
        listed = listed if isinstance(listed, list) and all(isinstance(n, str) for n in listed) else None
        refused_by_name = {canonicalize_name(n) for n in uv.get("no-build-package", []) if isinstance(n, str)}
    else:
        fc = source.format_control
        settings = {"installer": PIP, "file": source.shown, "table": None}
        blanket = fc is not None and ":all:" in fc.only_binary and ":all:" not in fc.no_binary
        # pip reads a --no-binary NAME after --only-binary :all: as building NAME, whatever came before it.
        listed, refused_by_name = [], set()
    settings["no_build"] = blanket
    by_key: dict[str, list[Row]] = {}
    for r in rows:
        by_key.setdefault(r.package.key, []).append(r)
    blocked: list[dict[str, object]] = []
    missing: list[dict[str, object]] = []
    unknown: list[str] = []
    allowed: list[str] = []
    for key, group in by_key.items():
        builds_on: list[Target] = []
        wheel_on: list[Target] = []
        missing_on: list[Target] = []
        for t in targets:
            statuses = {r.results.get(t) for r in group}
            if t in can_build and (Status.WHEEL in statuses or Status.BUNDLED in statuses):
                wheel_on.append(t)  # listing it would take this wheel away, on any target
            if t in advisory:
                continue  # as for --fail-on: an advisory target's gaps don't fail the run
            for r in group:
                if t in r.ignored or r.results.get(t) is not Status.MISSING:
                    continue
                pkg = r.package
                # The same check without the settings' wheel-only rule: a build there is what they refuse.
                files = None if pkg.error else pkg.files
                free = status_for(files, t, yanked=pkg.yanked, no_binary=pkg.no_binary)
                where = builds_on if pkg.only_binary and free is Status.SOURCE else missing_on
                if t not in where:
                    where.append(t)
        if any(
            r.results.get(t) is Status.UNKNOWN and t not in r.ignored and t not in advisory
            for r in group
            for t in targets
        ):
            unknown.append(group[0].package.name)
        versions = {r.package.version for r in group}
        version = versions.pop() if len(versions) == 1 else None
        name = group[0].package.name
        if builds_on:
            exact = blanket and not wheel_on and key not in refused_by_name
            on = set(builds_on)
            cells = [c for c in fix_cells or [] if c.row.package.key == key and c.target in on]
            blocked.append(
                {
                    "name": name,
                    "version": version,
                    "builds_on": [t.label(multi_py) for t in builds_on],
                    "wheel_on": [t.label(multi_py) for t in wheel_on],
                    "allowed_exactly": exact,
                    "named": key in refused_by_name,  # uv's no-build-package names it
                    "fix": {c.target.label(multi_py): fix.to_json(c) for c in cells} if fix_cells is not None else None,
                }
            )
            if exact:
                allowed.append(name)
        if missing_on:
            missing.append({"name": name, "version": version, "on": [t.label(multi_py) for t in missing_on]})
    allow: list[str] | None = None
    if blanket and listed is not None:
        new = sorted(set(allowed), key=str.lower)
        if settings["installer"] == UV:
            known = {canonicalize_name(n) for n in listed}
            names = listed + [n for n in new if canonicalize_name(n) not in known]
            allow = [f"no-binary-package = [{', '.join(json.dumps(n) for n in names)}]"] if new else []
        else:
            allow = [f"--no-binary {n}" for n in new]
    return {
        "settings": settings,
        "blocked": sorted(blocked, key=lambda b: str(b["name"]).lower()),
        "missing": sorted(missing, key=lambda b: str(b["name"]).lower()),
        "unknown": sorted(set(unknown), key=str.lower),
        "allow": allow,
    }
