"""Offline tests for the Claude Code plugin's advisory pre-install hook."""

import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from wheelgap import pypi
from wheelgap.cli import main as cli_main

ROOT = Path(__file__).parents[1]
SPEC = importlib.util.spec_from_file_location(
    "wheelgap_pre_install", ROOT / "integrations/claude-code/hooks/pre_install.py"
)
assert SPEC and SPEC.loader
hook = importlib.util.module_from_spec(SPEC)
sys.path.insert(0, str(ROOT / "integrations/claude-code/hooks"))
try:
    SPEC.loader.exec_module(hook)
finally:
    sys.path.pop(0)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("uv add httpx", ["httpx"]),
        ("uv pip install 'httpx==0.28.1' idna", ["httpx==0.28.1", "idna"]),
        ("pip install pydantic_core==2.4.0", ["pydantic_core==2.4.0"]),
        ("poetry add orjson", ["orjson"]),
        ('pdm add "armlib==1.0+local"', ["armlib==1.0+local"]),
        ("uv add --dev httpx", ["httpx"]),
        ("uv add --group docs httpx", ["httpx"]),
        ("uv add --optional docs httpx", ["httpx"]),
        ("uv add --group=docs httpx idna", ["httpx", "idna"]),
        ("uv add --optional=docs httpx==1.2", ["httpx==1.2"]),
        ("uv add httpx --group docs idna httpx", ["httpx", "idna"]),
        ("pip install -U httpx", ["httpx"]),
        ("pip install -q httpx", ["httpx"]),
        ("pip install --upgrade httpx", ["httpx"]),
        ("pip install --quiet httpx -U idna==1.2", ["httpx", "idna==1.2"]),
        ("uv pip install -U -q httpx", ["httpx"]),
    ],
)
def test_plain_installs(command, expected):
    assert hook.packages(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        "pip install -r requirements.txt",
        "pip install -e .",
        "uv add https://example.org/a.whl",
        "uv add $PACKAGE",
        "uv add `whoami`",
        "pip install 'a>=1'",
        "pip install a[extra]",
        "uv add a && echo b",
        "pip install a\npip install b",
        "uv add a; echo b",
        "uv\u00a0add\u00a0a",
        "pip install a | cat",
        "pip install a > log",
        "pip install a --index-url https://example.org",
        "pip install -U a --index-url https://example.org",
        "pip install -q -r requirements.txt",
        "pip install -U --no-binary a b",
        "pip install --dev a",
        "poetry add --dev a",
        "uv add --dev --index-url https://example.org a",
        "uv add --group",
        "uv add --group --dev a",
        "uv add --group=$GROUP a",
        "uv add --optional docs",
        "uv add --optional= a",
        "uv add --unknown a",
        "pip install -U a && echo b",
        "pip install a==1.*",
        "cd x && uv add a",
        "uv add",
        "echo pip install a",
    ],
)
def test_skip_unsupported_commands(command):
    assert hook.packages(command) == []


def event(path):
    return {"tool_name": "Bash", "cwd": str(path), "tool_input": {"command": "uv add pydantic-core"}}


def report(status="source"):
    return {
        "targets": [{"label": "linux-aarch64", "python": "3.15", "platform": "linux-aarch64"}],
        "packages": [
            {
                "name": "pydantic-core",
                "version": "2.41.5",
                "results": {"linux-aarch64": status},
                "suggest": {"linux-aarch64": "2.48.0"},
            }
        ],
    }


@pytest.fixture
def local_project(monkeypatch, tmp_path):
    monkeypatch.setattr(hook.shared, "custom_index", lambda: False)
    monkeypatch.setattr(hook.shared, "external_config", lambda root: False)
    return tmp_path


@pytest.mark.parametrize(
    "command",
    [
        "cd backend && uv add --dev pydantic-core",
        "cd ./backend && pip install -U pydantic-core",
        "cd backend/ && uv add --group docs pydantic-core",
    ],
)
def test_cd_uses_the_target_project_and_directory(monkeypatch, local_project, command):
    monkeypatch.delenv("CDPATH", raising=False)
    (local_project / ".git").mkdir()
    backend = local_project / "backend"
    backend.mkdir()
    (backend / "pyproject.toml").write_text(
        '[tool.wheelgap]\npython=["3.15"]\ntargets=["linux-aarch64"]\n', encoding="utf-8"
    )
    calls = []
    monkeypatch.setattr(hook.shared, "query", lambda args, cwd, deadline: calls.append((args, cwd)) or report())
    data = event(local_project)
    data["tool_input"]["command"] = command
    assert hook.check(data)
    assert len(calls) == 1
    assert calls[0][0][:5] == ["pydantic-core", "-p", "3.15", "-t", "linux-aarch64"]
    assert calls[0][1] == backend.resolve()


