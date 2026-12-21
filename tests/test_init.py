"""`wheelgap init`: the [tool.wheelgap] table and the pull request gate workflow (src/wheelgap/init.py)."""

import io
import tomllib
from pathlib import Path

import pytest
from conftest import FIXTURES

from wheelgap import cli, init

CI = """\
name: test
on: push
jobs:
  test:
    strategy:
      matrix:
        os: [ubuntu-latest, macos-latest]
        python: ["3.12", "3.13"]
    runs-on: ${{ matrix.os }}
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: ${{ matrix.python }}
"""
PYPROJECT = (
    b'[project]\r\nname = "app"\r\nversion = "1"\r\n# a comment that must stay\r\n[tool.ruff]\r\nline-length = 99'
)


def repo(tmp_path, ci=CI):
    (tmp_path / ".git").mkdir()
    if ci is not None:
        (tmp_path / ".github" / "workflows").mkdir(parents=True)
        (tmp_path / ".github" / "workflows" / "test.yml").write_text(ci, encoding="utf-8")
    return tmp_path


def uv_project(tmp_path, ci=CI):
    root = repo(tmp_path, ci)
    (root / "uv.lock").write_bytes((FIXTURES / "uvproj" / "uv.lock").read_bytes())
    (root / "pyproject.toml").write_bytes(PYPROJECT)
    return root


def test_init_writes_the_table_and_the_workflow(tmp_path, capsys):
    root = uv_project(tmp_path)
    (root / ".python-version").write_text("3.12\n", encoding="utf-8")

    assert cli.main(["init", str(root), "--yes"]) == 0

    out = capsys.readouterr().out
    assert out.startswith(
        "Found uv.lock. Pythons from .python-version and CI: 3.12, 3.13. Platforms from CI: linux-x86_64, macos-arm64."
    )
    assert "Wrote [tool.wheelgap] to pyproject.toml." in out
    assert "Wrote .github/workflows/wheelgap.yml (fails a pull request that adds a wheel gap)." in out
    # Appended as text: every byte before it is the same, and its line endings follow the file's.
    written = (root / "pyproject.toml").read_bytes()
    assert written == PYPROJECT + (
        b'\r\n\r\n[tool.wheelgap]\r\npython = ["3.12", "3.13"]\r\ntargets = ["linux-x86_64", "macos-arm64"]\r\n'
    )
    assert cli.load_config(root / "pyproject.toml") == {
        "python": ["3.12", "3.13"],
        "targets": ["linux-x86_64", "macos-arm64"],
    }
    workflow = (root / ".github" / "workflows" / "wheelgap.yml").read_text(encoding="utf-8")
    assert f"uses: wheelgap/wheelgap@v{init.__version__}\n" in workflow
    assert "args: uv.lock\n" in workflow
    assert "compare-to: base" in workflow and "on: pull_request\n" in workflow


def test_init_leaves_python_to_python_version_when_it_says_the_same(tmp_path, capsys):
    # [tool.wheelgap] python is read before .python-version, so writing it would hide a bump from the gate.
    root = uv_project(tmp_path, CI.replace('["3.12", "3.13"]', '["3.13"]'))
    (root / ".python-version").write_text("3.13\n", encoding="utf-8")

    assert cli.main(["init", str(root), "--yes"]) == 0

    assert "the gate reads .python-version" in capsys.readouterr().out
    assert cli.load_config(root / "pyproject.toml") == {"targets": ["linux-x86_64", "macos-arm64"]}


def test_init_requirements_project_without_pyproject(tmp_path, capsys):
    root = repo(tmp_path)
    (root / "requirements.txt").write_text("fastlib==2.0.0\n", encoding="utf-8")

    assert cli.main(["init", str(root), "-y"]) == 0

    captured = capsys.readouterr()
    assert "Found requirements.txt." in captured.out
    assert "go in the workflow's args (init doesn't create one)" in captured.err
    assert not (root / "pyproject.toml").exists()
    workflow = (root / ".github" / "workflows" / "wheelgap.yml").read_text(encoding="utf-8")
    assert "args: requirements.txt -t linux-x86_64,macos-arm64 -p 3.12,3.13\n" in workflow


