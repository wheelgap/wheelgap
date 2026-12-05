"""Offline tests for the Claude Code plugin's advisory pre-install hook."""

import importlib.util
import io
import json
import subprocess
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
SPEC.loader.exec_module(hook)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("uv add httpx", ["httpx"]),
        ("uv pip install 'httpx==0.28.1' idna", ["httpx==0.28.1", "idna"]),
        ("pip install pydantic_core==2.4.0", ["pydantic_core==2.4.0"]),
        ("poetry add orjson", ["orjson"]),
        ('pdm add "armlib==1.0+local"', ["armlib==1.0+local"]),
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
    monkeypatch.setattr(hook, "custom_index", lambda: False)
    monkeypatch.setattr(hook, "external_config", lambda root: False)
    return tmp_path


def test_configured_targets_and_warning(monkeypatch, local_project):
    (local_project / "pyproject.toml").write_text(
        '[tool.wheelgap]\npython=["3.15"]\ntargets=["linux-aarch64"]\nglibc="2.17"\n', encoding="utf-8"
    )
    calls = []

    def query(args, cwd, deadline):
        calls.append((args, cwd, deadline))
        return report()

    monkeypatch.setattr(hook, "query", query)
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

    monkeypatch.setattr(hook, "query", query)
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

    monkeypatch.setattr(hook, "query", query)
    assert hook.check(event(local_project)) == []
    assert len(calls) == 1


def test_skip_private_project(monkeypatch, local_project):
    (local_project / "pyproject.toml").write_text(
        '[tool.uv]\nindex-url="https://private.example/simple"\n', encoding="utf-8"
    )

    def fail(*args):
        pytest.fail("must not look up private names")

    monkeypatch.setattr(hook, "query", fail)
    assert hook.check(event(local_project)) == []


def test_timeout_is_advisory(monkeypatch, capsys, local_project):
    def timeout(*args):
        raise subprocess.TimeoutExpired("uvx", 20)

    monkeypatch.setattr(hook, "query", timeout)
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(event(local_project))))
    assert hook.main() == 0
    assert json.loads(capsys.readouterr().out) == {
        "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": hook.TIMED_OUT}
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
    assert hook.query(["--suggest-targets", ".", "--json"], local_project, 30) == {"config": {}}


def test_multi_target_warning_is_one_line_per_package():
    data = report()
    data["targets"].append({"label": "linux-x86_64", "python": "3.15", "platform": "linux-x86_64"})
    data["packages"][0]["results"]["linux-x86_64"] = "missing"
    data["packages"][0]["suggest"]["linux-x86_64"] = "2.48.0"
    assert hook.warnings(data) == [
        "pydantic-core 2.41.5: no wheel for Python 3.15 on linux-aarch64, Python 3.15 on linux-x86_64; 2.48.0 has one"
    ]


def test_hook_registration():
    data = json.loads((ROOT / "integrations/claude-code/hooks/hooks.json").read_text(encoding="utf-8"))
    entry = data["hooks"]["PreToolUse"][0]
    assert entry["matcher"] == "Bash"
    assert entry["hooks"][0]["command"].endswith('/hooks/pre_install.py"')
    assert entry["hooks"][0]["timeout"] >= hook.TIME_LIMIT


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
    assert hook.configured_index(path) is expected


def test_external_index_skips_lookup(monkeypatch, local_project):
    monkeypatch.setattr(hook, "external_config", lambda root: True)

    def fail(*args):
        pytest.fail("must not look up private names")

    monkeypatch.setattr(hook, "query", fail)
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