def test_cd_uses_the_subfolder_with_inherited_targets(monkeypatch, local_project):
    monkeypatch.delenv("CDPATH", raising=False)
    (local_project / "pyproject.toml").write_text(
        '[tool.wheelgap]\npython=["3.15"]\ntargets=["linux-aarch64"]\n', encoding="utf-8"
    )
    backend = local_project / "backend"
    backend.mkdir()
    (backend / "docker").mkdir()
    calls = []
    monkeypatch.setattr(hook.shared, "query", lambda args, cwd, deadline: calls.append((args, cwd)) or report())
    data = event(local_project)
    data["tool_input"]["command"] = "cd backend && pip install -q docker pydantic-core"
    assert hook.check(data)
    assert calls[0][0][0] == "pydantic-core" and "docker" not in calls[0][0]
    # From the project root, so wheelgap still reads the project's [tool.wheelgap] ignore and advisory settings.
    assert calls[0][1] == local_project.resolve()


@pytest.mark.parametrize(
    "command",
    [
        "cd ../outside && uv add a",
        "cd /tmp && uv add a",
        "cd missing && uv add a",
        "cd $DIR && uv add a",
        "cd backend; uv add a",
        "cd backend && uv add a && echo b",
        "cd backend && pip install -U --index-url https://example.org a",
        "cd backend && cd inner && uv add a",
        "cd backend\n&& uv add a",
        "cd - && uv add a",
    ],
)
def test_skip_unsafe_cd(monkeypatch, local_project, command):
    monkeypatch.delenv("CDPATH", raising=False)
    (local_project / ".git").mkdir()
    (local_project / "backend").mkdir()
    monkeypatch.setattr(hook.shared, "query", lambda *args: pytest.fail("must not look up names"))
    data = event(local_project)
    data["tool_input"]["command"] = command
    assert hook.check(data) == []


def test_cd_skips_symlink_outside_project(monkeypatch, local_project, tmp_path):
    monkeypatch.delenv("CDPATH", raising=False)
    root = local_project / "project"
    root.mkdir()
    (root / ".git").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (root / "backend").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    monkeypatch.setattr(hook.shared, "query", lambda *args: pytest.fail("must not look up names"))
    data = event(root)
    data["tool_input"]["command"] = "cd backend && uv add a"
    assert hook.check(data) == []


def test_cd_skips_private_subproject(monkeypatch, local_project):
    monkeypatch.delenv("CDPATH", raising=False)
    (local_project / ".git").mkdir()
    backend = local_project / "backend"
    backend.mkdir()
    (backend / "pyproject.toml").write_text('[tool.uv]\nindex-url="https://private.example/simple"\n', encoding="utf-8")
    monkeypatch.setattr(hook.shared, "query", lambda *args: pytest.fail("must not look up private names"))
    data = event(local_project)
    data["tool_input"]["command"] = "cd backend && uv add --dev a"
    assert hook.check(data) == []


def test_cd_skips_cdpath(monkeypatch, local_project):
    monkeypatch.setenv("CDPATH", "/other")
    (local_project / "backend").mkdir()
    monkeypatch.setattr(hook.shared, "query", lambda *args: pytest.fail("must not look up names"))
    data = event(local_project)
    data["tool_input"]["command"] = "cd backend && uv add a"
    assert hook.check(data) == []


def test_configured_targets_and_warning(monkeypatch, local_project):
    (local_project / "pyproject.toml").write_text(
        '[tool.wheelgap]\npython=["3.15"]\ntargets=["linux-aarch64"]\nglibc="2.17"\n', encoding="utf-8"
    )
    calls = []

    def query(args, cwd, deadline):
        calls.append((args, cwd, deadline))
        return report()

    monkeypatch.setattr(hook.shared, "query", query)
    assert hook.check(event(local_project)) == [
        "pydantic-core 2.41.5: no wheel for Python 3.15 on linux-aarch64; 2.48.0 has one"
    ]
    assert calls[0][0] == [
        "pydantic-core",
        "-p",
        "3.15",
        "-t",
        "linux-aarch64",
        "--glibc",
        "2.17",
        "--deps",
        "--explain",
        "--suggest",
        "--json",
    ]
    assert len(calls) == 1