def test_init_dry_run_writes_nothing(tmp_path, capsys):
    root = uv_project(tmp_path)

    assert cli.main(["init", str(root), "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "Add to the end of pyproject.toml:" in out and "Create .github/workflows/wheelgap.yml:" in out
    assert out.rstrip().endswith("Nothing was written (--dry-run).")
    assert (root / "pyproject.toml").read_bytes() == PYPROJECT
    assert not (root / ".github" / "workflows" / "wheelgap.yml").exists()


def test_init_asks_first(tmp_path, capsys, monkeypatch):
    root = uv_project(tmp_path)

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stdin", Terminal("n\n"))
    assert cli.main(["init", str(root)]) == 0
    assert "Write this? [y/N] Nothing was written." in capsys.readouterr().out
    assert (root / "pyproject.toml").read_bytes() == PYPROJECT

    monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    assert cli.main(["init", str(root)]) == 0
    assert "Wrote [tool.wheelgap] to pyproject.toml." in capsys.readouterr().out


def test_init_writes_nothing_if_pyproject_changed_while_it_asked(tmp_path, capsys, monkeypatch):
    root = uv_project(tmp_path)
    edited = PYPROJECT + b'\r\n[tool.wheelgap]\r\ntargets = ["linux-x86_64"]\r\n'

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

        def readline(self, *args):
            (root / "pyproject.toml").write_bytes(edited)  # edited by hand before the answer
            return "y\n"

    monkeypatch.setattr("sys.stdin", Terminal())
    assert cli.main(["init", str(root)]) == 2
    assert "changed since it was read, so nothing was written" in capsys.readouterr().err
    assert (root / "pyproject.toml").read_bytes() == edited
    assert not (root / ".github" / "workflows" / "wheelgap.yml").exists()


def test_init_without_a_terminal_needs_yes(tmp_path, capsys, monkeypatch):
    root = uv_project(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))

    assert cli.main(["init", str(root)]) == 2

    assert "pass --yes" in capsys.readouterr().out
    assert (root / "pyproject.toml").read_bytes() == PYPROJECT


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (
            lambda root: (root / "pyproject.toml").write_bytes(PYPROJECT + b'\n[tool.wheelgap]\ntargets = ["all"]\n'),
            "already has a [tool.wheelgap] table, and init never edits one",
        ),
        (
            lambda root: (root / ".github" / "workflows" / "wheelgap.yml").write_text("name: mine\n"),
            ".github/workflows/wheelgap.yml already exists, and init never overwrites a file",
        ),
        (
            lambda root: (root / ".github" / "workflows" / "gate.yaml").write_text(
                "steps:\n  - uses: wheelgap/wheelgap@v0.18.0\n"
            ),
            ".github/workflows/gate.yaml already runs the wheelgap Action",
        ),
        (
            # An inline tool table can't take a [tool.wheelgap] header after it.
            lambda root: (root / "pyproject.toml").write_bytes(b'tool = {ruff = {}}\n[project]\nname = "app"\n'),
            "would change what the rest of it says",
        ),
    ],
)
def test_init_never_changes_what_is_there(tmp_path, capsys, setup, message):
    root = uv_project(tmp_path)
    setup(root)
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}

    assert cli.main(["init", str(root), "--yes"]) == 2

    captured = capsys.readouterr()
    assert message in captured.err
    assert captured.out.rstrip().endswith("Nothing was written.")
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before


def test_init_refuses_to_guess_platforms(tmp_path, capsys):
    root = uv_project(tmp_path, ci=None)
    (root / ".python-version").write_text("3.13\n", encoding="utf-8")

    assert cli.main(["init", str(root), "--yes"]) == 2

    err = capsys.readouterr().err
    assert "no platforms found" in err and "-t linux-x86_64,macos-arm64" in err
    assert (root / "pyproject.toml").read_bytes() == PYPROJECT

    # -t says which; the Python is .python-version's.
    assert cli.main(["init", str(root), "--yes", "-t", "linux-aarch64"]) == 0
    assert cli.load_config(root / "pyproject.toml") == {"targets": ["linux-aarch64"]}


def test_init_refuses_without_a_python(tmp_path, capsys):
    root = uv_project(tmp_path, ci=None)

    assert cli.main(["init", str(root), "-t", "linux-x86_64", "--yes"]) == 2
    assert "no Python found in .python-version or CI. Say which with -p" in capsys.readouterr().err

    assert cli.main(["init", str(root), "-t", "linux-x86_64", "-p", "3.13", "--yes"]) == 0
    assert tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["wheelgap"] == {
        "python": ["3.13"],
        "targets": ["linux-x86_64"],
    }


