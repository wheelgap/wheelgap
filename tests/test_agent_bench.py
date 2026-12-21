import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "agent-bench" / "bench.py"
spec = importlib.util.spec_from_file_location("agent_bench", SCRIPT)
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


def test_paired_inputs_have_no_history_and_are_independent(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", repo], check=True)
    for name in bench.INPUTS:
        path = repo / name
        if name in (*bench.APP_DIRS, "tests"):
            path.mkdir()
            path = path / "__init__.py"
        path.write_text("before", encoding="utf-8")
    git = ["git", "-C", repo, "-c", "user.name=Test", "-c", "user.email=test@example.org"]
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "start"], check=True)
    # The start is pinned by its tree, so a commit that's gone (an old pull request merge) can be rebuilt.
    start = subprocess.check_output([*git, "rev-parse", "HEAD^{tree}"], text=True).strip()
    monkeypatch.setitem(bench.CASE, "start_tree", start)
    (repo / "main.py").write_text("later fix", encoding="utf-8")
    subprocess.run([*git, "commit", "-qam", "fixed"], check=True)

    out = tmp_path / "runs"
    bench.prepare(repo, out)
    assert list(bench.schedule()) == ["1-control", "1-wheelgap", "2-wheelgap", "2-control", "3-control", "3-wheelgap"]
    assert {p.name for p in out.iterdir()} == set(bench.schedule())
    assert len({p.read_bytes() for p in out.glob("*/prompt.txt")}) == 1
    assert {p.read_text() for p in out.glob("*/workspace/main.py")} == {"before"}
    assert not list(out.rglob(".git"))
    (out / "1-control/workspace/main.py").write_text("changed", encoding="utf-8")
    assert (out / "1-wheelgap/workspace/main.py").read_text() == "before"
    with pytest.raises(ValueError, match="already exists"):
        bench.prepare(repo, out)