@pytest.mark.parametrize("status", ["wheel", "n/a", "bundled"])
def test_clean_output_is_empty(status):
    assert hook.warnings(report(status)) == []


def test_discovery_uses_same_deadline(monkeypatch, local_project):
    calls = []

    def query(args, cwd, deadline):
        calls.append((args, deadline))
        if args[0] == "--suggest-targets":
            return {"config": {"python": ["3.15"], "targets": ["linux-aarch64"]}, "unreadable": []}
        return report()

    monkeypatch.setattr(hook.shared, "query", query)
    assert hook.check(event(local_project))
    assert calls[0][0] == ["--suggest-targets", str(local_project), "--json"]
    assert calls[0][1] == calls[1][1]
    assert calls[1][0][:5] == ["pydantic-core", "-p", "3.15", "-t", "linux-aarch64"]


@pytest.mark.parametrize("discovery", [{"config": {}}, {"config": {"python": ["3.15"]}}, {"unreadable": [{}]}])
def test_no_guess_when_targets_missing(monkeypatch, local_project, discovery):
    calls = []

    def query(args, cwd, deadline):
        calls.append(args)
        return discovery

    monkeypatch.setattr(hook.shared, "query", query)
    assert hook.check(event(local_project)) == []
    assert len(calls) == 1


def test_skip_private_project(monkeypatch, local_project):
    (local_project / "pyproject.toml").write_text(
        '[tool.uv]\nindex-url="https://private.example/simple"\n', encoding="utf-8"
    )

    def fail(*args):
        pytest.fail("must not look up private names")

    monkeypatch.setattr(hook.shared, "query", fail)
    assert hook.check(event(local_project)) == []


def test_timeout_is_advisory(monkeypatch, capsys, local_project):
    def timeout(*args):
        raise subprocess.TimeoutExpired("uvx", 20)

    monkeypatch.setattr(hook.shared, "query", timeout)
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(event(local_project))))
    assert hook.main() == 0
    assert json.loads(capsys.readouterr().out) == {
        "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": hook.shared.TIMED_OUT}
    }


def test_runner_has_timeout_and_no_shell(monkeypatch, local_project):
    def run(args, **kwargs):
        assert args == ["uvx", "--no-config", "wheelgap@latest", "--suggest-targets", ".", "--json"]
        assert 0 < kwargs["timeout"] <= 20
        assert kwargs["cwd"] == local_project
        assert not kwargs.get("shell")
        assert kwargs["capture_output"]
        return subprocess.CompletedProcess(args, 0, '{"config": {}}', "")

    monkeypatch.setattr(hook.subprocess, "run", run)
    monkeypatch.setattr(hook.time, "monotonic", lambda: 10)
    assert hook.shared.query(["--suggest-targets", ".", "--json"], local_project, 30) == {"config": {}}


def test_multi_target_warning_is_one_line_per_package():
    data = report()
    data["targets"].append({"label": "linux-x86_64", "python": "3.15", "platform": "linux-x86_64"})
    data["packages"][0]["results"]["linux-x86_64"] = "missing"
    data["packages"][0]["suggest"]["linux-x86_64"] = "2.48.0"
    assert hook.warnings(data) == [
        "pydantic-core 2.41.5: no wheel for Python 3.15 on linux-aarch64, Python 3.15 on linux-x86_64; 2.48.0 has one"
    ]


def test_old_python_says_the_check_was_skipped(monkeypatch, local_project):
    # The stock macOS python3 is 3.9, which has no tomllib: say so on an install, and stay quiet otherwise.
    monkeypatch.setattr(hook.shared, "tomllib", None)
    monkeypatch.setattr(hook.shared, "query", lambda *a: pytest.fail("no lookup without tomllib"))
    assert hook.check(event(local_project)) == [hook.shared.OLD_PYTHON]
    quiet = {"tool_name": "Bash", "cwd": str(local_project), "tool_input": {"command": "ls"}}
    assert hook.check(quiet) == []


