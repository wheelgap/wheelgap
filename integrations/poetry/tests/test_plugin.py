"""`poetry wheelgap` against real Poetry, offline: each test makes a small Poetry 2 project in tmp_path."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from poetry_plugin_wheelgap.plugin import passthrough_args

# fastlib has a wheel only for CPython 3.13 on musl aarch64, so it builds from source everywhere else.
PACKAGES = """\
[[package]]
name = "fastlib"
version = "2.0.0"
description = ""
optional = false
python-versions = ">=3.9"
groups = ["main"]
files = [
    {file = "fastlib-2.0.0-cp313-cp313-musllinux_1_2_aarch64.whl", hash = "sha256:00"},
    {file = "fastlib-2.0.0.tar.gz", hash = "sha256:00"},
]
"""

PYPROJECT = """\
[project]
name = "demo"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = []

[tool.poetry]
package-mode = false
"""


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """Keep Poetry's cache and config out of the user's, and wheelgap's cache too."""
    home = tmp_path / "home"
    return {
        **os.environ,
        "POETRY_CACHE_DIR": str(home / "cache"),
        "POETRY_CONFIG_DIR": str(home / "config"),
        "POETRY_DATA_DIR": str(home / "data"),
        "XDG_CACHE_HOME": str(home / "xdg-cache"),
        "NO_COLOR": "1",
    }


def poetry(*args: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "poetry", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=120
    )


def wheelgap(*args: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "wheelgap", *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=120
    )


def make_project(folder: Path, env: dict[str, str], config: str = "") -> Path:
    """A Poetry project whose poetry.lock is fresh and holds fastlib."""
    folder.mkdir(parents=True)
    (folder / "pyproject.toml").write_text(PYPROJECT + config, encoding="utf-8")
    locked = poetry("lock", cwd=folder, env=env)
    assert locked.returncode == 0, locked.stderr
    lock = folder / "poetry.lock"
    text = lock.read_text(encoding="utf-8")
    assert "package = []\n" in text
    lock.write_text(text.replace("package = []\n", PACKAGES), encoding="utf-8")
    return folder


def test_listed(tmp_path: Path, env: dict[str, str]) -> None:
    listed = poetry("list", cwd=tmp_path, env=env)
    assert listed.returncode == 0, listed.stderr
    assert "wheelgap" in listed.stdout


@pytest.mark.parametrize(
    "args",
    [
        ["-p", "3.13", "-t", "linux-x86_64", "--offline"],  # a gap: exit 1
        ["-p", "3.13", "-t", "linux-x86_64", "--offline", "--fail-on", "missing"],  # a source build passes: exit 0
        ["-p", "3.13", "-t", "musl-aarch64", "--offline", "--json"],
        ["-p", "3.13", "-t", "nowhere-x86_64", "--offline"],  # an unknown target: wheelgap's error, exit 2
    ],
)
def test_same_answer_and_exit_code_as_wheelgap(tmp_path: Path, env: dict[str, str], args: list[str]) -> None:
    project = make_project(tmp_path / "proj", env)
    plugin = poetry("wheelgap", *args, cwd=project, env=env)
    direct = wheelgap(str(project / "poetry.lock"), *args, cwd=project, env=env)
    assert plugin.returncode == direct.returncode
    assert plugin.stdout == direct.stdout
    assert plugin.stderr == direct.stderr


def test_config_applies_and_arguments_win(tmp_path: Path, env: dict[str, str]) -> None:
    config = '\n[tool.wheelgap]\npython = ["3.13"]\ntargets = ["linux-x86_64"]\noffline = true\n'
    project = make_project(tmp_path / "proj", env, config)

    from_config = poetry("wheelgap", cwd=project, env=env)
    assert from_config.returncode == 1, from_config.stderr
    assert "linux-x86_64" in from_config.stdout
    assert "Python 3.13" in from_config.stdout

    overridden = poetry("wheelgap", "-t", "musl-aarch64", "--json", cwd=project, env=env)
    assert overridden.returncode == 0, overridden.stderr
    assert json.loads(overridden.stdout)["targets"] == [
        {"label": "musl-aarch64", "python": "3.13", "platform": "musl-aarch64"}
    ]


def test_poetry_global_options_go_to_wheelgap_after_double_dash(tmp_path: Path, env: dict[str, str]) -> None:
    project = make_project(tmp_path / "proj", env)
    args = ["-p", "3.13", "-t", "linux-x86_64", "--offline"]
    plugin = poetry("wheelgap", *args, "--", "-q", cwd=project, env=env)
    direct = wheelgap("poetry.lock", *args, "-q", cwd=project, env=env)
    assert plugin.returncode == direct.returncode == 1
    assert plugin.stdout == direct.stdout
    assert plugin.stdout != wheelgap("poetry.lock", *args, cwd=project, env=env).stdout


def test_directory_option_even_when_named_like_the_command(tmp_path: Path, env: dict[str, str]) -> None:
    make_project(tmp_path / "wheelgap", env)
    plugin = poetry(
        "-C", "wheelgap", "wheelgap", "-p", "3.13", "-t", "linux-x86_64", "--offline", cwd=tmp_path, env=env
    )
    assert plugin.returncode == 1, plugin.stderr
    assert "fastlib" in plugin.stdout


def test_no_lock_is_an_error(tmp_path: Path, env: dict[str, str]) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    (project / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    plugin = poetry("wheelgap", "-p", "3.13", "--offline", cwd=project, env=env)
    assert plugin.returncode == 2
    assert "no poetry.lock" in plugin.stderr
    assert "poetry lock" in plugin.stderr


def test_stale_lock_is_checked_with_a_note(tmp_path: Path, env: dict[str, str]) -> None:
    project = make_project(tmp_path / "proj", env)
    pyproject = project / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8").replace("dependencies = []", 'dependencies = ["fastlib"]'),
        encoding="utf-8",
    )
    plugin = poetry("wheelgap", "-p", "3.13", "-t", "linux-x86_64", "--offline", cwd=project, env=env)
    assert plugin.returncode == 1
    assert "poetry.lock is out of date with pyproject.toml" in plugin.stderr
    assert "fastlib" in plugin.stdout


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (["wheelgap"], []),
        (["wheelgap", "-p", "3.15"], ["-p", "3.15"]),
        (["--directory", "wheelgap", "wheelgap", "-p", "3.15"], ["-p", "3.15"]),
        (["-C", "wheelgap", "wheelgap", "-t", "all"], ["-t", "all"]),
        (["--directory=wheelgap", "wheelgap", "-t", "all"], ["-t", "all"]),
        (["--no-ansi", "wheelgap", "--", "-q", "--no-cache"], ["-q", "--no-cache"]),
        (["wheelgap", "-p", "3.15", "--", "-q", "--", "x"], ["-p", "3.15", "-q", "--", "x"]),
        (["--"], []),
    ],
)
def test_passthrough_args(tokens: list[str], expected: list[str]) -> None:
    assert passthrough_args(tokens, {"-C", "--directory", "-P", "--project"}) == expected
