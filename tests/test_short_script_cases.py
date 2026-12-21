"""Tests for docs/why-not-a-script.md (#1031): cases where a naive wheel-filename check disagrees with pip and uv.

Every case uses synthetic wheels and sdists served on a local loopback PEP 503/691 index (no external network),
runs isolated offline pip and/or uv probes as named in each case, verifies wheelgap, and checks the docs page against
drift.
"""

from __future__ import annotations

import hashlib
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import threading
import urllib.error
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import FAKE_INDEX

from wheelgap import cli, pypi

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "why-not-a-script.md"
PYPI_FILES = "https://files.pythonhosted.org/packages/ab/cd"
UV = shutil.which("uv")


@dataclass(frozen=True)
class CaseDoc:
    anchor: str
    expected_snippets: tuple[str, ...]


CASES: tuple[CaseDoc, ...] = (
    CaseDoc(
        "coupled-pins",
        (
            "uv lock --upgrade-package childpkg --upgrade-package parentpkg",
            "held_back",
            "not_looked_up",
            "parentpkg requires childpkg==1.0",
        ),
    ),
    CaseDoc(
        "requires-python-upper-bounds",
        (
            "requires Python >=3.10,<3.14",
            "pip_refuses",
        ),
    ),
    CaseDoc(
        "manylinux-glibc-floor",
        ("manylinux_2_39_x86_64 needs glibc 2.39, newer than 2.36 (--glibc)",),
    ),
    CaseDoc("abi3-newer-python", ("cp311-abi3", "2 <= X <= 13", "`wheel`")),
    CaseDoc(
        "abi3-free-threaded",
        ("abi3 wheels can't be used on free-threaded Python (only abi3t ones can)",),
    ),
    CaseDoc(
        "musllinux-vs-manylinux",
        ("manylinux_2_17_x86_64 is a glibc wheel; musl (Alpine) needs musllinux",),
    ),
    CaseDoc(
        "py3-none-musllinux",
        ("musllinux_1_2_x86_64 is a musl wheel; glibc Linux needs manylinux",),
    ),
    CaseDoc("dev-only-wheels", ("--no-dev", "the exit code is `0`")),
    CaseDoc(
        "pre-releases",
        (
            "`prepkg>=1.0`",
            "sdist_only",
            "--fix --json",
            "pytest tests/test_short_script_cases.py -k test_case_pre_releases",
        ),
    ),
    CaseDoc("yanked-releases", ("halfyanked==1.0", "yankednew>=1.0", "`yanked`")),
    CaseDoc(
        "environment-markers",
        (
            "sys_platform == 'win32'",
            "--python-version 3.13 --implementation cp --abi cp313 --platform win_amd64",
            "--python-version 3.13 --implementation cp --abi cp313 --platform manylinux_2_36_x86_64",
            "`n/a`",
            "exit code `0`",
        ),
    ),
)


def _make_wheel(
    name: str,
    version: str,
    py: str,
    abi: str,
    plat: str,
    *,
    requires_python: str | None = None,
    requires_dist: tuple[str, ...] = (),
) -> tuple[str, bytes]:
    dist = name.replace("-", "_")
    filename = f"{dist}-{version}-{py}-{abi}-{plat}.whl"
    meta = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    if requires_python:
        meta.append(f"Requires-Python: {requires_python}")
    for req in requires_dist:
        meta.append(f"Requires-Dist: {req}")
    wheel = ["Wheel-Version: 1.0", "Generator: wheelgap-test", "Root-Is-Purelib: true", f"Tag: {py}-{abi}-{plat}"]
    dist_info = f"{dist}-{version}.dist-info"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{dist_info}/METADATA", "\n".join(meta) + "\n")
        zf.writestr(f"{dist_info}/WHEEL", "\n".join(wheel) + "\n")
        zf.writestr(f"{dist_info}/RECORD", "")
    return filename, buf.getvalue()


def _make_sdist(name: str, version: str, *, requires_python: str | None = None) -> tuple[str, bytes]:
    dist = name.replace("-", "_")
    filename = f"{dist}-{version}.tar.gz"
    meta = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    if requires_python:
        meta.append(f"Requires-Python: {requires_python}")
    meta_text = "\n".join(meta) + "\n"
    # Minimal stdlib PEP 517 metadata hook so `pip install --dry-run --no-build-isolation --report` succeeds without
    # setuptools or network access, proving pip selects the sdist rather than a skipped pre-release or yanked wheel.
    backend = (
        "from pathlib import Path\n"
        "def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):\n"
        f'    dist = Path(metadata_directory) / "{dist}-{version}.dist-info"\n'
        "    dist.mkdir()\n"
        f"    (dist / 'METADATA').write_text({meta_text!r}, encoding='utf-8')\n"
        "    (dist / 'WHEEL').write_text(\n"
        "        'Wheel-Version: 1.0\\nGenerator: wheelgap-test\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n',\n"
        "        encoding='utf-8',\n"
        "    )\n"
        "    return dist.name\n"
    )
    pyproject = '[build-system]\nrequires = []\nbuild-backend = "_backend"\nbackend-path = ["."]\n'
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, data in (
            (f"{dist}-{version}/PKG-INFO", meta_text.encode("utf-8")),
            (f"{dist}-{version}/pyproject.toml", pyproject.encode("utf-8")),
            (f"{dist}-{version}/_backend.py", backend.encode("utf-8")),
        ):
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return filename, buf.getvalue()


def _isolated_env(home: Path) -> dict[str, str]:
    """Strip host PIP_*/UV_*/proxy/venv overrides and redirect config/home dirs so probes stay strictly offline."""
    blocked = ("PIP_", "UV_", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(blocked) and k.upper() != "VIRTUAL_ENV"}
    home_str = str(home)
    env.update(
        {
            "HOME": home_str,
            "USERPROFILE": home_str,
            "XDG_CONFIG_HOME": home_str,
            "APPDATA": home_str,
            "LOCALAPPDATA": home_str,
            "PIP_CONFIG_FILE": os.devnull,
            "NO_PROXY": "127.0.0.1,localhost",
        }
    )
    return env


def _is_default_gil_cpython_process() -> bool:
    return sys.implementation.name == "cpython" and not sysconfig.get_config_var("Py_GIL_DISABLED")