def test_init_refuses_a_bad_target(tmp_path, capsys):
    root = uv_project(tmp_path)
    assert cli.main(["init", str(root), "-t", "linux-sparc", "--yes"]) == 2
    assert "wheelgap: error:" in capsys.readouterr().err
    assert (root / "pyproject.toml").read_bytes() == PYPROJECT


def test_init_writes_a_gate_for_requirements_with_includes(tmp_path, capsys):
    root = repo(tmp_path)
    (root / "requirements").mkdir()
    (root / "requirements.txt").write_text("-r requirements/base.txt\n-c requirements/pins.txt\n", encoding="utf-8")
    (root / "requirements" / "base.txt").write_text("fastlib==2.0.0\n", encoding="utf-8")
    (root / "requirements" / "pins.txt").write_text("fastlib==2.0.0\n", encoding="utf-8")

    assert cli.main(["init", str(root), "--yes"]) == 0

    captured = capsys.readouterr()
    assert "requirements.txt includes requirements/base.txt, requirements/pins.txt" in captured.err
    workflow = (root / ".github" / "workflows" / "wheelgap.yml").read_text(encoding="utf-8")
    assert "args: requirements.txt" in workflow
    assert "compare-to: base" in workflow


def test_init_gitlab_job_watches_included_requirements_files(tmp_path, capsys):
    root = repo(tmp_path, ci=None)
    (root / ".gitlab-ci.yml").write_text("test:\n  script:\n    - pytest\n", encoding="utf-8")
    (root / "requirements").mkdir()
    (root / "requirements.txt").write_text("-r requirements/base.txt\n", encoding="utf-8")
    (root / "requirements" / "base.txt").write_text("fastlib==2.0.0\n", encoding="utf-8")

    assert cli.main(["init", str(root), "-p", "3.13", "-t", "linux-x86_64", "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "            - requirements.txt\n            - requirements/base.txt\n" in out


def test_init_refuses_an_include_outside_the_project(tmp_path, capsys):
    """#1047 review: the gate reads the includes from git too, so one outside the project must stop `init`, not be
    dropped silently (which would write a gate that exits 2 on every pull request)."""
    (tmp_path / "project").mkdir()
    root = repo(tmp_path / "project")
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "base.txt").write_text("fastlib==2.0.0\n", encoding="utf-8")
    (root / "requirements.txt").write_text("-r ../shared/base.txt\n", encoding="utf-8")

    assert cli.main(["init", str(root), "--yes"]) == 2

    captured = capsys.readouterr()
    assert "requirements.txt includes ../shared/base.txt, outside the project" in captured.err
    assert not (root / ".github" / "workflows" / "wheelgap.yml").exists()


def test_init_needs_the_repository_root(tmp_path, capsys):
    (tmp_path / "uv.lock").write_bytes((FIXTURES / "uvproj" / "uv.lock").read_bytes())
    assert cli.main(["init", str(tmp_path), "-t", "linux-x86_64", "-p", "3.13", "--yes"]) == 2
    assert "isn't the root of a git repository" in capsys.readouterr().err


def test_init_prints_the_gitlab_job(tmp_path, capsys):
    root = uv_project(tmp_path, ci=None)
    (root / ".gitlab-ci.yml").write_text("test:\n  image: python:3.13\n  script:\n    - pytest\n", encoding="utf-8")
    before = (root / ".gitlab-ci.yml").read_bytes()

    assert cli.main(["init", str(root), "-t", "linux-x86_64", "--yes"]) == 0

    out = capsys.readouterr().out
    assert "add this job to .gitlab-ci.yml yourself" in out
    assert f"- uvx wheelgap@{init.__version__} uv.lock --junit wheelgap-junit.xml" in out
    assert (root / ".gitlab-ci.yml").read_bytes() == before
    assert not (root / ".github").exists()  # a GitLab project gets no GitHub workflow
    assert cli.load_config(root / "pyproject.toml") == {"python": ["3.13"], "targets": ["linux-x86_64"]}


def test_init_gitlab_job_runs_when_python_version_changes(tmp_path, capsys):
    # With no python in the table, the job's Python is .python-version's, so a change to it must run the job.
    root = uv_project(tmp_path, ci=None)
    (root / ".gitlab-ci.yml").write_text("test:\n  script:\n    - pytest\n", encoding="utf-8")
    (root / ".python-version").write_text("3.13\n", encoding="utf-8")

    assert cli.main(["init", str(root), "-t", "linux-x86_64", "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "            - uv.lock\n            - pyproject.toml\n            - .python-version\n" in out


def test_init_pins_only_a_release(tmp_path):
    root = uv_project(tmp_path)
    with pytest.raises(init.InitError, match="isn't a release"):
        init.plan(root, [], [], version="0.20.0.dev1")


def test_init_workflow_is_read_by_the_strict_yaml_reader(tmp_path):
    # The same subset of YAML --suggest-targets reads: nothing in the generated file is ambiguous.
    from wheelgap.suggest_targets import Suggestions, read_workflow_text

    p = init.plan(uv_project(tmp_path), [], [])
    found = Suggestions()
    assert p.workflow is not None
    read_workflow_text(p.workflow, "wheelgap.yml", found)
    assert found.unreadable == []


def test_a_folder_named_init_is_still_an_input(fake_pypi, tmp_path, monkeypatch, capsys):
    (tmp_path / "init").mkdir()
    (tmp_path / "init" / "requirements.txt").write_text("purewheel==3.1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["init", "-p", "3.13", "-t", "linux-x86_64"]) == 0
    assert "requirements.txt · 1 package" in capsys.readouterr().out
    assert fake_pypi == ["https://pypi.org/pypi/purewheel/3.1/json"]


def test_init_no_action_writes_hash_pinned_read_only_workflow(tmp_path):
    root = uv_project(tmp_path)

    assert cli.main(["init", str(root), "--no-action", "--yes"]) == 0

    workflow = (root / init.WORKFLOW).read_text(encoding="utf-8")
    assert "uses: wheelgap/wheelgap@" not in workflow
    assert "pull-requests: write" not in workflow
    assert "contents: read" in workflow
    assert "persist-credentials: false" in workflow
    assert "--require-hashes --only-binary=:all:" in workflow
    assert "wheelgap==0.19.0 --hash=sha256:" in workflow
    assert "packaging==26.3 --hash=sha256:" in workflow
    assert "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1" in workflow
    assert 'old="${parents[0]}:./$lockfile"' in workflow
    assert "base.sha" not in workflow
    assert 'wheelgap.diff "$old" "./$lockfile"' in workflow
    assert 'exit "$result"' in workflow
    assert (root / "pyproject.toml").read_bytes().startswith(PYPROJECT)


def test_init_no_action_workflow_is_read_by_the_strict_yaml_reader(tmp_path):
    from wheelgap.suggest_targets import Suggestions, read_workflow_text

    p = init.plan(uv_project(tmp_path), [], [], no_action=True)
    found = Suggestions()
    assert p.workflow is not None
    read_workflow_text(p.workflow, "wheelgap.yml", found)
    assert found.unreadable == []


def test_docs_no_action_workflow_matches_the_generated_one():
    # docs/ci.md shows the uv.lock workflow; it must not drift from what init --no-action writes.
    docs = (Path(__file__).parent.parent / "docs" / "ci.md").read_text(encoding="utf-8")
    assert init._plain_workflow("uv.lock") in docs


def test_init_no_action_keeps_explicit_targets_without_pyproject(tmp_path, capsys):
    root = repo(tmp_path)
    (root / "requirements.txt").write_text("packaging==26.3\n", encoding="utf-8")

    assert cli.main(["init", str(root), "--no-action", "--dry-run", "-p", "3.13", "-t", "linux-x86_64"]) == 0

    out = capsys.readouterr().out
    assert 'wheelgap.diff "$old" "./$lockfile" -t linux-x86_64 -p 3.13' in out
    assert not (root / init.WORKFLOW).exists()


def test_init_no_action_does_not_change_gitlab_only_project(tmp_path, capsys):
    root = uv_project(tmp_path, ci=None)
    (root / ".gitlab-ci.yml").write_text("test:\n  script: python -V\n", encoding="utf-8")

    assert cli.main(["init", str(root), "--no-action", "--yes", "-p", "3.13", "-t", "linux-x86_64"]) == 2

    assert "GitLab-only project" in capsys.readouterr().err
    assert (root / "pyproject.toml").read_bytes() == PYPROJECT
    assert not (root / init.WORKFLOW).exists()
