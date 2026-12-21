"""--explain --build-info: what a `source` build needs, from the [build-system] table of the sdist's pyproject.toml.

Only sdists of releases that positively come from PyPI (origin.known_pypi) are read, the file is
the one pip would read (see pypi.fetch_sdist_pyproject), and where any of that is in doubt there is no answer.
What is said is what the requirements prove: a requirement wheelgap doesn't map is shown by name, and "no compiler"
only follows from a backend that can't run one.
"""

from __future__ import annotations

import http.client
import posixpath
import re
import urllib.error
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import InvalidSdistFilename, canonicalize_name, parse_sdist_filename
from packaging.version import InvalidVersion, Version

from . import cache, origin, pypi
from .check import marker_holds
from .sources import Package, Source
from .targets import DISTROS, Target, TargetError, parse_version_pair

RUST = "a Rust toolchain"
CMAKE = "CMake and a C/C++ compiler"
COMPILER = "a C/C++ compiler"
FORTRAN = "a Fortran compiler"
BLAS = "a BLAS/LAPACK library"
NEEDS = {
    "maturin": RUST,
    "setuptools-rust": RUST,
    "scikit-build-core": CMAKE,
    "scikit-build": CMAKE,
    "cmake": CMAKE,
    "cython": COMPILER,
    "meson-python": COMPILER,
}
POETRY = "poetry.core.masonry.api"
# Backends that can't run a compiler, and the requirements that provide them. poetry-core's only counts without a
# build script, and none of them in-tree.
PURE_BACKENDS = {
    "flit_core.buildapi": {"flit-core", "flit"},
    "flit.buildapi": {"flit"},
    POETRY: {"poetry-core"},
}
_BACKEND = re.compile(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*(:[A-Za-z_]\w*(\.[A-Za-z_]\w*)*)?", re.ASCII)
_SPECIFIER = re.compile(r"[A-Za-z0-9.*+!=<>~,_-]*", re.ASCII)  # `===` takes any text: that isn't shown
PYPI_FILES = "files.pythonhosted.org"

TIMEOUT = 10.0  # seconds, per request
DEADLINE = 30.0  # seconds for all of them
WORKERS = 4

# (index, name, version, sha256 or ""): one lookup and one cache entry each. The sha256 is the lock's, so a lock
# can't answer for another lock's release; "" is a release whose sdist URL the index gives.
Release = tuple[str, str, str, str]


@dataclass(frozen=True)
class BuildInfo:
    requires: tuple[Requirement, ...]
    backend: str | None  # None: pip uses setuptools' legacy backend
    backend_path: bool  # an in-tree backend
    build_script: bool  # [tool.poetry] build: a script poetry-core runs, which may compile
    has_pyproject: bool = True  # False when no usable [build-system] table was present
    no_compiled_files: bool | None = None  # True only after a clean sdist pass with no compiled files/scripts
    fortran: bool = False  # True when root meson.build or CMakeLists.txt proves Fortran is required


def parse(pyproject: dict | None) -> dict | None:
    """What wheelgap keeps (and caches) from a pyproject.toml, or None where pip wouldn't use it as it stands: no
    [build-system] table (pip then uses setuptools), or one pip rejects, such as a requirement that doesn't parse."""
    system = pyproject.get("build-system") if isinstance(pyproject, dict) else None
    if not isinstance(system, dict):
        return None
    requires, backend, path = system.get("requires"), system.get("build-backend"), system.get("backend-path", [])
    if not (isinstance(requires, list) and all(isinstance(r, str) for r in requires)):
        return None
    if backend is not None and not (isinstance(backend, str) and _BACKEND.fullmatch(backend)):
        return None
    if not (isinstance(path, list) and all(isinstance(p, str) for p in path)):
        return None
    try:
        for text in requires:
            Requirement(text)
    except InvalidRequirement:
        return None
    tool = pyproject.get("tool") if isinstance(pyproject, dict) else None
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    script = isinstance(poetry, dict) and "build" in poetry
    return {"requires": requires, "backend": backend, "backend_path": bool(path), "build_script": script}


def _info(answer: dict | None) -> BuildInfo | None:
    """A parse() answer, or a cached one, checked again: the cache file may have been edited."""
    if answer is None:
        return None
    backend = answer["backend"]
    if backend is not None and not _BACKEND.fullmatch(backend):
        return None
    try:
        requires = tuple(Requirement(text) for text in answer["requires"])
    except InvalidRequirement:
        return None
    return BuildInfo(
        requires,
        backend,
        answer["backend_path"],
        answer["build_script"],
        answer.get("has_pyproject", True),
        answer.get("no_compiled_files"),
        answer.get("fortran", False),
    )


SHOWN = 50  # requirements shown at most, then "and N more"
CLIP = 200  # characters of one requirement or backend name shown at most


def _clip(text: str) -> str:
    return text if len(text) <= CLIP else text[: CLIP - 1] + "…"


def shown(req: Requirement) -> str:
    """A requirement as wheelgap prints it: its normalized name, extras and specifiers (never the text as written),
    clipped to CLIP characters."""
    name: str = canonicalize_name(req.name)
    if req.extras:
        name += f"[{','.join(sorted(canonicalize_name(e) for e in req.extras))}]"
    if req.url:
        return _clip(f"{name} (direct URL)")
    spec = str(req.specifier)
    return _clip(name + spec if _SPECIFIER.fullmatch(spec) else name)


def requires_for(info: BuildInfo, targets: list[Target]) -> list[Requirement]:
    """The requirements whose marker holds (or may hold) on at least one of `targets`."""
    return [r for r in info.requires if r.marker is None or any(marker_holds(str(r.marker), t) for t in targets)]


def _pure(info: BuildInfo, requires: list[Requirement]) -> bool:
    """The backend can't run a compiler: a pure one, not in-tree, provided by a requirement from an index."""
    providers = PURE_BACKENDS.get(info.backend or "")
    if not providers or info.backend_path or (info.backend == POETRY and info.build_script):
        return False
    return any(canonicalize_name(r.name) in providers and not r.url for r in requires)


# Build backends, and build requirements, known not to compile anything themselves. Any other requirement (a build
# plugin such as hatch-mypyc, sip) or backend may, so the "no compiled-language files" note needs all of them here.
PLAIN_BACKENDS = {
    None,  # pip's legacy setuptools build
    "setuptools.build_meta",
    "setuptools.build_meta:__legacy__",
    "hatchling.build",
    "flit_core.buildapi",
    "flit.buildapi",
    POETRY,
    "pdm.backend",
}
PLAIN_BUILD_TOOLS = frozenset(
    {
        "setuptools",
        "wheel",
        "setuptools-scm",
        "hatchling",
        "hatch-vcs",
        "hatch-fancy-pypi-readme",
        "flit-core",
        "flit",
        "poetry-core",
        "pdm-backend",
    }
)


def no_compiled_files(info: BuildInfo, targets: list[Target]) -> bool:
    """Whether a clean sdist pass saw no compiled-language files, extension-building `setup.py` or build hooks, and
    its build table uses only a known plain backend and build tools for `targets`, with no in-tree backend or build
    script."""
    if info.no_compiled_files is not True or info.backend_path or info.build_script or info.fortran:
        return False
    if info.backend not in PLAIN_BACKENDS:
        return False
    return all(canonicalize_name(r.name) in PLAIN_BUILD_TOOLS and not r.url for r in requires_for(info, targets))


def no_compiled_files_answer(info: BuildInfo | None, targets: list[Target]) -> bool | None:
    """--json's `no_compiled_files` for a release that builds from source on `targets`: True when no_compiled_files
    holds, False when the sdist was read and it doesn't, and None when there's no answer: no source target, no
    BuildInfo (the sdist wasn't read: not looked up, a `.zip`, refused, over a limit, a failed download), or a pass
    that was unsure (or an answer cached before the pass looked)."""
    if not targets or info is None or info.no_compiled_files is None:
        return None
    return no_compiled_files(info, targets)


def _has_key(table: object, key: str) -> bool:
    """Whether `key` is a key anywhere in nested `table`."""
    if not isinstance(table, dict):
        return False
    return key in table or any(_has_key(value, key) for value in table.values())


def _pyproject_pure(pyproject: object, pure: bool | None) -> bool | None:
    """The sdist pass's answer, corrected for what pyproject.toml says: setuptools' `ext-modules` compiles, and a
    Hatch or PDM build hook may."""
    if pure is not True or not isinstance(pyproject, dict):
        return pure
    tool = pyproject.get("tool")
    if not isinstance(tool, dict):
        return pure
    setuptools = tool.get("setuptools")
    if isinstance(setuptools, dict) and "ext-modules" in setuptools:
        return False
    if isinstance(setuptools, dict) and "cmdclass" in setuptools:
        return None  # a command class may run anything
    pdm = tool.get("pdm")
    if _has_key(tool.get("hatch"), "hooks") or (isinstance(pdm, dict) and "build" in pdm):
        return None
    # A version read by running the sdist's own code.
    hatch = tool.get("hatch")
    hatch_version = hatch.get("version") if isinstance(hatch, dict) else None
    pdm_version = pdm.get("version") if isinstance(pdm, dict) else None
    if (isinstance(hatch_version, dict) and hatch_version.get("source") == "code") or (
        isinstance(pdm_version, dict) and pdm_version.get("source") == "call"
    ):
        return None
    return pure


def describe(info: BuildInfo, targets: list[Target]) -> str | None:
    """'at least a Rust toolchain (maturin>=1,<2), setuptools', 'no compiler (flit-core>=3.2)', or None."""
    requires = requires_for(info, targets)
    needs: dict[str, list[str]] = {}
    others: list[str] = []
    for req in requires[:SHOWN]:
        label = NEEDS.get(canonicalize_name(req.name))
        (needs.setdefault(label, []) if label else others).append(shown(req))
    items = [
        f"{label} ({', '.join(dict.fromkeys(names))})"
        for label in (RUST, CMAKE, COMPILER)
        if (names := needs.get(label))
    ]
    if info.fortran:
        items.append(FORTRAN)
    items += dict.fromkeys(others)
    if len(requires) > SHOWN:
        items.append(f"and {len(requires) - SHOWN} more")
    if info.backend_path and info.backend:
        items.append(f"in-tree backend {_clip(info.backend)}")
    if not info.fortran and not any(canonicalize_name(r.name) in NEEDS for r in requires) and _pure(info, requires):
        return f"no compiler ({', '.join(items)})"
    return f"at least {', '.join(items)}" if items else None


def needs_for(info: BuildInfo, targets: list[Target]) -> list[str]:
    """The needs describe names for `targets`, in its order (RUST, CMAKE, COMPILER, FORTRAN): only what's proven,
    so [] when the sdist proves none. Every requirement counts, not only the first SHOWN the text line has room
    for."""
    found = {NEEDS.get(canonicalize_name(r.name)) for r in requires_for(info, targets)}
    if info.fortran:
        found.add(FORTRAN)
    return [need for need in (RUST, CMAKE, COMPILER, FORTRAN) if need in found]


# Libraries a build links against, for the packages whose own build docs name them: no file in the sdist proves these,
# since scipy picks its BLAS and LAPACK from a Meson option when it configures (`dependency(blas_name)` in
# scipy/meson.build, `blas`/`lapack` default `openblas`), and a build that finds none stops there. scipy's docs list
# libopenblas-dev liblapack-dev pkg-config (Debian or Ubuntu) and openblas-devel lapack-devel pkgconfig (Fedora):
# https://github.com/scipy/scipy/blob/1ee04f3df45797f4dd61d74dd55e2807df1324d9/doc/source/dev/building/system_level.rst
# numpy isn't here: its `allow-noblas` option defaults to true (1.26 on), so it builds without one.
LINKS = {"scipy": BLAS}


@dataclass(frozen=True)
class SystemPackages:
    """--fix, for a gap with no fix on a Linux target: the distro packages that provide what the sdist's build
    requirements and root build files prove the build needs (describe's needs: RUST, CMAKE, COMPILER, FORTRAN), and
    BLAS for a package LINKS names. Only what's proven, so "at least": any other library the build links to (OpenSSL,
    libxml2) isn't named."""

    distro: str  # "Alpine" (musl), "RHEL or Amazon Linux" (their glibc floors) or "Debian or Ubuntu" (other glibc)
    command: str  # "apk add --no-cache build-base": it runs as it stands in a fresh image
    packages: tuple[str, ...]
    needs: tuple[str, ...]  # RUST, CMAKE, COMPILER, FORTRAN, BLAS, in that order
    # Also needed with the distro's own Python (not with the python:* images, which have the headers): Python.h
    distro_python: tuple[str, ...] = ()
    # A library LINKS names for the package that this distro has no fresh-image command for (BLAS on RHEL), so the
    # line can say it's needed but not named, rather than leave it out unsaid.
    unnamed: tuple[str, ...] = ()
    # The distro's own build of the package itself, as (distro package, version, the command that installs it), when
    # installing it is another way out of the source build: only on the release's own Python, and only when the
    # requirement accepts its version.
    prebuilt: tuple[str, str, str] | None = None
    # The release named by the caller that made `prebuilt` available ("debian-12"), for the text and JSON. None
    # when there is no prebuilt answer: a glibc floor alone doesn't name a release anyone asked for.
    prebuilt_release: str | None = None


# glibc floors read as RHEL 8 / RHEL 9 and their rebuilds (Rocky, Alma) or Amazon Linux 2023 (dnf), rather than Debian
# or Ubuntu (apt), with each one's own python3 (3.6, 3.9). A guess from the floor alone: Debian 10 is 2.28 too. Only on
# the arches those distros ship, so an armv7l or i686 target at 2.28 (Raspberry Pi OS buster) keeps apt.
DNF_GLIBC = {(2, 28): (3, 6), (2, 34): (3, 9)}
DNF_ARCHES = frozenset({"linux-x86_64", "linux-aarch64", "linux-ppc64le", "linux-s390x"})
PYTHON_HEADERS = ("python3-dev",)  # the same name on Alpine, Debian and Ubuntu

# By distro family: (distro, install command, the packages for each need, python headers package).
# build-base, build-essential, and gcc gcc-c++ make provide C/C++ compilers, make, and libc headers;
# the distros' cargo package depends on rustc. The commands work in a fresh image: python:3.X-slim has no
# apt lists (so update first), and apt-get / dnf ask before they install (so -y).
_SYSTEM: dict[str, tuple[str, str, dict[str, tuple[str, ...]], tuple[str, ...]]] = {
    "musl": (
        "Alpine",
        "apk add --no-cache",
        {
            COMPILER: ("build-base",),
            CMAKE: ("cmake", "build-base"),
            RUST: ("cargo",),
            FORTRAN: ("gfortran",),
            # OpenBLAS with its LAPACK (community/openblas, every arch), and pkgconf for Meson to find it
            BLAS: ("openblas-dev", "pkgconf"),
        },
        PYTHON_HEADERS,
    ),
    "dnf": (
        "RHEL or Amazon Linux",
        "dnf install -y",
        {
            COMPILER: ("gcc", "gcc-c++", "make"),
            CMAKE: ("cmake", "gcc", "gcc-c++", "make"),
            RUST: ("cargo",),
            FORTRAN: ("gcc-gfortran",),
            # No BLAS: openblas-devel and lapack-devel are in CodeReady Linux Builder (PowerTools on RHEL 8), which a
            # fresh image doesn't enable, so `dnf install -y` alone would fail.
        },
        ("python3-devel",),
    ),
    "glibc": (
        "Debian or Ubuntu",
        "apt-get update && apt-get install -y",
        {
            COMPILER: ("build-essential",),
            CMAKE: ("cmake", "build-essential"),
            RUST: ("cargo",),
            FORTRAN: ("gfortran",),
            BLAS: ("libopenblas-dev", "liblapack-dev", "pkg-config"),
        },
        PYTHON_HEADERS,
    ),
}


# The distro's own prebuilt release of a package (#1035), for the releases wheelgap can name from a target's glibc
# floor, with each release's own python3 and each package's version read from the distro's index (#1035): apt puts the
# package in that python3's site-packages, which is why it's offered only when the target's Python is the same one.
# Versions are the upstream ones, not the distro revision (`1:1.24.2-1+deb12u1` is 1.24.2).
#
# Alpine isn't here: DISTROS names it with musl 1.2, which is Alpine 3.13 and every release since, so its python3
# can't be told. RHEL and Amazon Linux aren't either: glibc 2.34 is both RHEL 9 and Amazon Linux 2023, which ship
# different versions, and the rest have no page per package to check a version against.
_APT_PREBUILT: dict[str, tuple[tuple[int, int], dict[str, tuple[str, str]]]] = {
    "debian-12": (
        (3, 11),
        {
            # https://packages.debian.org/bookworm/python3-lxml
            "lxml": ("python3-lxml", "4.9.2"),
            # https://packages.debian.org/bookworm/python3-numpy
            "numpy": ("python3-numpy", "1.24.2"),
            # https://packages.debian.org/bookworm/python3-scipy
            "scipy": ("python3-scipy", "1.10.1"),
        },
    ),
    "debian-13": (
        (3, 13),
        {
            # https://packages.debian.org/trixie/python3-lxml
            "lxml": ("python3-lxml", "5.4.0"),
            # https://packages.debian.org/trixie/python3-numpy
            "numpy": ("python3-numpy", "2.2.4"),
            # https://packages.debian.org/trixie/python3-scipy
            "scipy": ("python3-scipy", "1.15.3"),
        },
    ),
    "ubuntu-22.04": (
        (3, 10),
        {
            # https://packages.ubuntu.com/jammy/python3-lxml
            "lxml": ("python3-lxml", "4.8.0"),
            # https://packages.ubuntu.com/jammy/python3-numpy
            "numpy": ("python3-numpy", "1.21.5"),
            # https://packages.ubuntu.com/jammy/python3-scipy
            "scipy": ("python3-scipy", "1.8.0"),
        },
    ),
    "ubuntu-24.04": (
        (3, 12),
        {
            # https://packages.ubuntu.com/noble/python3-lxml
            "lxml": ("python3-lxml", "5.2.1"),
            # https://packages.ubuntu.com/noble/python3-numpy
            "numpy": ("python3-numpy", "1.26.4"),
            # https://packages.ubuntu.com/noble/python3-scipy
            "scipy": ("python3-scipy", "1.11.4"),
        },
    ),
}

PREBUILT_RELEASES = frozenset(_APT_PREBUILT)  # the releases a caller may name for --build-info's own-build line

# glibc floor -> the releases DISTROS names with it: 2.36 is Debian 12 alone, 2.31 is Debian 11 and Ubuntu 20.04.
_GLIBC_RELEASES: dict[tuple[int, int], list[str]] = {}
for _release, (_libc, _floor) in DISTROS.items():
    _major, _minor = (int(part) for part in _floor.split("."))
    _GLIBC_RELEASES.setdefault((_major, _minor), []).append(_release)


def _apt_release(target: Target) -> str | None:
    """The Debian or Ubuntu release a glibc target names, or None: another family, a glibc floor no release in DISTROS
    has, a release whose prebuilt packages aren't checked here, or a floor two releases share with different
    Pythons (2.31 is Debian 11 and Ubuntu 20.04), where the answer wouldn't be the same for both."""
    if not target.platform.startswith("linux-"):
        return None
    releases = _GLIBC_RELEASES.get(target.glibc, [])
    if not releases or not all(release in _APT_PREBUILT for release in releases):
        return None
    if len({_APT_PREBUILT[release][0] for release in releases}) != 1:
        return None
    return releases[0]


PREBUILT_PYTHON = "/usr/bin/python3"  # where the distro package lands, unlike a python:* image's /usr/local
PREBUILT_ARCHES = frozenset({"linux-x86_64", "linux-aarch64"})  # Debian 12 has no riscv64 port (#1053)


def named_release_for_glibc(version: str | None) -> str | None:
    """The one Debian/Ubuntu release an explicitly passed glibc version names, or None: no version, a version no
    release here has as its floor, or one two releases share. This is only for a value someone passed: the built-in
    DEFAULT_GLIBC is 2.36 too, but on its own it names nothing."""
    if not version:
        return None
    try:
        floor = parse_version_pair(version, "glibc")
    except TargetError:
        return None
    releases = _GLIBC_RELEASES.get(floor, [])
    return releases[0] if len(releases) == 1 and releases[0] in _APT_PREBUILT else None


def _prebuilt(package: Package, target: Target, install: str, named_release: str | None) -> tuple[str, str, str] | None:
    """The distro's own build of `package` on `target`, as (distro package, version, install command), or None: no
    release the caller named and the target confirms, an arch the release doesn't ship, a Python that isn't that
    release's own, a package not checked here, or a version the project's requirement wouldn't accept (Debian 12's
    numpy 1.24.2 can't stand in for a lock on numpy 2.3.4). Matching the glibc floor alone isn't enough: a plain
    check at the default glibc, or a `python:` image built on the same release, would offer a package the image's
    Python can't see."""
    if (
        named_release not in _APT_PREBUILT
        or target.platform not in PREBUILT_ARCHES
        or (release := _apt_release(target)) != named_release
    ):
        return None
    python, packages = _APT_PREBUILT[release]
    found = packages.get(package.key)
    if found is None or (target.major, target.minor, target.freethreaded) != (*python, False):
        return None
    try:
        version = Version(found[1])
    except InvalidVersion:  # never in the table above: a version nobody can compare is no version to offer
        return None
    if package.version is not None:
        try:
            if Version(package.version) == version:
                return *found, f"{install} {found[0]}"
        except InvalidVersion:
            pass
    if package.spec:
        try:
            if version in SpecifierSet(package.spec):
                return *found, f"{install} {found[0]}"
        except InvalidSpecifier:
            pass
    return None


def _dnf_python_headers(target: Target) -> str:
    """The Python headers for the target's Python on RHEL or Amazon Linux: python3-devel only for the distro's default
    python3; another Python it ships has its own (python3.12-devel, and RHEL 8's python38-devel and python39-devel)."""
    if (target.major, target.minor) == DNF_GLIBC[target.glibc]:
        return "python3-devel"
    if target.glibc == (2, 28) and (target.major, target.minor) in ((3, 8), (3, 9)):
        return f"python{target.major}{target.minor}-devel"
    return f"python{target.major}.{target.minor}-devel"


def system_packages(
    info: BuildInfo, target: Target, package: Package | None = None, named_release: str | None = None
) -> SystemPackages | None:
    """What to install on `target`'s distro to build the release of `package` from source, or None: not a Linux
    target, or no requirement (whose marker holds on the target) proves a need. A pure backend proves none. A library
    LINKS names for the package is added where the distro has a command for it that works in a fresh image. With the
    package and a release the caller explicitly named (--distro, the --glibc flag, or a debian:/ubuntu: base image),
    the distro's own build of it is named too where there is one (see _prebuilt). `named_release` stays outside
    Target: it says where the request came from, not what wheels the target accepts."""
    if target.platform.startswith("musl-"):
        family = "musl"
    elif target.platform.startswith("linux-"):
        family = "dnf" if target.glibc in DNF_GLIBC and target.platform in DNF_ARCHES else "glibc"
    else:
        return None
    distro, command, by_need, distro_python = _SYSTEM[family]
    found = {NEEDS.get(canonicalize_name(r.name)) for r in requires_for(info, [target])}
    if info.fortran:  # and a C compiler: f2py's wrappers are C, and Alpine's gfortran doesn't bring musl-dev
        found |= {FORTRAN} if CMAKE in found else {FORTRAN, COMPILER}
    unnamed: tuple[str, ...] = ()
    if (link := LINKS.get(package.key if package is not None else "")) in by_need:
        found.add(link)
    elif link is not None:
        unnamed = (link,)
    needs = tuple(need for need in (RUST, CMAKE, COMPILER, FORTRAN, BLAS) if need in found)
    if not needs:
        return None
    packages = tuple(dict.fromkeys(p for need in needs for p in by_need[need]))
    if family == "dnf":
        distro_python = (_dnf_python_headers(target),)
    # Always the headers: a Rust build can compile C through cffi as well (cryptography requires maturin and cffi,
    # and its install docs list python3-dev / python3-devel), and which ones don't isn't proven. Extra for PyO3 alone.
    prebuilt = None if package is None else _prebuilt(package, target, command, named_release)
    return SystemPackages(
        distro,
        f"{command} {' '.join(packages)}",
        packages,
        needs,
        distro_python,
        unnamed,
        prebuilt,
        prebuilt_release=named_release if prebuilt is not None else None,
    )


def _sdist(pkg: Package) -> str | None:
    """The release's one sdist, if it's a .tar.gz named for this release: with several, which one pip picks isn't
    certain."""
    sdists = [f for f in pkg.files or [] if not f.endswith(".whl")]
    if len(sdists) != 1 or not sdists[0].endswith(".tar.gz") or not pkg.version:
        return None
    try:
        name, version = parse_sdist_filename(sdists[0])
        if name != pkg.key or version != Version(pkg.version):
            return None
    except (InvalidSdistFilename, ValueError):  # InvalidVersion is a ValueError
        return None
    return sdists[0]


def _on_pypi_files(url: str) -> bool:
    """A lock's sdist URL is fetched only from PyPI's file host: a lockfile doesn't get to choose where wheelgap
    connects to. PyPI never reuses a filename, so there the filename is the file."""
    if not (url.isascii() and url.isprintable()) or " " in url:  # http.client would refuse it anyway
        return False
    try:
        parts = urlsplit(url)
        return parts.scheme == "https" and parts.hostname == PYPI_FILES and parts.port in (None, 443)
    except ValueError:  # a malformed port or host
        return False


def where(
    pkg: Package, source: Source, simple_index: str | None = None, private: Collection[str] = frozenset()
) -> tuple[Release, str | None] | None:
    """(release, sdist URL) for a release whose sdist wheelgap may read, or None.

    The package must be positively PyPI's (origin.known_pypi, the rule --conda-forge follows too): never a pdm.lock
    entry that records file names only, a poetry.lock or pixi.lock entry that records no index, a pylock.toml entry
    without an index, a private index or a direct URL, whose names may be private and whose PyPI namesakes are other
    packages; never a name another
    input of the run places elsewhere (`private`, from origin.private_names); and nothing in a run with --index-url or
    WHEELGAP_INDEX_URL. When the lock records an sdist URL (uv.lock, pylock.toml), that URL is used
    only if it's on PyPI's file host and names this release's sdist (otherwise None: no answer); when it records none
    (a poetry.lock or pixi.lock entry on pypi.org, say), the URL is None to ask PyPI's JSON API for it."""
    sdist = _sdist(pkg)
    if (
        sdist is None
        or not pkg.version
        or not origin.known_pypi(pkg, source, simple_index=simple_index, private=private)
    ):
        return None
    if pkg.sdist_url and isinstance(pkg.registry, str):  # known_pypi says that registry is PyPI's
        if unquote(posixpath.basename(urlsplit(pkg.sdist_url).path)) != sdist or not _on_pypi_files(pkg.sdist_url):
            return None
        return (pkg.registry.rstrip("/"), pkg.key, pkg.version, pkg.sdist_sha256 or ""), pkg.sdist_url
    return (pypi.index_url(), pkg.key, pkg.version, ""), None


class _Phase:
    """Shared by the lookups of one run: a deadline, and why the lookups stopped, if they did."""

    def __init__(self, deadline: float):
        self.deadline = deadline
        self.stopped: str | None = None  # "time" or "connection"
        self.not_read = 0

    def stop(self, why: str) -> None:
        self.stopped = self.stopped or why
        self.not_read += 1

    def timeout(self) -> float:
        return max(0.1, min(TIMEOUT, self.deadline - pypi._clock()))


def _locate(release: Release, sdist: str, phase: _Phase) -> tuple[str | None, str | None]:
    """The sdist's URL and sha256 from the JSON API (the cached file lists keep no URLs)."""
    index, name, version, _ = release
    url = f"{index}/{quote(name)}/{quote(version)}/json"
    data = pypi.fetch_json(url, timeout=phase.timeout(), attempts=1, deadline=phase.deadline)
    entry = next((u for u in data["urls"] if isinstance(u, dict) and u.get("filename") == sdist), None)
    if entry is None or not isinstance(entry.get("url"), str):
        return None, None
    digests = entry.get("digests")
    sha256 = digests.get("sha256") if isinstance(digests, dict) else None
    return entry["url"], sha256 if isinstance(sha256, str) else None


def lookup(
    pkg: Package,
    source: Source,
    phase: _Phase,
    read_cache: bool = False,
    write_cache: bool = False,
    simple_index: str | None = None,
    private: Collection[str] = frozenset(),
) -> BuildInfo | None:
    """A release's build info, or None. Only an answer from a download that matched its sha256 is cached (a lock's
    URL with no sha256 never is); a network failure stops the lookups still to come."""
    found, sdist = where(pkg, source, simple_index, private), _sdist(pkg)
    if found is None or sdist is None:
        return None
    release, url = found
    if read_cache and (hit := cache.load_build(*release)) is not None:
        return _info(hit["answer"])
    if phase.stopped:
        phase.not_read += 1
        return None
    if pypi._clock() >= phase.deadline:
        phase.stop("time")
        return None
    sha256 = release[3] or None
    try:
        if url is None:
            url, sha256 = _locate(release, sdist, phase)
            if url is None:
                return None
        pyproject, sdist_pure, sdist_fortran, verified = pypi.fetch_sdist_build(
            url, sha256, phase.deadline, phase.timeout()
        )
        sdist_pure = _pyproject_pure(pyproject, sdist_pure)
        answer = parse(pyproject)
        if answer is not None:
            if sdist_pure is not None:
                answer["no_compiled_files"] = sdist_pure
            if sdist_fortran:
                answer["fortran"] = True
        elif sdist_fortran and (not isinstance(pyproject, dict) or "build-system" not in pyproject):
            answer = {
                "requires": [],
                "backend": None,
                "backend_path": False,
                "build_script": False,
                "has_pyproject": False,
                "fortran": True,
            }
        elif sdist_pure is True and (not isinstance(pyproject, dict) or "build-system" not in pyproject):
            answer = {
                "requires": [],
                "backend": None,
                "backend_path": False,
                "build_script": False,
                "has_pyproject": False,
                "no_compiled_files": True,
            }
    except pypi.SdistRefused as e:
        answer, verified = None, e.verified
    except pypi.DeadlineExceeded:
        phase.stop("time")
        return None
    except urllib.error.HTTPError:  # the server answered: the others may still work
        return None
    except (http.client.InvalidURL, ValueError):  # this package's URL, not the network: the others may still work
        return None
    except (OSError, http.client.HTTPException):  # no connection, a timeout, a refused redirect: stop there
        phase.stop("connection")
        return None
    except Exception:  # a hash mismatch, a truncated download, an odd JSON answer: no answer, and not cached
        return None
    if write_cache and verified:  # a lock's URL without a sha256 never is
        cache.save_build(*release, answer)
    return _info(answer)


def lookup_all(
    packages: list[tuple[Package, Source]],
    read_cache: bool = False,
    write_cache: bool = False,
    simple_index: str | None = None,
    private: Collection[str] = frozenset(),
) -> tuple[dict[int, BuildInfo], str | None]:
    """Build info by id() of each (package, the source it was read from), one lookup per release (see where)
    however many targets or inputs list it, at most WORKERS at a time and DEADLINE seconds in all. Also returns a
    note when the lookups stopped early, else None."""
    todo: dict[Release, tuple[Package, Source]] = {}
    release_of: dict[int, Release] = {}
    for p, s in packages:
        if (found := where(p, s, simple_index, private)) is not None:
            release_of[id(p)] = found[0]
            todo.setdefault(found[0], (p, s))
    start = pypi._clock()
    phase = _Phase(start + DEADLINE)
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        infos = list(
            pool.map(
                lambda ps: lookup(ps[0], ps[1], phase, read_cache, write_cache, simple_index, private), todo.values()
            )
        )
    by_release = {release: info for release, info in zip(todo, infos, strict=True) if info is not None}
    found_infos = {key: by_release[r] for key, r in release_of.items() if r in by_release}
    if phase.stopped is None:
        return found_infos, None
    why = f"after {pypi._clock() - start:.0f} s" if phase.stopped == "time" else "after a connection failure"
    n = phase.not_read
    return found_infos, f"build info: stopped {why}; {n} package{'s' * (n != 1)} not read"