def _is_gil_cpython(executable: str) -> bool:
    """Return True if `executable` is a standard (GIL-enabled) CPython interpreter."""
    try:
        proc = subprocess.run(
            [
                executable,
                "-c",
                "import sys, sysconfig; "
                "print(sys.implementation.name, int(bool(sysconfig.get_config_var('Py_GIL_DISABLED'))))",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except OSError:
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "cpython 0"


def _host_discovery_env() -> dict[str, str]:
    """Host environment with active virtualenv and UV_* overrides removed, for offline interpreter discovery."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("UV_") and k.upper() != "VIRTUAL_ENV"}
    venv = os.environ.get("VIRTUAL_ENV")
    if venv and "PATH" in env:
        venv_resolved = Path(venv).resolve()
        parts = []
        for entry in env["PATH"].split(os.pathsep):
            if not entry:
                continue
            try:
                resolved = Path(entry).resolve()
            except OSError:
                parts.append(entry)
                continue
            if resolved != venv_resolved and venv_resolved not in resolved.parents:
                parts.append(entry)
        env["PATH"] = os.pathsep.join(parts)
    return env


def _discover_installed_gil_cpython() -> str:
    """Find an already-installed GIL CPython on the host without any network downloads.

    `uv pip compile` takes its implementation and free-threaded ABI from the interpreter passed to `--python` (not from
    `--python-version`), so running under a free-threaded `3.14t` test runner requires pinning an installed GIL CPython.
    """
    if _is_default_gil_cpython_process():
        return sys.executable

    candidates: list[str] = []
    discovery_env = _host_discovery_env()
    if UV is not None:
        listed = subprocess.run(
            [
                UV,
                "--no-config",
                "--no-cache",
                "--no-python-downloads",
                "--offline",
                "python",
                "list",
                "--only-installed",
                "--output-format",
                "json",
            ],
            capture_output=True,
            text=True,
            env=discovery_env,
            timeout=30,
        )
        if listed.returncode == 0:
            try:
                entries = json.loads(listed.stdout)
            except json.JSONDecodeError:
                entries = []
            default_cp = [
                e
                for e in entries
                if isinstance(e, dict)
                and e.get("implementation") == "cpython"
                and e.get("variant") in (None, "default")
                and isinstance(e.get("path"), str)
            ]

            def sort_key(entry: dict) -> tuple[int, int, int]:
                parts = entry.get("version_parts") or {}
                major = int(parts.get("major") or 0)
                minor = int(parts.get("minor") or 0)
                return (0 if (major, minor) == (3, 13) else 1 if major == 3 and minor >= 11 else 2, -major, -minor)

            candidates.extend(e["path"] for e in sorted(default_cp, key=sort_key))

        found = subprocess.run(
            [
                UV,
                "--no-config",
                "--no-cache",
                "--no-python-downloads",
                "--offline",
                "python",
                "find",
                "--system",
                "3+gil",
            ],
            capture_output=True,
            text=True,
            env=discovery_env,
            timeout=30,
        )
        if found.returncode == 0 and found.stdout.strip():
            candidates.append(found.stdout.strip().splitlines()[0])

    non_venv_path = discovery_env.get("PATH")
    for name in ("python3", "python"):
        if hit := shutil.which(name, path=non_venv_path):
            candidates.append(hit)
    for fallback in ("/usr/bin/python3", "/usr/local/bin/python3"):
        candidates.append(fallback)

    current_resolved = Path(sys.executable).resolve()
    seen: set[Path] = {current_resolved}
    for candidate in candidates:
        path = Path(candidate)
        if not path.is_file():
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if _is_gil_cpython(str(path)):
            return str(path)

    raise RuntimeError("no installed GIL CPython interpreter found for offline uv pip compile probes")


@lru_cache(maxsize=1)
def _find_gil_cpython() -> str:
    return _discover_installed_gil_cpython()


@pytest.fixture(scope="module")
def isolated_home(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("isolated-home")


@pytest.fixture(scope="module")
def local_index() -> str:
    """A local PEP 503 + PEP 691 HTTP index on 127.0.0.1 serving all synthetic case fixtures."""
    packages: dict[str, list[dict[str, object]]] = {}
    files: dict[str, bytes] = {}

    def add(name: str, entries: list[tuple[str, bytes, dict[str, object]]]) -> None:
        items: list[dict[str, object]] = []
        for fn, data, extra in entries:
            files[fn] = data
            items.append(
                {
                    "filename": fn,
                    "url": f"/files/{fn}",
                    "hashes": {"sha256": hashlib.sha256(data).hexdigest()},
                    **extra,
                }
            )
        packages[name] = items

    add(
        "parentpkg",
        [
            (*_make_wheel("parentpkg", "1.0", "py3", "none", "any", requires_dist=("childpkg==1.0",)), {}),
            (*_make_wheel("parentpkg", "2.0", "py3", "none", "any", requires_dist=("childpkg==2.0",)), {}),
        ],
    )
    add(
        "childpkg",
        [
            (*_make_wheel("childpkg", "1.0", "cp313", "cp313", "manylinux_2_17_x86_64"), {}),
            (*_make_sdist("childpkg", "1.0"), {}),
            (*_make_wheel("childpkg", "2.0", "cp313", "cp313", "manylinux_2_17_x86_64"), {}),
            (*_make_wheel("childpkg", "2.0", "cp313", "cp313", "win_arm64"), {}),
            (*_make_sdist("childpkg", "2.0"), {}),
        ],
    )
    add(
        "uppercap",
        [
            (
                *_make_wheel("uppercap", "1.0", "py3", "none", "any", requires_python=">=3.10,<3.14"),
                {"requires-python": ">=3.10,<3.14"},
            ),
            (
                *_make_sdist("uppercap", "1.0", requires_python=">=3.10,<3.14"),
                {"requires-python": ">=3.10,<3.14"},
            ),
        ],
    )
    add(
        "newglibc",
        [
            (*_make_wheel("newglibc", "1.0", "cp313", "cp313", "manylinux_2_39_x86_64"), {}),
            (*_make_sdist("newglibc", "1.0"), {}),
        ],
    )
    add(
        "stableext",
        [
            (*_make_wheel("stableext", "1.0", "cp311", "abi3", "manylinux_2_17_x86_64"), {}),
            (*_make_sdist("stableext", "1.0"), {}),
        ],
    )
    add(
        "glibconly",
        [
            (*_make_wheel("glibconly", "1.0", "cp313", "cp313", "manylinux_2_17_x86_64"), {}),
            (*_make_sdist("glibconly", "1.0"), {}),
        ],
    )
    add(
        "musltool",
        [
            (*_make_wheel("musltool", "1.0", "py3", "none", "musllinux_1_2_x86_64"), {}),
            (*_make_sdist("musltool", "1.0"), {}),
        ],
    )
    add("appdep", [(*_make_wheel("appdep", "1.0", "py3", "none", "any"), {})])
    add(
        "prepkg",
        [
            (*_make_wheel("prepkg", "2.0rc1", "py3", "none", "any"), {}),
            (*_make_sdist("prepkg", "2.0rc1"), {}),
            (*_make_sdist("prepkg", "1.0"), {}),
        ],
    )
    add(
        "halfyanked",
        [
            (*_make_wheel("halfyanked", "1.0", "py3", "none", "any"), {"yanked": "broken ABI"}),
            (*_make_sdist("halfyanked", "1.0"), {}),
        ],
    )
    add(
        "yankednew",
        [
            (*_make_wheel("yankednew", "2.0", "py3", "none", "any"), {"yanked": "broken build"}),
            (*_make_sdist("yankednew", "1.0"), {}),
        ],
    )
    add("winonly", [(*_make_wheel("winonly", "1.0", "cp313", "cp313", "win_amd64"), {})])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def _serve(self, head_only: bool) -> None:
            if self.path.startswith("/files/"):
                fn = self.path[len("/files/") :]
                if fn in files:
                    data = files[fn]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if not head_only:
                        self.wfile.write(data)
                    return
            if self.path.startswith("/simple/"):
                name = self.path[len("/simple/") :].strip("/")
                if name in packages:
                    accept = self.headers.get("Accept", "")
                    if "application/vnd.pypi.simple.v1+json" in accept:
                        payload = {"meta": {"api-version": "1.0"}, "name": name, "files": packages[name]}
                        body = json.dumps(payload).encode("utf-8")
                        ctype = "application/vnd.pypi.simple.v1+json"
                    else:
                        links = []
                        for item in packages[name]:
                            attrs = ""
                            if "requires-python" in item:
                                attrs += f' data-requires-python="{html.escape(str(item["requires-python"]))}"'
                            if item.get("yanked"):
                                attrs += f' data-yanked="{html.escape(str(item["yanked"]))}"'
                            links.append(f'<a href="{item["url"]}"{attrs}>{html.escape(str(item["filename"]))}</a>')
                        body = ("<!doctype html><html><body>" + "\n".join(links) + "</body></html>").encode("utf-8")
                        ctype = "text/html"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if not head_only:
                        self.wfile.write(body)
                    return
            self.send_response(404)
            self.end_headers()

        def do_GET(self) -> None:
            self._serve(False)

        def do_HEAD(self) -> None:
            self._serve(True)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/simple"
    finally:
        server.shutdown()
        server.server_close()


def _run_pip(index_url: str, home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "--isolated",
        "--no-cache-dir",
        "--disable-pip-version-check",
        "install",
        "--dry-run",
        "--ignore-installed",
        "--index-url",
        index_url,
        *args,
    ]
    return subprocess.run(cmd, cwd=home, capture_output=True, text=True, env=_isolated_env(home), timeout=60)


@pytest.fixture(scope="module")
def pip_probes(
    local_index: str, isolated_home: Path, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, tuple[subprocess.CompletedProcess[str], list[str]]]:
    """Run all offline pip probes concurrently against local_index so the module stays fast on Windows."""
    reports_dir = tmp_path_factory.mktemp("pip-reports")
    marker_platform = "win_amd64" if sys.platform == "win32" else "manylinux_2_36_x86_64"
    specs: dict[str, tuple[tuple[str, ...], Path | None]] = {
        "coupled_conflict": (
            (
                "--only-binary=:all:",
                "--python-version",
                "3.13",
                "--implementation",
                "cp",
                "--abi",
                "cp313",
                "--platform",
                "win_arm64",
                "parentpkg==1.0",
                "childpkg==2.0",
            ),
            None,
        ),
        "uppercap_314": (
            (
                "--no-deps",
                "--only-binary=:all:",
                "--python-version",
                "3.14",
                "--implementation",
                "cp",
                "--abi",
                "cp314",
                "--platform",
                "manylinux_2_36_x86_64",
                "uppercap==1.0",
            ),
            None,
        ),
        "newglibc_236": (
            (
                "--no-deps",
                "--only-binary=:all:",
                "--python-version",
                "3.13",
                "--implementation",
                "cp",
                "--abi",
                "cp313",
                "--platform",
                "manylinux_2_36_x86_64",
                "--platform",
                "manylinux_2_17_x86_64",
                "newglibc==1.0",
            ),
            None,
        ),
        "stableext_313": (
            (
                "--no-deps",
                "--only-binary=:all:",
                "--python-version",
                "3.13",
                "--implementation",
                "cp",
                "--abi",
                "cp313",
                "--platform",
                "manylinux_2_17_x86_64",
                "stableext==1.0",
            ),
            None,
        ),
        "stableext_314t": (
            (
                "--no-deps",
                "--only-binary=:all:",
                "--python-version",
                "3.14",
                "--implementation",
                "cp",
                "--abi",
                "cp314t",
                "--platform",
                "manylinux_2_17_x86_64",
                "stableext==1.0",
            ),
            None,
        ),
        "glibconly_musl": (
            (
                "--no-deps",
                "--only-binary=:all:",
                "--python-version",
                "3.13",
                "--implementation",
                "cp",
                "--abi",
                "cp313",
                "--platform",
                "musllinux_1_2_x86_64",
                "glibconly==1.0",
            ),
            None,
        ),
        "musltool_musl": (
            (
                "--no-deps",
                "--only-binary=:all:",
                "--python-version",
                "3.13",
                "--implementation",
                "cp",
                "--abi",
                "cp313",
                "--platform",
                "musllinux_1_2_x86_64",
                "musltool==1.0",
            ),
            None,
        ),
        "musltool_glibc": (
            (
                "--no-deps",
                "--only-binary=:all:",
                "--python-version",
                "3.13",
                "--implementation",
                "cp",
                "--abi",
                "cp313",
                "--platform",
                "manylinux_2_36_x86_64",
                "musltool==1.0",
            ),
            None,
        ),
        "prepkg_range": (
            ("--no-deps", "--no-build-isolation", "prepkg>=1.0"),
            reports_dir / "prepkg.json",
        ),
        "halfyanked_pin": (
            ("--no-deps", "--no-build-isolation", "halfyanked==1.0"),
            reports_dir / "halfyanked.json",
        ),
        "yankednew_range": (
            ("--no-deps", "--no-build-isolation", "yankednew>=1.0"),
            reports_dir / "yankednew.json",
        ),
        "marker_host": (
            (
                "--no-deps",
                "--only-binary=:all:",
                "--python-version",
                "3.13",
                "--implementation",
                "cp",
                "--abi",
                "cp313",
                "--platform",
                marker_platform,
                "winonly==1.0 ; sys_platform == 'win32'",
            ),
            reports_dir / "marker.json",
        ),
    }

    def run_one(
        item: tuple[str, tuple[tuple[str, ...], Path | None]],
    ) -> tuple[str, tuple[subprocess.CompletedProcess[str], list[str]]]:
        key, (args, report_path) = item
        full_args = (*args[:-1], "--report", str(report_path), args[-1]) if report_path else args
        proc = _run_pip(local_index, isolated_home, *full_args)
        urls: list[str] = []
        if report_path is not None and report_path.exists():
            urls = [e["download_info"]["url"] for e in json.loads(report_path.read_text(encoding="utf-8"))["install"]]
        return key, (proc, urls)

    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(pool.map(run_one, specs.items()))


def _run_uv(
    args: list[str], home: Path, *, stdin: str | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    if UV is None:
        pytest.skip("uv not on PATH")
    # Global isolation flags: never read user/system/project uv.toml, never reuse cache, never download Pythons.
    cmd = [UV, "--no-config", "--no-cache", "--no-python-downloads", *args]
    return subprocess.run(
        cmd, input=stdin, cwd=cwd or home, capture_output=True, text=True, env=_isolated_env(home), timeout=60
    )


def _uv_compile(
    index_url: str,
    home: Path,
    req_line: str,
    *,
    python: str = "3.13",
    platform: str = "x86_64-manylinux_2_36",
    only_binary: bool = False,
    python_exe: str | None = None,
) -> subprocess.CompletedProcess[str]:
    # Pin a GIL CPython interpreter explicitly: `uv pip compile` takes its GIL vs free-threaded ABI from the
    # interpreter rather than `--python-version`, so a free-threaded `3.14t` runner would otherwise emit `cp313t` tags.
    args = [
        "pip",
        "compile",
        "--python",
        python_exe or _find_gil_cpython(),
        "--index-url",
        index_url,
        "--python-version",
        python,
        "--python-platform",
        platform,
    ]
    if only_binary:
        args.extend(["--only-binary", ":all:"])
    args.append("-")
    return _run_uv(args, home, stdin=req_line + "\n")


def _wg_json(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict]:
    code = cli.main([*args, "--no-cache", "--json"])
    return code, json.loads(capsys.readouterr().out)


def _metadata_text(name: str, version: str, *requires_dist: str) -> str:
    lines = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    lines.extend(f"Requires-Dist: {r}" for r in requires_dist)
    return "\n".join(lines) + "\n"


# --- Case 1: coupled pins (parentpkg -> childpkg==1.0) ---


def _coupled_uv_lock(parent_spec: str, registry: str = "https://pypi.org/simple", files_base: str = PYPI_FILES) -> str:
    return f'''version = 1
requires-python = ">=3.11"

[[package]]
name = "demo"
version = "0.1.0"
source = {{ editable = "." }}
dependencies = [
    {{ name = "parentpkg" }},
]

[package.metadata]
requires-dist = [
    {{ name = "parentpkg", specifier = "{parent_spec}" }},
]

[[package]]
name = "parentpkg"
version = "1.0"
source = {{ registry = "{registry}" }}
dependencies = [
    {{ name = "childpkg" }},
]
wheels = [
    {{ url = "{files_base}/parentpkg-1.0-py3-none-any.whl" }},
]

[[package]]
name = "childpkg"
version = "1.0"
source = {{ registry = "{registry}" }}
sdist = {{ url = "{files_base}/childpkg-1.0.tar.gz" }}
wheels = [
    {{ url = "{files_base}/childpkg-1.0-cp313-cp313-manylinux_2_17_x86_64.whl" }},
]
'''


def test_case_coupled_pins_wheelgap(capsys, fake_pypi, local_index, tmp_path, monkeypatch):
    def on_pypi(filename: str) -> dict[str, str]:
        return {"filename": filename, "url": f"{PYPI_FILES}/{filename}"}

    monkeypatch.setitem(
        FAKE_INDEX,
        "parentpkg",
        {
            "1.0": [on_pypi("parentpkg-1.0-py3-none-any.whl")],
            "2.0": [on_pypi("parentpkg-2.0-py3-none-any.whl")],
        },
    )
    monkeypatch.setitem(
        FAKE_INDEX,
        "childpkg",
        {
            "1.0": [
                on_pypi("childpkg-1.0-cp313-cp313-manylinux_2_17_x86_64.whl"),
                on_pypi("childpkg-1.0.tar.gz"),
            ],
            "2.0": [
                on_pypi("childpkg-2.0-cp313-cp313-manylinux_2_17_x86_64.whl"),
                on_pypi("childpkg-2.0-cp313-cp313-win_arm64.whl"),
                on_pypi("childpkg-2.0.tar.gz"),
            ],
        },
    )
    meta_files = {
        "parentpkg-1.0-py3-none-any.whl.metadata": _metadata_text("parentpkg", "1.0", "childpkg==1.0"),
        "parentpkg-2.0-py3-none-any.whl.metadata": _metadata_text("parentpkg", "2.0", "childpkg==2.0"),
        "childpkg-2.0-cp313-cp313-manylinux_2_17_x86_64.whl.metadata": _metadata_text("childpkg", "2.0"),
        "childpkg-2.0-cp313-cp313-win_arm64.whl.metadata": _metadata_text("childpkg", "2.0"),
    }

    def fake_fetch_text(url, max_bytes, timeout=20.0, attempts=4, deadline=None):
        host, _, path = url.removeprefix("https://").partition("/")
        body = meta_files.get(path.rpartition("/")[2]) if host == "files.pythonhosted.org" else None
        if body is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
        return body

    monkeypatch.setattr(pypi, "fetch_text", fake_fetch_text)

    # (a) PyPI-origin lock with movable parent (parentpkg>=1.0): wheelgap names both in uv lock --upgrade-package.
    movable = tmp_path / "movable"
    movable.mkdir()
    (movable / "uv.lock").write_text(_coupled_uv_lock(">=1.0"), encoding="utf-8")
    assert cli.main([str(movable / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix"]) == 1
    out = capsys.readouterr().out
    assert "uv lock --upgrade-package childpkg --upgrade-package parentpkg" in out

    # (b) PyPI-origin lock with pinned parent (parentpkg==1.0): wheelgap refuses child-only upgrade (held_back).
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    (pinned / "uv.lock").write_text(_coupled_uv_lock("==1.0"), encoding="utf-8")
    assert cli.main([str(pinned / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix"]) == 1
    out = capsys.readouterr().out
    assert "uv lock --upgrade-package childpkg" not in out
    assert "parentpkg requires childpkg==1.0" in out
    code, data = _wg_json(capsys, str(pinned / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert code == 1
    child = next(p for p in data["packages"] if p["name"] == "childpkg")
    assert child["fix"]["win-arm64"]["kind"] == "none"
    assert child["fix"]["win-arm64"]["reason"] == "held_back"
    assert child["fix"]["win-arm64"]["held_by"] == [{"package": "parentpkg", "requires": "childpkg==1.0"}]

    # (c) Local-index lock stays private: --fix intentionally does not query PyPI and reports not_looked_up.
    private = tmp_path / "private"
    private.mkdir()
    files_base = f"{local_index.removesuffix('/simple')}/files"
    (private / "uv.lock").write_text(_coupled_uv_lock(">=1.0", local_index, files_base), encoding="utf-8")
    calls_before = len(fake_pypi)
    code_priv, data_priv = _wg_json(capsys, str(private / "uv.lock"), "-p", "3.13", "-t", "win-arm64", "--fix")
    assert code_priv == 1
    assert len(fake_pypi) == calls_before
    child_priv = next(p for p in data_priv["packages"] if p["name"] == "childpkg")
    assert child_priv["fix"]["win-arm64"]["kind"] == "none"
    assert child_priv["fix"]["win-arm64"]["reason"] == "not_looked_up"


def test_case_coupled_pins_installers(local_index, isolated_home, pip_probes, tmp_path):
    r_pip, _ = pip_probes["coupled_conflict"]
    assert r_pip.returncode == 1
    assert "ResolutionImpossible" in r_pip.stderr or "conflicting dependencies" in r_pip.stderr

    proj = tmp_path / "proj"
    proj.mkdir()
    base = '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.11"\ndependencies = ["{dep}"]\n'
    (proj / "pyproject.toml").write_text(base.format(dep="parentpkg==1.0"), encoding="utf-8")
    uv_common = ["lock", "--python", sys.executable, "--default-index", local_index]
    assert _run_uv(uv_common, isolated_home, cwd=proj).returncode == 0
    (proj / "pyproject.toml").write_text(base.format(dep="parentpkg>=1.0"), encoding="utf-8")
    assert _run_uv([*uv_common, "--upgrade-package", "childpkg"], isolated_home, cwd=proj).returncode == 0
    lock_after_child = (proj / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "childpkg"\nversion = "1.0"' in lock_after_child
    assert (
        _run_uv(
            [*uv_common, "--upgrade-package", "childpkg", "--upgrade-package", "parentpkg"],
            isolated_home,
            cwd=proj,
        ).returncode
        == 0
    )
    lock_after_both = (proj / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "childpkg"\nversion = "2.0"' in lock_after_both
    assert 'name = "parentpkg"\nversion = "2.0"' in lock_after_both


# --- Case 2: Requires-Python upper bounds (pip enforces, uv ignores) ---


def test_case_requires_python_upper_bounds(
    capsys, local_index, isolated_home, pip_probes, fake_pypi, tmp_path, monkeypatch
):
    r_pip, _ = pip_probes["uppercap_314"]
    assert r_pip.returncode == 1
    assert "Requires-Python >=3.10,<3.14" in r_pip.stderr

    r_uv = _uv_compile(local_index, isolated_home, "uppercap==1.0", python="3.14", only_binary=True)
    assert r_uv.returncode == 0
    assert "uppercap==1.0" in r_uv.stdout

    # wheelgap matches pip for a requirement pin...
    code, data = _wg_json(
        capsys, "uppercap==1.0", "-p", "3.14", "-t", "linux-x86_64", "--index-url", local_index, "--explain"
    )
    assert code == 1
    pkg = data["packages"][0]
    assert pkg["results"] == {"linux-x86_64": "missing"}
    assert pkg["rejected"]["linux-x86_64"] == [
        {"file": "uppercap-1.0-py3-none-any.whl", "reason": "requires Python >=3.10,<3.14"}
    ]

    # ...and matches uv (with pip_refuses) for a PyPI-origin uv.lock checked with --online.
    monkeypatch.setitem(
        FAKE_INDEX,
        "uppercap",
        {
            "1.0": [
                {"filename": "uppercap-1.0-py3-none-any.whl", "requires_python": ">=3.10,<3.14"},
                {"filename": "uppercap-1.0.tar.gz", "requires_python": ">=3.10,<3.14"},
            ]
        },
    )
    lock = tmp_path / "uv.lock"
    lock.write_text(
        'version = 1\nrequires-python = ">=3.10"\n'
        '[[package]]\nname = "uppercap"\nversion = "1.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        f'wheels = [{{ url = "{PYPI_FILES}/uppercap-1.0-py3-none-any.whl" }}]\n',
        encoding="utf-8",
    )
    code, data = _wg_json(capsys, str(lock), "-p", "3.14", "-t", "linux-x86_64", "--online", "--explain")
    assert code == 0
    pkg = data["packages"][0]
    assert pkg["results"] == {"linux-x86_64": "wheel"}
    assert pkg["pip_refuses"] == {
        "uppercap-1.0-py3-none-any.whl": "requires Python >=3.10,<3.14",
        "uppercap-1.0.tar.gz": "requires Python >=3.10,<3.14",
    }

    # A lockfile pointing at a local/private index is not sent to PyPI under --online, so pip_refuses is omitted.
    priv_lock = tmp_path / "private-uv.lock"
    files_base = f"{local_index.removesuffix('/simple')}/files"
    priv_lock.write_text(
        'version = 1\nrequires-python = ">=3.10"\n'
        '[[package]]\nname = "uppercap"\nversion = "1.0"\n'
        f'source = {{ registry = "{local_index}" }}\n'
        f'wheels = [{{ url = "{files_base}/uppercap-1.0-py3-none-any.whl" }}]\n',
        encoding="utf-8",
    )
    calls_before = len(fake_pypi)
    code_priv, data_priv = _wg_json(capsys, str(priv_lock), "-p", "3.14", "-t", "linux-x86_64", "--online", "--explain")
    assert code_priv == 0
    assert len(fake_pypi) == calls_before
    assert "pip_refuses" not in data_priv["packages"][0]


# --- Case 3: manylinux wheel needing a newer glibc (manylinux_2_39 on Debian 12) ---


def test_case_manylinux_glibc_floor(capsys, local_index, isolated_home, pip_probes, tmp_path):
    r_pip_236, _ = pip_probes["newglibc_236"]
    assert r_pip_236.returncode == 1

    r_uv_236 = _uv_compile(
        local_index, isolated_home, "newglibc==1.0", platform="x86_64-manylinux_2_36", only_binary=True
    )
    assert r_uv_236.returncode == 1

    r_uv_239 = _uv_compile(
        local_index, isolated_home, "newglibc==1.0", platform="x86_64-manylinux_2_39", only_binary=True
    )
    assert r_uv_239.returncode == 0
    assert "newglibc==1.0" in r_uv_239.stdout

    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.13-slim-bookworm\n", encoding="utf-8")
    code, data = _wg_json(
        capsys, "newglibc==1.0", "--dockerfile", str(dockerfile), "--index-url", local_index, "--explain"
    )
    assert code == 1
    pkg = data["packages"][0]
    assert pkg["results"] == {"linux-x86_64": "source"}
    assert pkg["rejected"]["linux-x86_64"] == [
        {
            "file": "newglibc-1.0-cp313-cp313-manylinux_2_39_x86_64.whl",
            "reason": "manylinux_2_39_x86_64 needs glibc 2.39, newer than 2.36 (--glibc)",
        }
    ]
    code_239, data_239 = _wg_json(
        capsys, "newglibc==1.0", "-p", "3.13", "-t", "linux-x86_64", "--glibc", "2.39", "--index-url", local_index
    )
    assert code_239 == 0
    assert data_239["packages"][0]["results"] == {"linux-x86_64": "wheel"}


# --- Cases 4 & 5: abi3 on newer GIL Python vs free-threaded 3.14t ---


def test_case_abi3_newer_python(capsys, local_index, isolated_home, pip_probes):
    r_pip, _ = pip_probes["stableext_313"]
    assert r_pip.returncode == 0
    assert "stableext-1.0-cp311-abi3-manylinux_2_17_x86_64.whl" in r_pip.stdout

    r_uv = _uv_compile(local_index, isolated_home, "stableext==1.0", platform="x86_64-manylinux_2_36", only_binary=True)
    assert r_uv.returncode == 0
    assert "stableext==1.0" in r_uv.stdout

    code, data = _wg_json(capsys, "stableext==1.0", "-p", "3.13", "-t", "linux-x86_64", "--index-url", local_index)
    assert code == 0
    assert data["packages"][0]["results"] == {"linux-x86_64": "wheel"}


def test_case_abi3_free_threaded(capsys, local_index, pip_probes):
    r_pip, _ = pip_probes["stableext_314t"]
    assert r_pip.returncode == 1

    code, data = _wg_json(
        capsys, "stableext==1.0", "-p", "3.14t", "-t", "linux-x86_64", "--index-url", local_index, "--explain"
    )
    assert code == 1
    pkg = data["packages"][0]
    assert pkg["results"] == {"linux-x86_64": "source"}
    assert pkg["rejected"]["linux-x86_64"] == [
        {
            "file": "stableext-1.0-cp311-abi3-manylinux_2_17_x86_64.whl",
            "reason": "abi3 wheels can't be used on free-threaded Python (only abi3t ones can)",
        }
    ]


# --- Case 6: musllinux vs manylinux ---


def test_case_musllinux_vs_manylinux(capsys, local_index, isolated_home, pip_probes, tmp_path):
    r_pip, _ = pip_probes["glibconly_musl"]
    assert r_pip.returncode == 1

    r_uv = _uv_compile(
        local_index, isolated_home, "glibconly==1.0", platform="x86_64-unknown-linux-musl", only_binary=True
    )
    assert r_uv.returncode == 1

    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.13-alpine\n", encoding="utf-8")
    code, data = _wg_json(
        capsys, "glibconly==1.0", "--dockerfile", str(dockerfile), "--index-url", local_index, "--explain"
    )
    assert code == 1
    pkg = data["packages"][0]
    assert pkg["results"] == {"musl-x86_64": "source"}
    assert pkg["rejected"]["musl-x86_64"] == [
        {
            "file": "glibconly-1.0-cp313-cp313-manylinux_2_17_x86_64.whl",
            "reason": "manylinux_2_17_x86_64 is a glibc wheel; musl (Alpine) needs musllinux",
        }
    ]


# --- Cases 7 & 8: py3-none-musllinux wheels and dev-only lockfile packages ---


def test_case_py3_none_musllinux(capsys, local_index, isolated_home, pip_probes):
    r_musl, _ = pip_probes["musltool_musl"]
    assert r_musl.returncode == 0
    assert "musltool-1.0-py3-none-musllinux_1_2_x86_64.whl" in r_musl.stdout

    r_glibc, _ = pip_probes["musltool_glibc"]
    assert r_glibc.returncode == 1

    r_uv_musl = _uv_compile(
        local_index, isolated_home, "musltool==1.0", platform="x86_64-unknown-linux-musl", only_binary=True
    )
    assert r_uv_musl.returncode == 0
    assert "musltool==1.0" in r_uv_musl.stdout

    r_uv_glibc = _uv_compile(
        local_index, isolated_home, "musltool==1.0", platform="x86_64-manylinux_2_36", only_binary=True
    )
    assert r_uv_glibc.returncode == 1

    code, data = _wg_json(
        capsys,
        "musltool==1.0",
        "-p",
        "3.13",
        "-t",
        "musl-x86_64,linux-x86_64",
        "--index-url",
        local_index,
        "--explain",
    )
    assert code == 1
    pkg = data["packages"][0]
    assert pkg["results"] == {"musl-x86_64": "wheel", "linux-x86_64": "source"}
    assert pkg["rejected"]["linux-x86_64"] == [
        {
            "file": "musltool-1.0-py3-none-musllinux_1_2_x86_64.whl",
            "reason": "musllinux_1_2_x86_64 is a musl wheel; glibc Linux needs manylinux",
        }
    ]


def test_case_dev_only_wheels(capsys, local_index, isolated_home, tmp_path):
    proj = tmp_path / "devproj"
    proj.mkdir()
    (proj / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\nrequires-python = ">=3.11"\n'
        'dependencies = ["appdep==1.0"]\n\n'
        '[dependency-groups]\ndev = ["musltool==1.0"]\n',
        encoding="utf-8",
    )
    if UV is not None:
        r_lock = _run_uv(["lock", "--python", sys.executable, "--default-index", local_index], isolated_home, cwd=proj)
        assert r_lock.returncode == 0, r_lock.stderr
        r_export = _run_uv(
            ["export", "--frozen", "--no-hashes", "--no-emit-project", "--no-dev"], isolated_home, cwd=proj
        )
        assert r_export.returncode == 0, r_export.stderr
        assert "appdep==1.0" in r_export.stdout
        assert "musltool" not in r_export.stdout
    else:
        (proj / "uv.lock").write_text(
            'version = 1\nrequires-python = ">=3.11"\n'
            '[[package]]\nname = "demo"\nversion = "0.1.0"\nsource = { virtual = "." }\n'
            'dependencies = [{ name = "appdep" }]\n'
            '[package.dev-dependencies]\ndev = [{ name = "musltool" }]\n'
            '[[package]]\nname = "appdep"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
            f'wheels = [{{ url = "{PYPI_FILES}/appdep-1.0-py3-none-any.whl" }}]\n'
            '[[package]]\nname = "musltool"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
            f'sdist = {{ url = "{PYPI_FILES}/musltool-1.0.tar.gz" }}\n'
            f'wheels = [{{ url = "{PYPI_FILES}/musltool-1.0-py3-none-musllinux_1_2_x86_64.whl" }}]\n',
            encoding="utf-8",
        )

    # Without --no-dev, musltool shows up as a glibc source gap; with --no-dev it is excluded.
    code_all, data_all = _wg_json(capsys, str(proj / "uv.lock"), "-p", "3.13", "-t", "linux-x86_64")
    assert code_all == 1
    assert any(p["name"] == "musltool" and p["results"] == {"linux-x86_64": "source"} for p in data_all["packages"])

    code_prod, data_prod = _wg_json(capsys, str(proj / "uv.lock"), "--no-dev", "-p", "3.13", "-t", "linux-x86_64")
    assert code_prod == 0
    assert [p["name"] for p in data_prod["packages"]] == ["appdep"]
    assert data_prod["packages"][0]["results"] == {"linux-x86_64": "wheel"}


# --- Case 9: pre-releases ---


def test_case_pre_releases(capsys, local_index, isolated_home, pip_probes, fake_pypi, monkeypatch):
    r_pip, urls = pip_probes["prepkg_range"]
    assert r_pip.returncode == 0, r_pip.stderr
    assert urls == [f"{local_index.removesuffix('/simple')}/files/prepkg-1.0.tar.gz"]

    r_uv = _uv_compile(local_index, isolated_home, "prepkg>=1.0")
    assert r_uv.returncode == 0
    assert "prepkg==1.0" in r_uv.stdout
    assert "2.0rc1" not in r_uv.stdout

    code, data = _wg_json(capsys, "prepkg>=1.0", "-p", "3.13", "-t", "linux-x86_64", "--index-url", local_index)
    assert code == 1
    assert data["packages"][0]["version"] == "1.0"
    assert data["packages"][0]["results"] == {"linux-x86_64": "source"}

    # For a PyPI-origin pin, --fix skips pre-release 2.0rc1 and reports sdist_only (1.0 has only an sdist).
    monkeypatch.setitem(
        FAKE_INDEX,
        "prepkg",
        {
            "2.0rc1": ["prepkg-2.0rc1-py3-none-any.whl", "prepkg-2.0rc1.tar.gz"],
            "1.0": ["prepkg-1.0.tar.gz"],
        },
    )
    code_fix, data_fix = _wg_json(capsys, "prepkg==1.0", "-p", "3.13", "-t", "linux-x86_64", "--fix")
    assert code_fix == 1
    assert data_fix["packages"][0]["fix"]["linux-x86_64"]["kind"] == "none"
    assert data_fix["packages"][0]["fix"]["linux-x86_64"]["reason"] == "sdist_only"


# --- Case 10: yanked wheels and yanked releases ---


def test_case_yanked_releases(capsys, local_index, isolated_home, pip_probes):
    files_base = f"{local_index.removesuffix('/simple')}/files"

    # (a) Exact pin with a yanked wheel and a live sdist: pip skips the yanked wheel and selects the sdist.
    r_pip, urls = pip_probes["halfyanked_pin"]
    assert r_pip.returncode == 0, r_pip.stderr
    assert urls == [f"{files_base}/halfyanked-1.0.tar.gz"]

    code, data = _wg_json(
        capsys, "halfyanked==1.0", "-p", "3.13", "-t", "linux-x86_64", "--index-url", local_index, "--explain"
    )
    assert code == 1
    pkg = data["packages"][0]
    assert pkg["results"] == {"linux-x86_64": "source"}
    assert pkg["rejected"]["linux-x86_64"] == [{"file": "halfyanked-1.0-py3-none-any.whl", "reason": "yanked"}]

    # (b) Range with a yanked 2.0 wheel and live 1.0 sdist: both pip and uv skip 2.0 and pick 1.0.
    r_pip_rng, rng_urls = pip_probes["yankednew_range"]
    assert r_pip_rng.returncode == 0, r_pip_rng.stderr
    assert rng_urls == [f"{files_base}/yankednew-1.0.tar.gz"]

    r_uv = _uv_compile(local_index, isolated_home, "yankednew>=1.0")
    assert r_uv.returncode == 0
    assert "yankednew==1.0" in r_uv.stdout
    assert "2.0" not in r_uv.stdout

    code_rng, data_rng = _wg_json(
        capsys, "yankednew>=1.0", "-p", "3.13", "-t", "linux-x86_64", "--index-url", local_index
    )
    assert code_rng == 1
    assert data_rng["packages"][0]["version"] == "1.0"
    assert data_rng["packages"][0]["results"] == {"linux-x86_64": "source"}


# --- Case 11: environment markers ---


def test_case_environment_markers(capsys, local_index, isolated_home, pip_probes, tmp_path):
    r_linux = _uv_compile(
        local_index,
        isolated_home,
        "winonly==1.0 ; sys_platform == 'win32'",
        platform="x86_64-manylinux_2_36",
        only_binary=True,
    )
    assert r_linux.returncode == 0
    assert "winonly" not in r_linux.stdout

    r_win = _uv_compile(
        local_index,
        isolated_home,
        "winonly==1.0 ; sys_platform == 'win32'",
        platform="x86_64-pc-windows-msvc",
        only_binary=True,
    )
    assert r_win.returncode == 0
    assert "winonly==1.0" in r_win.stdout

    # pip evaluates the marker against the host OS: selects the win_amd64 wheel on Windows, omits it elsewhere.
    r_pip, urls = pip_probes["marker_host"]
    assert r_pip.returncode == 0, r_pip.stderr
    if sys.platform == "win32":
        assert urls == [f"{local_index.removesuffix('/simple')}/files/winonly-1.0-cp313-cp313-win_amd64.whl"]
    else:
        assert urls == []

    req = tmp_path / "requirements.txt"
    req.write_text("winonly==1.0 ; sys_platform == 'win32'\n", encoding="utf-8")
    code, data = _wg_json(capsys, str(req), "-p", "3.13", "-t", "linux-x86_64,win-amd64", "--index-url", local_index)
    assert code == 0
    assert data["packages"][0]["results"] == {"linux-x86_64": "n/a", "win-amd64": "wheel"}


# --- Documentation drift & link checks ---


def _sections_by_anchor(text: str) -> dict[str, str]:
    matches = list(re.finditer(r"^## .+? \{#([a-z0-9-]+)\}\s*$", text, re.MULTILINE))
    sections: dict[str, str] = {}
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        sections[match.group(1)] = text[match.start() : end]
    return sections


def _doc_anchors(path: Path) -> set[str]:
    anchors: set[str] = set()
    fenced = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced or not (m := re.match(r"^#{1,6} (.+)$", line)):
            continue
        heading = m.group(1).strip()
        if explicit := re.search(r"\{#([a-z0-9-]+)\}\s*$", heading):
            anchors.add(explicit.group(1))
            heading = heading[: explicit.start()].strip()
        slug = re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
        anchors.add(slug)
    return anchors


def test_why_not_a_script_doc_matches_all_tested_cases():
    text = DOC.read_text(encoding="utf-8")
    sections = _sections_by_anchor(text)
    expected_anchors = [case.anchor for case in CASES]
    assert len(CASES) >= 8
    assert list(sections) == expected_anchors

    summary_links = re.findall(r"^\| \[[^\]]+\]\(#([a-z0-9-]+)\) \|", text, re.MULTILINE)
    assert summary_links == expected_anchors

    for case in CASES:
        body = sections[case.anchor]
        assert "```bash" in body, f"section {case.anchor} needs a bash reproduce block"
        assert "pip" in body or "uv " in body, f"section {case.anchor} needs a pip or uv command"
        assert "wheelgap " in body, f"section {case.anchor} needs a wheelgap command"
        for snippet in case.expected_snippets:
            assert snippet in body, f"section {case.anchor} is missing expected text: {snippet!r}"


def test_why_not_a_script_is_linked_from_readme_ci_and_mkdocs():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    match = re.search(r"^## How it works\n(.*?)(?=^## |\Z)", readme, re.MULTILINE | re.DOTALL)
    assert match is not None
    assert "https://wheelgap.github.io/wheelgap/why-not-a-script/" in match.group(1)

    ci_doc = (ROOT / "docs" / "ci.md").read_text(encoding="utf-8")
    assert "(why-not-a-script.md)" in ci_doc
    assert "pip or uv, as applicable" in ci_doc

    mkdocs = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    assert "why-not-a-script.md" in mkdocs

    # Every relative link (and optional #anchor) in docs/why-not-a-script.md resolves to a real docs file and heading.
    text = DOC.read_text(encoding="utf-8")
    for target, anchor in re.findall(r"\]\(([^)#\s]+\.md)(?:#([^)\s]+))?\)", text):
        dest = ROOT / "docs" / target
        assert dest.is_file(), f"broken relative docs link: {target}"
        if anchor:
            assert anchor in _doc_anchors(dest), f"broken anchor {target}#{anchor}"


def test_isolated_env_strips_virtual_env_and_proxy_vars(tmp_path, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "ft-venv"))
    monkeypatch.setenv("UV_PYTHON", "3.14t")
    monkeypatch.setenv("PIP_INDEX_URL", "https://example.invalid/simple")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    env = _isolated_env(tmp_path)
    assert "VIRTUAL_ENV" not in env
    assert env["PIP_CONFIG_FILE"] == os.devnull
    assert not any(
        k.upper().startswith(("UV_", "PIP_", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"))
        for k in env
        if k != "PIP_CONFIG_FILE"
    )
    assert env["NO_PROXY"] == "127.0.0.1,localhost"


def test_uv_compile_pins_gil_cpython_when_runner_is_free_threaded(tmp_path, monkeypatch):
    # Simulate running under a free-threaded 3.14t interpreter: discovery must locate an installed GIL CPython
    # offline and _uv_compile must pass it explicitly via --python.
    fake_ft = tmp_path / "fake-3.14t" / "python"
    monkeypatch.setattr(sys, "executable", str(fake_ft))
    monkeypatch.setattr(sys.modules[__name__], "_is_default_gil_cpython_process", lambda: False)
    gil_python = _discover_installed_gil_cpython()
    assert Path(gil_python).resolve() != fake_ft.resolve()
    assert _is_gil_cpython(gil_python)

    recorded: list[list[str]] = []

    def fake_run_uv(args: list[str], home: Path, *, stdin: str | None = None, cwd: Path | None = None):
        recorded.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(sys.modules[__name__], "_find_gil_cpython", lambda: gil_python)
    monkeypatch.setattr(sys.modules[__name__], "_run_uv", fake_run_uv)
    _uv_compile(
        "http://127.0.0.1:1/simple", tmp_path, "newglibc==1.0", platform="x86_64-manylinux_2_39", only_binary=True
    )
    assert recorded and recorded[0][2:4] == ["--python", gil_python]