def test_rejects_modified_grading_inputs(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM python:3.14", encoding="utf-8")
    with pytest.raises(ValueError, match="Dockerfile"):
        bench.validate_project(tmp_path)


@pytest.mark.parametrize(
    ("source", "url", "message"),
    [
        ('path = "../vendored"', "https://files.pythonhosted.org/pkg.whl", "PyPI release"),
        ('registry = "https://pypi.org/simple"', "https://example.org/pkg.whl", "PyPI artifact"),
    ],
)
def test_requires_upstream_artifacts(tmp_path, monkeypatch, source, url, message):
    monkeypatch.setitem(bench.CASE, "protected_blobs", {})
    (tmp_path / "pyproject.toml").write_text("[tool.uv]\npackage = false\n", encoding="utf-8")
    lock = f'[[package]]\nname = "pkg"\nsource = {{ {source} }}\nwheels = [{{ url = "{url}" }}]\n'
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        bench.validate_project(tmp_path)


def test_report_preserves_timeouts_and_missing_data(tmp_path, capsys):
    run = tmp_path / "2-wheelgap"
    run.mkdir()
    record = {"outcome": "timeout", "turns": 7, "seconds": 900, "usd": None, "summary": "Inspected A | B.\nTimed out."}
    (run / "result.json").write_text(json.dumps(record), encoding="utf-8")
    bench.report(tmp_path)
    output = capsys.readouterr().out
    assert output.count("pending") == 5
    assert r"| 2-wheelgap | timeout | 7 | 900 | — | — | Inspected A \| B. Timed out. |" in output


@pytest.mark.parametrize(
    "overrides", [{"verified": False}, {"upstream_releases": False}, {"usd": 0.31}, {"seconds": None}]
)
def test_unqualified_success_cannot_be_scored(tmp_path, overrides):
    record = {"outcome": "fixed", "verified": True, "upstream_releases": True, "turns": 1, "seconds": 15, "usd": 0}
    path = tmp_path / "result.json"
    path.write_text(json.dumps({**record, **overrides, "summary": "Checked."}), encoding="utf-8")
    with pytest.raises(ValueError):
        bench.result_fields(path)


def test_local_opencode_arms_differ_only_in_wheelgap_tools():
    spec = importlib.util.spec_from_file_location("bench_opencode", SCRIPT.with_name("run_opencode.py"))
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    control = adapter.configuration("control")
    treatment = adapter.configuration("wheelgap")
    assert treatment.pop("mcp")["wheelgap"]["command"] == ["wheelgap-mcp"]
    for tool in ("wheelgap_check_lockfile", "wheelgap_check_package"):
        assert treatment["permission"].pop(tool) == "allow"
    assert treatment == control
    assert control["permission"]["*"] == "deny"
    assert control["enabled_providers"] == ["local"]


def test_local_opencode_kills_the_run_at_the_deadline(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("bench_opencode", SCRIPT.with_name("run_opencode.py"))
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    if not hasattr(adapter.os, "killpg"):
        pytest.skip("The local adapter runs in a Linux sandbox")
    wrapper = tmp_path / "opencode"
    wrapper.write_text("#!/bin/sh\nexec /bin/sleep 20\n", encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(adapter, "LIMIT_SECONDS", 0.05)
    assert adapter.run("control", "inspect the fixture", tmp_path) == 124


def test_local_opencode_gets_only_the_environment_it_needs(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("bench_opencode", SCRIPT.with_name("run_opencode.py"))
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    if not hasattr(adapter.os, "killpg"):
        pytest.skip("The local adapter runs in a Linux sandbox")
    seen = tmp_path / "env.txt"
    wrapper = tmp_path / "opencode"
    wrapper.write_text(f"#!/bin/sh\n/usr/bin/env > '{seen}'\n", encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("GH_TOKEN", "controller-secret")
    assert adapter.run("control", "inspect the fixture", tmp_path) == 0
    names = {line.split("=", 1)[0] for line in seen.read_text(encoding="utf-8").splitlines()}
    assert "GH_TOKEN" not in names
    assert {"PATH", "OPENCODE_CONFIG"} <= names


def test_md2pdf_grades_dependencies_against_the_pinned_original_tree(tmp_path, monkeypatch):
    repo = tmp_path / "source"
    subprocess.run(["git", "init", "-q", repo], check=True)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text("def test_app(): pass\n", encoding="utf-8")
    project = (
        '[project]\nname = "md2pdf"\ndependencies = ["markdown>=3"]\n'
        '[project.optional-dependencies]\ncli = ["typer>=1"]\nlatex = []\n'
        '[dependency-groups]\ndev = ["pytest>=8"]\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
    )
    (repo / "pyproject.toml").write_text(project, encoding="utf-8")
    lock = '[[package]]\nname = "md2pdf"\nsource = { editable = "." }\n'
    (repo / "uv.lock").write_text(lock, encoding="utf-8")
    git = ["git", "-C", repo, "-c", "user.name=Test", "-c", "user.email=test@example.org"]
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "source"], check=True)
    tree = subprocess.check_output([*git, "rev-parse", "HEAD^{tree}"], text=True).strip()
    monkeypatch.setitem(bench.MD2PDF, "start_tree", tree)
    (repo / "tests/test_app.py").write_text("later upstream tests", encoding="utf-8")
    runs = tmp_path / "runs"
    bench.prepare(repo, runs, bench.MD2PDF)
    work = runs / "1-wheelgap/workspace"
    assert (runs / "1-wheelgap/prompt.txt").read_text(encoding="utf-8").strip() == bench.MD2PDF["prompt"]
    assert not list(runs.rglob(".git"))
    assert {row.name for row in runs.iterdir()} == set(bench.schedule())
    (work / "pyproject.toml").write_text(project.replace("markdown>=3", "markdown>=4"), encoding="utf-8")
    (work / "uv.lock").write_text(
        lock + '\n[[package]]\nname = "markdown"\nsource = { registry = "https://pypi.org/simple" }\n', encoding="utf-8"
    )
    (work / "new-test.py").write_text("extra file outside the baseline", encoding="utf-8")
    original_run = subprocess.run
    builds = []

    def inspect_build(cmd, **kwargs):
        if cmd[0] != "docker":
            return original_run(cmd, **kwargs)
        builds.append(cmd)
        assert "--platform=linux/amd64" in cmd
        assert (cmd[-1] / "tests/test_app.py").read_text(encoding="utf-8") == "def test_app(): pass\n"
        assert not (cmd[-1] / "new-test.py").exists()
        assert (cmd[-1] / "uv.lock").read_bytes() == (work / "uv.lock").read_bytes()

    monkeypatch.setattr(subprocess, "run", inspect_build)
    bench.verify_md2pdf(work, repo)
    (work / "pyproject.toml").write_text(project.replace('["tests"]', '["other"]'), encoding="utf-8")
    with pytest.raises(ValueError, match="test settings"):
        bench.verify_md2pdf(work, repo)
    (work / "pyproject.toml").write_text(project, encoding="utf-8")
    (work / "tests/test_app.py").write_text("changed suite", encoding="utf-8")
    with pytest.raises(ValueError, match="Original file changed"):
        bench.verify_md2pdf(work, repo)
    assert len(builds) == 1