@pytest.mark.parametrize("folder", ["", "sub"])
def test_a_name_that_is_also_a_path_is_left_out(monkeypatch, local_project, folder):
    # wheelgap reads `docker` as the docker/ folder when it exists, so it would check that folder's requirements.
    (local_project / "pyproject.toml").write_text(
        '[tool.wheelgap]\npython=["3.15"]\ntargets=["linux-aarch64"]\n', encoding="utf-8"
    )
    cwd = local_project / folder
    cwd.mkdir(exist_ok=True)
    (cwd / "docker").mkdir()
    calls = []
    monkeypatch.setattr(hook.shared, "query", lambda args, cwd, deadline: calls.append(args) or report())
    only = {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": "pip install docker"}}
    assert hook.check(only) == [] and calls == []
    both = {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": "pip install docker pydantic-core"}}
    hook.check(both)
    assert calls[0][0] == "pydantic-core" and "docker" not in calls[0]


@pytest.mark.parametrize("key", ["macos", "ios"])
def test_a_major_only_apple_version_is_read(key):
    # wheelgap takes `--macos 14`; the hook mustn't turn itself off for it.
    assert hook.shared.target_args({"python": ["3.14"], "targets": ["macos-arm64"], key: "14"})[-2:] == [
        f"--{key}",
        "14",
    ]


def test_hook_registration():
    data = json.loads((ROOT / "integrations/claude-code/hooks/hooks.json").read_text(encoding="utf-8"))
    entry = data["hooks"]["PreToolUse"][0]
    assert entry["matcher"] == "Bash"
    # `|| true`: a missing python3 (Windows without one on PATH) mustn't report a hook error on every command.
    assert entry["hooks"][0]["command"].endswith('/hooks/pre_install.py" || true')
    assert entry["hooks"][0]["timeout"] >= hook.shared.TIME_LIMIT


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        ("pip.conf", "[global]\nindex-url=https://private.example/simple\n", True),
        ("pip.ini", "[install]\nextra-index-url=https://private.example/simple\n", True),
        ("pip.conf", "[global]\ntimeout=10\n", False),
        ("uv.toml", '[[index]]\nurl="https://private.example/simple"\n', True),
        ("config.toml", '[pypi]\nurl="https://private.example/simple"\n', True),
        ("uv.toml", 'cache-dir="cache"\n', False),
    ],
)
def test_installer_configuration(name, content, expected, tmp_path):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    assert hook.shared.configured_index(path) is expected


def test_external_index_skips_lookup(monkeypatch, local_project):
    monkeypatch.setattr(hook.shared, "external_config", lambda root: True)

    def fail(*args):
        pytest.fail("must not look up private names")

    monkeypatch.setattr(hook.shared, "query", fail)
    assert hook.check(event(local_project)) == []


def test_warning_reads_actual_cli_json(fake_pypi, capsys, monkeypatch):
    fetch = pypi.fetch_json

    def fetch_with_metadata(*args, **kwargs):
        data = fetch(*args, **kwargs)
        # The fake release is an sdist with explicitly empty Requires-Dist, not unknown dependency metadata.
        data["info"]["requires_dist"] = []
        return data

    monkeypatch.setattr(pypi, "fetch_json", fetch_with_metadata)
    cli_main(["ranged==1.9", "-p", "3.13", "-t", "linux-x86_64", "--deps", "--explain", "--suggest", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert hook.warnings(report) == ["ranged 1.9: no wheel for Python 3.13 on linux-x86_64; 2.0 has one"], report


def test_a_dependency_names_what_brings_it_in_and_no_release():
    # `uv add pydantic==2.10.0`: pydantic pins pydantic-core==2.27.0, so pydantic-core's newer release with a wheel
    # can't be promised on its own; say which package needs it instead.
    data = {
        "targets": [{"label": "linux-x86_64", "python": "3.14t", "platform": "linux-x86_64"}],
        "packages": [
            {"name": "pydantic", "version": "2.10.0", "direct": {}, "results": {"linux-x86_64": "wheel"}},
            {
                "name": "pydantic_core",
                "version": "2.27.0",
                "direct": {"linux-x86_64": ["pydantic"]},
                "via": {"linux-x86_64": ["pydantic", "pydantic_core"]},
                "results": {"linux-x86_64": "source"},
                "suggest": {"linux-x86_64": "2.35.0"},
            },
        ],
    }
    assert hook.warnings(data) == [
        "pydantic_core (needed by pydantic) 2.27.0: no wheel for Python 3.14t on linux-x86_64"
    ]


def test_patch_pin_target_args():
    assert hook.shared.target_args({"python": ["3.15.0"], "targets": ["linux-x86_64"]}) == [
        "-p",
        "3.15.0",
        "-t",
        "linux-x86_64",
    ]
