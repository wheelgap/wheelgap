"""--lockdown / `wheelgap lockdown`: the settings that stop packages from building from source at install time.

What the settings do was checked with uv 0.13.1 and pip 26.0.1 on throwaway packages (see lockdown.py's docstring);
these tests pin what wheelgap prints for them, offline or against the fake index."""

import json
import os
import stat
import tomllib
from codecs import BOM_UTF8
from pathlib import Path

import pytest
from conftest import FAKE_INDEX
from test_cli import _assert_matches_output_schema, run

from wheelgap import fix, lockdown, pypi
from wheelgap.check import Row, Status
from wheelgap.sources import Package, Source, parse_requirements
from wheelgap.targets import build_targets

REG = 'source = { registry = "https://pypi.org/simple" }'


def _pkg(name, version, *, sdist=True, wheels=(), source=REG, deps=()):
    text = f'[[package]]\nname = "{name}"\nversion = "{version}"\n{source}\n'
    if deps:
        text += "dependencies = [" + ", ".join(f'{{ name = "{d}" }}' for d in deps) + "]\n"
    if sdist and source == REG:
        url = f"https://files.pythonhosted.org/packages/aa/{name}-{version}.tar.gz"
        text += f'sdist = {{ url = "{url}", hash = "sha256:00", size = 1 }}\n'
    if wheels:
        items = ", ".join(
            f'{{ url = "https://files.pythonhosted.org/packages/aa/{w}", hash = "sha256:00", size = 1 }}'
            for w in wheels
        )
        text += f"wheels = [{items}]\n"
    return text + "\n"


def _uv_project(tmp_path, *packages, members=None):
    head = 'version = 1\nrequires-python = ">=3.12"\n\n'
    if members:
        head += "[manifest]\nmembers = [" + ", ".join(f'"{m}"' for m in members) + "]\n\n"
    (tmp_path / "uv.lock").write_text(head + "".join(packages), encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "app"\nversion = "0"\n', encoding="utf-8", newline="\n")
    return str(tmp_path / "uv.lock")


def _app(*deps):
    return _pkg("app", "0", source='source = { editable = "." }', deps=deps)


LINUX_WIN = ["-p", "3.13", "-t", "linux-x86_64,win-amd64"]
INTO_PYPROJECT = "add these keys to the [tool.uv] table in pyproject.toml (start the table if there isn't one):\n\n"
GIT = 'source = { git = "https://github.com/example/gitdep?rev=abc#abc" }'


def _settings(out):
    """The settings block of the text output, without its indent."""
    return out.split(":\n\n", 2)[-1].split("\n\n", 1)[0].replace("  ", "")


def test_uv_lock_lists_only_what_must_build(capsys, tmp_path):
    lock = _uv_project(
        tmp_path,
        _app("sdistonly", "haswheel", "gitdep", "lib", "localwheel", "localdir"),
        _pkg("sdistonly", "1.0"),
        _pkg("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]),
        _pkg("gitdep", "0.1", source=GIT),
        # A workspace member: uv builds it under no-build, so it isn't listed.
        _pkg("lib", "0.1", source='source = { editable = "lib" }'),
        # A path source the lock records a wheel for is a wheel; a directory is built.
        _pkg(
            "localwheel",
            "1.0",
            source='source = { path = "dist/localwheel-1.0-py3-none-any.whl" }',
            wheels=["localwheel-1.0-py3-none-any.whl"],
        ),
        _pkg("localdir", "1.0", source='source = { directory = "../localdir" }'),
        members=["app", "lib"],
    )
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 0
    assert INTO_PYPROJECT + '  no-build = true\n  no-binary-package = ["gitdep", "localdir", "sdistonly"]\n' in out
    assert "  sdistonly 1.0  builds on every target → allowed below\n" in out
    assert "gitdep 0.1     built from its git source → allowed below" in out
    assert "haswheel" not in out and "localwheel" not in out and " lib " not in out
    assert "! Not complete" not in out and "wheelgap doesn't check git, path or URL dependencies" in out


def test_subcommand_and_flag_print_the_same(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    as_command = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    as_flag = run(capsys, lock, *LINUX_WIN, "--offline", "--lockdown")
    assert as_command == as_flag


def test_nothing_builds_turns_every_build_off(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("haswheel"), _pkg("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]))
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 0
    assert "No package builds from source on the 2 targets checked.\n" in out
    assert _settings(out) == "no-build = true"


def test_an_empty_lock_has_nothing_to_plan(capsys, tmp_path):
    code, out, _ = run(capsys, "lockdown", _uv_project(tmp_path), *LINUX_WIN, "--offline")
    assert code == 0
    assert out.endswith("\n\nNo packages to check.\n") and "no-build" not in out


FASTLIB = _pkg("fastlib", "2.0", wheels=["fastlib-2.0-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl"])


def test_a_package_with_a_wheel_only_somewhere_makes_the_plan_incomplete(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("fastlib"), FASTLIB)
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 1
    assert "fastlib 2.0  builds on win-amd64, a wheel elsewhere → a way out needs PyPI: run without --offline" in out
    # Listing it would make it build on Linux too, where it has a wheel: never listed.
    assert _settings(out) == "no-build = true"
    assert "! Not complete: fastlib has a wheel on some targets and builds on others." in out
    # --exit-zero still prints the plan, but passes.
    assert run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--exit-zero")[0] == 0


def test_a_build_on_one_target_and_no_file_on_another_is_both_allowed_and_missing(capsys, tmp_path):
    # Allowed for where it builds, and still named where nothing installs.
    targets = build_targets(["3.13"], ["linux-x86_64", "win-amd64"])
    pkg = Package("halfmissing", "1.0")
    rows = [Row(pkg, {targets[0]: Status.SOURCE, targets[1]: Status.MISSING})]
    plan = lockdown.plan(Source("requirements.txt", [pkg], kind="requirements", compiled=True), rows, targets)
    assert [b.name for b in plan.allowed] == ["halfmissing"]
    assert [(b.name, b.on) for b in plan.missing] == [("halfmissing", [targets[1]])]
    assert plan.complete


def test_an_ignored_package_still_counts(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    _, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--ignore", "sdistonly")
    assert 'no-binary-package = ["sdistonly"]' in out


def test_settings_go_where_uv_reads_them(capsys, tmp_path):
    """A uv.toml beside the lock wins over pyproject.toml, so the keys go there (with no table)."""
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    (tmp_path / "uv.toml").write_text("# uv settings\n", encoding="utf-8")
    _, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert "add these keys to uv.toml:\n\n  no-build = true\n" in out


@pytest.mark.parametrize("relative", [False, True])
def test_a_parent_folders_settings_file_is_named_and_flagged(capsys, monkeypatch, tmp_path, relative):
    """Also for `wheelgap lockdown uv.lock` run in the project, whose Path("uv.lock").parent has no parents."""
    (tmp_path / "uv.toml").write_text("# shared uv settings\n", encoding="utf-8")
    project = tmp_path / "app"
    project.mkdir()
    lock = _uv_project(project, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    if relative:
        monkeypatch.chdir(project)
        lock = "uv.lock"
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--json")
    data = json.loads(out)["lockdown"]
    assert (data["file"], data["table"], data["shared"]) == (str(tmp_path.resolve() / "uv.toml"), None, True)


def test_a_parent_folders_build_setting_is_refused_from_a_relative_path(capsys, monkeypatch, tmp_path):
    (tmp_path / "uv.toml").write_text("no-build = false\n", encoding="utf-8")
    project = tmp_path / "app"
    project.mkdir()
    _uv_project(project, _app())
    monkeypatch.chdir(project)
    code, _, err = run(capsys, "lockdown", "uv.lock", *LINUX_WIN, "--offline")
    assert code == 2 and "uv.toml sets no-build" in err


def test_a_source_tree_sharing_a_name_with_an_index_package_with_wheels_is_split(capsys, tmp_path):
    """uv's settings go by name: letting the git one build would take the index one's wheels away everywhere."""
    lock = _uv_project(
        tmp_path,
        _app("dup"),
        _pkg("dup", "1.0", source=GIT.replace("gitdep", "dup")),
        _pkg("dup", "2.0", wheels=["dup-2.0-py3-none-any.whl"]),
    )
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 1
    assert "built from its git source, and the index's dup has wheels" in out
    assert _settings(out) == "no-build = true"


def test_json_matches_the_schema(capsys, tmp_path):
    lock = _uv_project(
        tmp_path,
        _app("sdistonly", "fastlib", "gitdep"),
        _pkg("sdistonly", "1.0"),
        FASTLIB,
        _pkg("gitdep", "0.1", source=GIT),
    )
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--json")
    data = json.loads(out)
    _assert_matches_output_schema(data)
    assert code == 1
    assert data["lockdown"] == {
        "complete": False,
        "installer": "uv",
        "file": "pyproject.toml",
        "table": "[tool.uv]",
        "shared": False,
        "settings": 'no-build = true\nno-binary-package = ["gitdep", "sdistonly"]\n',
        "targets": ["linux-x86_64", "win-amd64"],
        "allowed": [
            {"name": "gitdep", "version": "0.1", "source": "git"},
            {"name": "sdistonly", "version": "1.0", "builds_on": ["linux-x86_64", "win-amd64"]},
        ],
        "split": [
            {
                "name": "fastlib",
                "version": "2.0",
                "builds_on": ["win-amd64"],
                "wheel_on": ["linux-x86_64"],
                "fix": None,
            }
        ],
        "unknown": [],
        "missing": [],
        "direct": [],
        "uncovered": None,
        "narrowed": False,
    }


def test_a_narrowed_selection_says_so(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    _, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--no-dev")
    assert "These cover the extras and groups this run checked." in out


def _halfwheel(monkeypatch):
    # 1.0 has a Linux wheel only; 1.1 adds Windows on ARM.
    monkeypatch.setitem(
        FAKE_INDEX,
        "halfwheel",
        {
            "1.0": ["halfwheel-1.0-cp314-cp314t-manylinux_2_17_x86_64.whl", "halfwheel-1.0.tar.gz"],
            "1.1": [
                "halfwheel-1.1-cp314-cp314t-manylinux_2_17_x86_64.whl",
                "halfwheel-1.1-cp314-cp314t-win_arm64.whl",
                "halfwheel-1.1.tar.gz",
            ],
        },
    )


def test_requirements_get_only_binary_first_and_the_way_out(capsys, fake_pypi, gap_wheels, monkeypatch, tmp_path):
    _halfwheel(monkeypatch)
    reqs = tmp_path / "requirements.txt"
    reqs.write_text(
        "halfwheel==1.0\nnowheels==0.9\n-e ./vendored\n./dist/local-1.0-py3-none-any.whl\n", encoding="utf-8"
    )
    code, out, _ = run(capsys, "lockdown", str(reqs), "-p", "3.14t", "-t", "linux-x86_64,win-arm64")
    assert code == 1
    assert "halfwheel 1.0  builds on win-arm64, a wheel elsewhere → upgrade to 1.1\n" in out
    # pip drops a --no-binary that comes before --only-binary :all:, so the order is part of the answer.
    assert (
        "add these lines to requirements.txt, in this order:\n\n  --only-binary :all:\n  --no-binary nowheels\n\n"
        in out
    )
    # The wheel on a path is no build, so only the -e line is named.
    assert "whatever --only-binary says, and what it installs in turn isn't checked here: ./vendored." in out


def test_requirements_without_their_dependencies_are_incomplete(capsys, fake_pypi, gap_wheels, tmp_path):
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("nowheels==0.9\n", encoding="utf-8")
    code, out, _ = run(capsys, "lockdown", str(reqs), "-p", "3.14t", "-t", "linux-x86_64")
    assert code == 1
    assert "! Not complete: only the requirements in the file were checked, not what they install in turn" in out


@pytest.mark.parametrize(
    "inputs,text,uv_settings,message",
    [
        (["uvproj/uv.lock", "uvproj/uv.lock"], None, None, "writes the settings for one input, not 2"),
        (
            ["pipenvproj"],
            None,
            None,
            "a pylock.toml or a requirements file, not Pipfile.lock: what its installer can be told to refuse",
        ),
        (["pixiproj"], None, None, "not pixi.lock: what its installer can be told to refuse at install time"),
        ([], "--only-binary :all:\nfixme==1.0\n", None, "it has --only-binary or --no-binary lines"),
        # Turned off explicitly, or naming only a package not in the lock: still settings the new keys would clash with.
        ([], None, "[tool.uv]\nno-build = false\n", "pyproject.toml sets no-build"),
        ([], None, '[tool.uv]\nno-binary-package = ["elsewhere"]\n', "pyproject.toml sets no-binary-package"),
    ],
)
def test_refuses_inputs_it_cant_write_settings_for(
    capsys, fixtures, fake_pypi, tmp_path, inputs, text, uv_settings, message
):
    if text is not None:
        reqs = tmp_path / "requirements.txt"
        reqs.write_text(text, encoding="utf-8")
        inputs = [str(reqs)]
    elif uv_settings is not None:
        lock = _uv_project(tmp_path, _app())
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(pyproject.read_text(encoding="utf-8") + uv_settings, encoding="utf-8")
        inputs = [lock]
    else:
        inputs = [str(fixtures / i) for i in inputs]
    code, out, err = run(capsys, "lockdown", *inputs, *LINUX_WIN)
    assert code == 2 and out == ""
    assert message in err


@pytest.mark.parametrize(
    "flag,message",
    [
        ("--markdown", "--lockdown has text and --json output, not --markdown"),
        ("--print-gap-wheel-snippet", "--lockdown and --print-gap-wheel-snippet each print their own settings"),
    ],
)
def test_refuses_other_outputs(capsys, tmp_path, flag, message):
    with pytest.raises(SystemExit) as e:
        run(capsys, "lockdown", _uv_project(tmp_path, _app()), flag, "--fix")
    assert e.value.code == 2
    assert message in capsys.readouterr().err


def test_with_deps_a_direct_requirement_still_leaves_the_plan_incomplete():
    targets = build_targets(["3.13"], ["linux-x86_64"])
    known, local = Package("known", "1.0"), Package("./vendored", None, skip="editable")
    rows = [Row(known, {targets[0]: Status.SOURCE})]
    source = Source("requirements.txt", [known, local], kind="requirements", deps_paths={})
    plan = lockdown.plan(source, rows, targets)
    assert plan.uncovered == "what the path, URL and -e requirements install in turn wasn't checked"
    assert not plan.complete


def test_an_unknown_package_makes_the_plan_incomplete():
    targets = build_targets(["3.13"], ["linux-x86_64"])
    known, lost = Package("known", "1.0"), Package("lost", "1.0")
    rows = [Row(known, {targets[0]: Status.SOURCE}), Row(lost, {targets[0]: Status.UNKNOWN})]
    plan = lockdown.plan(Source("requirements.txt", [known, lost], kind="requirements", compiled=True), rows, targets)
    assert not plan.complete
    assert plan.unknown == ["lost"]
    assert plan.settings() == ["--only-binary :all:", "--no-binary known"]


def test_with_the_settings_in_the_check_is_a_gate(capsys, tmp_path):
    """--fail-on missing passes on the packages the settings let build and fails on a new one that would build."""
    lock = _uv_project(tmp_path, _app("allowed", "newcomer"), _pkg("allowed", "1.0"), _pkg("newcomer", "1.0"))
    _, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    settings = _settings(out)
    assert settings == 'no-build = true\nno-binary-package = ["allowed", "newcomer"]'
    pyproject = tmp_path / "pyproject.toml"
    base = pyproject.read_text(encoding="utf-8") + "[tool.uv]\n"
    pyproject.write_text(base + settings + "\n", encoding="utf-8")
    assert run(capsys, lock, *LINUX_WIN, "--offline", "-q", "--fail-on", "missing")[0] == 0
    # A dependency added later that would need a build: uv refuses it, and so does the gate.
    pyproject.write_text(base + settings.replace(', "newcomer"', "") + "\n", encoding="utf-8")
    code, out, _ = run(capsys, lock, *LINUX_WIN, "--offline", "-q", "--fail-on", "missing")
    assert code == 1 and "1 will build from source, 1 can't install at all" in out
    # And --lockdown won't plan over settings that are already there.
    code, _, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 2 and "pyproject.toml sets no-build, no-binary-package" in err


def test_a_held_upgrade_names_the_packages_upgraded_with_it():
    # #687: a uv.lock gap held back by parentpkg is upgraded with it, so the way out says so, as --fix's command does.
    target = build_targets(["3.13"], ["win-arm64"])[0]
    child = Package("childpkg", "1.0")
    row = Row(child, {target: Status.SOURCE})
    source = Source("uv.lock", [child], kind="uv")
    held = fix.Cell(row, target, source, fix.UPGRADE, version="2.0", held=(("parentpkg", "childpkg==1.0"),))
    assert lockdown._fix_text([held], False) == "upgrade to 2.0 with parentpkg"
    assert lockdown._fix_text([fix.Cell(row, target, source, fix.UPGRADE, version="2.0")], False) == "upgrade to 2.0"


@pytest.mark.parametrize(
    "fmt,first,second,where",
    [
        ("env", "UV_NO_BUILD=1", "UV_NO_BINARY_PACKAGE=gitdep sdistonly", "in a CI job's environment"),
        (
            "dockerfile",
            "ENV UV_NO_BUILD=1",
            'ENV UV_NO_BINARY_PACKAGE="gitdep sdistonly"',
            "in a Dockerfile",
        ),
    ],
)
def test_the_plan_as_uv_environment_variables(capsys, tmp_path, fmt, first, second, where):
    lock = _uv_project(
        tmp_path, _app("sdistonly", "gitdep"), _pkg("sdistonly", "1.0"), _pkg("gitdep", "0.1", source=GIT)
    )
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--lockdown-format", fmt)
    assert code == 0
    assert f"To stop every other package from building, set these environment variables {where}:" in out
    assert f"  {first}\n  {second}\n" in out
    assert "no-build = true" not in out and "no-binary-package =" not in out
    assert "A package in UV_NO_BINARY_PACKAGE still builds" in out
    # The rest of the plan is the same: the env form only swaps the settings block.
    assert "sdistonly 1.0  builds on every target → allowed below" in out
    # wheelgap can't see environment variables, so it doesn't promise the --fail-on missing gate.
    assert "is the gate" not in out
    assert "wheelgap reads build settings from the project's files, not the environment" in out


def test_env_format_with_nothing_to_allow(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("haswheel"), _pkg("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]))
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--lockdown-format", "env")
    assert code == 0
    assert _settings(out) == "UV_NO_BUILD=1"
    assert "UV_NO_BINARY_PACKAGE" not in out


def test_env_format_in_json(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--lockdown-format", "dockerfile", "--json")
    data = json.loads(out)
    _assert_matches_output_schema(data)
    assert code == 0
    assert data["lockdown"]["format"] == "dockerfile"
    assert data["lockdown"]["settings"] == 'ENV UV_NO_BUILD=1\nENV UV_NO_BINARY_PACKAGE="sdistonly"\n'


@pytest.mark.parametrize("fmt", ["env", "dockerfile"])
def test_env_format_refuses_requirements(capsys, fake_pypi, tmp_path, fmt):
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("sdistonly==1.0\n", encoding="utf-8")
    code, out, err = run(capsys, "lockdown", str(reqs), *LINUX_WIN, "--lockdown-format", fmt)
    assert code == 2 and out == ""
    assert fake_pypi == []  # refused before any lookup
    assert f"--lockdown-format {fmt} writes uv's environment variables, so it takes a uv.lock, not" in err
    assert "requirements.txt" in err


def test_lockdown_format_needs_lockdown(capsys, tmp_path):
    with pytest.raises(SystemExit) as e:
        run(capsys, _uv_project(tmp_path, _app()), "--lockdown-format", "env")
    assert e.value.code == 2
    assert "--lockdown-format needs --lockdown" in capsys.readouterr().err


def test_env_format_with_a_parent_folders_settings_file(capsys, tmp_path):
    (tmp_path / "uv.toml").write_text("# shared uv settings\n", encoding="utf-8")
    project = tmp_path / "app"
    project.mkdir()
    lock = _uv_project(project, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--lockdown-format", "env")
    assert code == 0
    assert "UV_NO_BINARY_PACKAGE=sdistonly\n" in out
    # The settings-file warning is skipped, but the gate line still says the file is shared.
    assert "! uv reads this project's settings from" not in out
    assert "a parent folder's file, so they'd apply to every project under it too" in out
    assert "a later `uvx` or `uv tool install` that needs a build fails too" in out


def test_env_format_in_json_unquoted(capsys, tmp_path):
    lock = _uv_project(
        tmp_path, _app("sdistonly", "gitdep"), _pkg("sdistonly", "1.0"), _pkg("gitdep", "0.1", source=GIT)
    )
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--lockdown-format", "env", "--json")
    data = json.loads(out)
    _assert_matches_output_schema(data)
    assert code == 0
    assert data["lockdown"]["format"] == "env"
    assert data["lockdown"]["settings"] == "UV_NO_BUILD=1\nUV_NO_BINARY_PACKAGE=gitdep sdistonly\n"


def test_lockdown_notes_never_name_fix(capsys, fake_pypi, gap_wheels, tmp_path):
    """#930: lockdown turns --fix on itself, so its notes mustn't name a flag the user never passed, and "nothing on
    the gap wheel list fits" isn't printed: the plan already gives each package's way out."""
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    code, out, err = run(capsys, "lockdown", lock, *LINUX_WIN)
    assert code == 0
    assert _settings(out) == 'no-build = true\nno-binary-package = ["sdistonly"]'
    assert "--fix" not in err
    assert "gap wheel list" not in err


def test_a_split_package_without_a_gap_wheel_gets_no_list_note(capsys, fake_pypi, gap_wheels, monkeypatch, tmp_path):
    _halfwheel(monkeypatch)  # 1.0: a Linux wheel only, so it builds on win-arm64 and splits
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("halfwheel==1.0\n", encoding="utf-8")
    code, out, err = run(capsys, "lockdown", str(reqs), "-p", "3.14t", "-t", "linux-x86_64,win-arm64")
    assert code == 1
    assert gap_wheels.calls == 1  # still looked up: a gap wheel would be its way out
    assert "--fix" not in err
    assert "no wheel on the gap wheel list" not in err


def test_lockdown_json_keeps_the_gap_wheel_fix_of_an_allowed_package(
    capsys, fake_pypi, gap_wheels, monkeypatch, tmp_path
):
    """Every gap is still looked up under lockdown: --json's fix for a package the settings allow to build keeps the
    gap wheel that fills it, as it did before #930 quieted the notes."""
    monkeypatch.setitem(FAKE_INDEX, "sdistonly", {"1.0": ["sdistonly-1.0.tar.gz"]})  # no newer release to upgrade to
    gap_wheels.add("sdistonly", "1.0", "sdistonly-1.0-cp313-cp313-win_amd64.whl")
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    code, out, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--json")
    data = json.loads(out)
    (row,) = [p for p in data["packages"] if p["name"] == "sdistonly"]
    assert row["fix"]["win-amd64"]["kind"] == "gap_wheel"
    assert data["fix_summary"]["gap_wheel"] == 1
    assert "--fix" not in err


@pytest.mark.parametrize("local_uv", [False, True])
def test_write_preserves_bytes_and_prefers_uv_toml(capsys, fake_pypi, tmp_path, local_uv):
    lock = _uv_project(tmp_path, _app("sdistonly"), _pkg("sdistonly", "1.0"))
    pyproject = tmp_path / "pyproject.toml"
    uv_file = tmp_path / "uv.toml"
    # A setting in the shadowed [tool.uv] table doesn't count and must not be changed.
    original_py = pyproject.read_bytes() + b"\n[tool.uv] # configuration\ncompile-bytecode = true\n"
    if local_uv:
        original_py += b"no-build = false\n"
    pyproject.write_bytes(original_py)
    original_uv = (
        b'# uv configuration\ncompile-bytecode = false\n\n[[index]]\nname = "pypi"\nurl = "https://pypi.org/simple"\n'
    )
    if local_uv:
        uv_file.write_bytes(original_uv)
    before_lock = (tmp_path / "uv.lock").read_bytes()
    code, preview, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--json")
    assert code == 0
    assert pyproject.read_bytes() == original_py
    if local_uv:
        assert uv_file.read_bytes() == original_uv
    else:
        assert not uv_file.exists()

    code, written, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--json", "--write")
    settings = b'no-build = true\nno-binary-package = ["sdistonly"]\n'
    assert code == 0 and written == preview
    if local_uv:
        assert f"wrote no-build, no-binary-package to {uv_file}" in err
        assert uv_file.read_bytes() == settings + original_uv
        assert pyproject.read_bytes() == original_py
    else:
        assert f"wrote no-build, no-binary-package to {pyproject} ([tool.uv])" in err
        assert pyproject.read_bytes() == original_py.replace(b"compile-bytecode", settings + b"compile-bytecode")
        assert not uv_file.exists()
    assert (tmp_path / "uv.lock").read_bytes() == before_lock

    chosen = uv_file if local_uv else pyproject
    after = chosen.read_bytes()
    code, _, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--write", "--exit-zero")
    assert code == 2 and f"{chosen} sets no-build, no-binary-package" in err
    assert after == chosen.read_bytes()


@pytest.mark.parametrize(
    "layout",
    [
        b"",
        b'\n[tool . "uv"] # last line has no newline',
        b'\n[tool.uv.sources]\ndep = { path = "../dep" }\n',
        b"\n[tool]\nuv.compile-bytecode = true\n",
    ],
)
def test_write_handles_table_layouts_without_reserializing(capsys, fake_pypi, tmp_path, layout):
    lock = _uv_project(tmp_path, _app("haswheel"), _pkg("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]))
    pyproject = tmp_path / "pyproject.toml"
    # A line that only LOOKS like a table header is unsafe to edit, even with no existing explicit table.
    project = pyproject.read_bytes() + b'''description = """A string\n[tool.uv]\nnot a table"""\n'''
    original = BOM_UTF8 + (project + layout).replace(b"\n", b"\r\n")
    pyproject.write_bytes(original)
    pyproject.chmod(0o640)
    mode = stat.S_IMODE(pyproject.stat().st_mode)

    code, out, _ = run(capsys, lock, *LINUX_WIN, "--lockdown", "--write")
    assert code == 0 and f"Wrote these uv settings to {pyproject} ([tool.uv]):" in out
    after = pyproject.read_bytes()
    assert after.startswith(BOM_UTF8)
    assert b"\n" not in after.replace(b"\r\n", b"")
    expected = tomllib.loads(original.decode("utf-8-sig"))
    expected.setdefault("tool", {}).setdefault("uv", {})["no-build"] = True
    assert tomllib.loads(after.decode("utf-8-sig")) == expected
    assert stat.S_IMODE(pyproject.stat().st_mode) == mode
    assert b'description = """A string\r\n[tool.uv]\r\nnot a table"""\r\n' in after
    assert b"no-binary-package" not in after


@pytest.mark.parametrize(
    "case,expected",
    [
        ("inherited", "won't change or hide inherited uv settings"),
        ("existing", "sets no-build"),
        ("offline", "can't be used with --offline"),
        ("configured-offline", "can't be used with offline = true"),
        ("selection", "only selected extras or groups were checked"),
        ("split", "the lockdown plan is incomplete"),
        ("missing", "packages are missing on a checked target"),
        ("pip", "won't change the requirements file: the lockdown plan is incomplete"),
        ("inline", "can't safely edit this TOML layout"),
        ("no-config", "needs an existing, regular project settings file"),
        ("read-only", "won't replace a read-only settings file"),
        ("hard-link", "other hard links to it"),
        ("empty", "has no packages to plan for"),
    ],
)
def test_write_refusals_leave_files_unchanged(capsys, fake_pypi, tmp_path, case, expected):
    project = tmp_path / "app"
    project.mkdir()
    wheel = ("fastlib-2.0-cp313-cp313-manylinux_2_17_x86_64.whl",)
    lock = _uv_project(project, _app("fastlib"), _pkg("fastlib", "2.0", sdist=case != "missing", wheels=wheel))
    if case == "empty":
        lock = _uv_project(project)
    pyproject = project / "pyproject.toml"
    options = ["-p", "3.13", "-t", "linux-x86_64" if case not in ("split", "missing") else "linux-x86_64,win-amd64"]
    if case == "inherited":
        (tmp_path / "uv.toml").write_bytes(b"# shared configuration\ncompile-bytecode = true\n")
    if case == "existing":
        pyproject.write_bytes(pyproject.read_bytes() + b"\n[tool.uv]\nno-build = false\n")
    if case == "offline":
        options.append("--offline")
    if case == "configured-offline":
        pyproject.write_bytes(pyproject.read_bytes() + b"\n[tool.wheelgap]\noffline = true\n")
    if case == "selection":
        options.append("--no-dev")
    if case == "pip":
        reqs = project / "requirements.txt"
        reqs.write_bytes(b"fastlib==2.0\n")
        lock = str(reqs)
    if case == "inline":
        pyproject.write_bytes(b"tool = { uv = { compile-bytecode = true } }\n" + pyproject.read_bytes())
    if case == "no-config":
        pyproject.unlink()
    if case == "read-only":
        pyproject.chmod(0o444)
    if case == "hard-link":
        os.link(pyproject, tmp_path / "pyproject-link.toml")

    def files():
        return {file: file.read_bytes() for file in tmp_path.rglob("*") if file.is_file()}

    before = files()
    code, out, err = run(capsys, "lockdown", lock, *options, "--write", "--exit-zero", "--json")
    assert code == 2 and expected in err
    assert expected in json.loads(out)["error"]["message"]
    assert files() == before


def test_write_failed_replace_is_atomic(capsys, fake_pypi, monkeypatch, tmp_path):
    lock = _uv_project(tmp_path, _app("haswheel"), _pkg("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]))
    pyproject = tmp_path / "pyproject.toml"
    original = pyproject.read_bytes()
    paths = set(tmp_path.iterdir())
    real_replace = lockdown.os.replace

    def fail_replace(src, dst):
        if dst != pyproject:
            return real_replace(src, dst)
        assert src.parent == dst.parent
        assert src.read_bytes().endswith(b"[tool.uv]\nno-build = true\n")
        assert dst.read_bytes() == original
        raise PermissionError("test replacement failure")

    monkeypatch.setattr(lockdown.os, "replace", fail_replace)
    code, out, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--write")
    assert code == 2 and not out and "test replacement failure" in err
    assert pyproject.read_bytes() == original
    assert set(tmp_path.iterdir()) == paths


def test_write_wont_overwrite_edits_made_while_planning(capsys, fake_pypi, monkeypatch, tmp_path):
    lock = _uv_project(tmp_path, _app("haswheel"), _pkg("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]))
    pyproject = tmp_path / "pyproject.toml"
    user_edit = pyproject.read_bytes() + b"# edited while looking up packages\n"
    make_plan = lockdown.plan

    def plan_then_edit(*args):
        result = make_plan(*args)
        pyproject.write_bytes(user_edit)
        return result

    monkeypatch.setattr(lockdown, "plan", plan_then_edit)
    code, out, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--write")
    assert code == 2 and not out and "uv settings changed while planning" in err
    assert pyproject.read_bytes() == user_edit


@pytest.mark.parametrize(
    "command,flags,message",
    [
        ([], [], "--write needs --lockdown"),
        (["lockdown"], ["--lockdown-format", "env"], "--write can't be used with --lockdown-format"),
        (["lockdown"], ["--suggest-targets", "."], "--write can't be used with --suggest-targets"),
        (
            ["lockdown", "requirements.txt"],
            ["--lockdown-format", "env"],
            "--write can't be used with --lockdown-format",
        ),
    ],
)
def test_write_refuses_incompatible_cli_modes(capsys, tmp_path, command, flags, message):
    lock = _uv_project(tmp_path, _app())
    if "requirements.txt" in command:
        reqs = tmp_path / "requirements.txt"
        reqs.write_bytes(b"fastlib==2.0.0\n")
        command = [command[0]]
        lock = str(reqs)
    with pytest.raises(SystemExit) as error:
        run(capsys, *command, lock, "--write", *flags)
    assert error.value.code == 2 and message in capsys.readouterr().err


# pip: --write puts the lines in the requirements file pip reads, or in the .in source of a generated one.
# fastlib has a Linux wheel and an sdist, so on win-amd64 it builds and is listed; purewheel is a wheel everywhere.
PIP_TARGET = ["-p", "3.13", "-t", "win-amd64"]
PIP_LINES = b"--only-binary :all:\n--no-binary fastlib\n"
HASH = " \\\n    --hash=sha256:"


@pytest.fixture
def deps_metadata(monkeypatch):
    """--deps reads each wheel's metadata for what it requires: these packages require nothing, so a hand-written
    file's plan is complete with --deps."""
    monkeypatch.setattr(pypi, "fetch_text", lambda url, *args, **kwargs: "Metadata-Version: 2.1\nName: x\n")


def _pip_reads(path):
    """What pip makes of each requirement in the file, through wheelgap's reading of pip's FormatControl."""
    return {
        p.name: "source only" if p.no_binary else "wheel only" if p.only_binary else "either"
        for p in parse_requirements(path).packages
    }


def _compiled(header, packages=("fastlib==2.0.0", "purewheel==3.1")):
    """A generated requirements file: the header, then each pin with a --hash, as pip-compile --generate-hashes
    writes them."""
    return header + "".join(f"{p}{HASH}{'0' * 64}\n" for p in packages)


PIP_COMPILE = (
    "#\n# This file is autogenerated by pip-compile with Python 3.13\n# by the following command:\n#\n#    {}\n#\n"
)
UV_COMPILE = "# This file was autogenerated by uv via the following command:\n#    {}\n"


@pytest.mark.parametrize(
    "original,expected",
    [
        (b"fastlib==2.0.0\npurewheel==3.1\n", PIP_LINES + b"fastlib==2.0.0\npurewheel==3.1\n"),
        # After the leading comment block, which ends at the first line that isn't a comment.
        (
            b"# Production pins\n  # (see README)\n\n# fastlib\nfastlib==2.0.0  # fast\npurewheel==3.1\n",
            b"# Production pins\n  # (see README)\n"
            + PIP_LINES
            + b"\n# fastlib\nfastlib==2.0.0  # fast\npurewheel==3.1\n",
        ),
        # A BOM, CRLF line endings and no final newline stay as they were.
        (
            BOM_UTF8 + b"# pins\r\nfastlib==2.0.0\r\npurewheel==3.1",
            BOM_UTF8 + b"# pins\r\n" + PIP_LINES.replace(b"\n", b"\r\n") + b"fastlib==2.0.0\r\npurewheel==3.1",
        ),
    ],
)
def test_write_requirements_keeps_bytes_and_pip_order(capsys, fake_pypi, deps_metadata, tmp_path, original, expected):
    reqs = tmp_path / "requirements.txt"
    reqs.write_bytes(original)
    reqs.chmod(0o640)
    mode = stat.S_IMODE(reqs.stat().st_mode)
    assert _pip_reads(reqs) == {"fastlib": "either", "purewheel": "either"}
    code, preview, _ = run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--deps", "--json")
    assert code == 0 and reqs.read_bytes() == original

    code, written, err = run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--deps", "--json", "--write")
    assert code == 0 and written == preview  # the JSON plan is unchanged
    assert f"wheelgap: wrote --only-binary :all:, --no-binary fastlib to {reqs}\n" in err
    assert reqs.read_bytes() == expected
    assert stat.S_IMODE(reqs.stat().st_mode) == mode
    # pip reads them in order: fastlib may build, everything else only installs a wheel.
    assert _pip_reads(reqs) == {"fastlib": "source only", "purewheel": "wheel only"}
    code, out, _ = run(capsys, str(reqs), *PIP_TARGET, "--json")
    results = {p["name"]: p["results"]["win-amd64"] for p in json.loads(out)["packages"]}
    assert results == {"fastlib": "source", "purewheel": "wheel"}

    # Written once: the lines are now settings lockdown won't plan over.
    code, _, err = run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--deps", "--write")
    assert code == 2 and "it has --only-binary or --no-binary lines" in err
    assert reqs.read_bytes() == expected


def test_write_requirements_text_output_names_the_file(capsys, fake_pypi, deps_metadata, tmp_path):
    reqs = tmp_path / "requirements.txt"
    reqs.write_bytes(b"fastlib==2.0.0\n")
    code, out, _ = run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--deps", "--write")
    assert code == 0
    assert f"Wrote these lines to {reqs}, in this order:\n\n  --only-binary :all:\n  --no-binary fastlib\n\n" in out


def test_write_requirements_covers_the_files_it_includes(capsys, fake_pypi, deps_metadata, tmp_path):
    """pip applies the lines to the whole install, so they count for what -r and -c files bring in too: the plan read
    them all, and only the file named is changed."""
    reqs = tmp_path / "requirements.txt"
    reqs.write_bytes(b"-r base.txt\n-c constraints.txt\nfastlib==2.0.0\n")
    (tmp_path / "base.txt").write_bytes(b"purewheel\n")
    (tmp_path / "constraints.txt").write_bytes(b"purewheel==3.1\n")
    code, out, _ = run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--deps", "--write")
    assert code == 0
    assert reqs.read_bytes() == PIP_LINES + b"-r base.txt\n-c constraints.txt\nfastlib==2.0.0\n"
    assert (tmp_path / "base.txt").read_bytes() == b"purewheel\n"
    assert _pip_reads(reqs) == {"fastlib": "source only", "purewheel": "wheel only"}


RESOLVES = (
    "pip-compile resolves under these lines too, so regenerate on one of the checked targets (or in CI on one): "
    "elsewhere it can fail, or pick other pins where a pin has no wheel"
)
# pip-tools before 7.5.0 writes the --no-binary lines first, and the header doesn't say which version wrote it.
NEEDS_7_5 = (
    "regenerate requirements.txt to apply them with pip-tools 7.5.0 or later (check `pip-compile --version`): older "
    "versions write the --no-binary lines before --only-binary :all:, which pip reads as refusing those packages. "
    + RESOLVES
)


@pytest.mark.parametrize(
    "header,warning,note",
    [
        (PIP_COMPILE.format("pip-compile --generate-hashes requirements.in"), True, NEEDS_7_5),
        (PIP_COMPILE.format("pip-compile --generate-hashes"), True, NEEDS_7_5),
        (
            PIP_COMPILE.format("pip-compile --no-emit-options --output-file=requirements.txt requirements.in"),
            True,
            "regenerate requirements.txt to apply them: pip-compile leaves them out while its command has "
            "--no-emit-options",
        ),
    ],
)
def test_write_generated_requirements_goes_to_the_in_source(capsys, fake_pypi, tmp_path, header, warning, note):
    reqs = tmp_path / "requirements.txt"
    compiled = _compiled(header).encode()
    reqs.write_bytes(compiled)
    source = tmp_path / "requirements.in"
    source.write_bytes(b"# what the app needs\nfastlib\npurewheel\n")
    code, preview, _ = run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--json")
    assert code == 0
    code, written, err = run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--json", "--write")
    assert code == 0 and written == preview
    assert (
        f"wheelgap: wrote --only-binary :all:, --no-binary fastlib to {source} (the source requirements.txt is "
        "compiled from)\n"
    ) in err
    assert f"wheelgap: {'warning' if warning else 'note'}: {note}\n" in err
    assert reqs.read_bytes() == compiled  # a regenerate would drop lines added here
    assert source.read_bytes() == b"# what the app needs\n" + PIP_LINES + b"fastlib\npurewheel\n"
    assert _pip_reads(source) == {"fastlib": "source only", "purewheel": "wheel only"}

    # The text output says the same.
    source.write_bytes(b"fastlib\npurewheel\n")
    code, out, _ = run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--write")
    assert code == 0
    assert f"Wrote these lines to {source}, the source requirements.txt is compiled from, in this order:" in out
    assert f"R{note[1:]}.\n" in out
    assert ("! Regenerate" in out) is warning


def test_write_generated_requirements_without_exemptions_notes_only_where_to_regenerate(capsys, fake_pypi, tmp_path):
    """With nothing to let build there's no --no-binary line for an old pip-compile to put first: the note says only
    that pip-compile resolves under the lines."""
    reqs = tmp_path / "requirements.txt"
    reqs.write_bytes(_compiled(PIP_COMPILE.format("pip-compile requirements.in"), ("purewheel==3.1",)).encode())
    source = tmp_path / "requirements.in"
    source.write_bytes(b"purewheel\n")
    code, _, err = run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--json", "--write")
    assert code == 0
    assert (
        f"wheelgap: note: regenerate requirements.txt to apply them: pip-compile copies them into it. {RESOLVES}\n"
        in err
    )
    assert "7.5.0" not in err
    assert source.read_bytes() == b"--only-binary :all:\npurewheel\n"


@pytest.mark.parametrize("case", ["read-only", "hard-link"])
def test_write_to_the_in_source_leaves_the_generated_file_alone(capsys, fake_pypi, tmp_path, case):
    """Only the .in is replaced, so a read-only or hard-linked generated file doesn't stop the write."""
    reqs = tmp_path / "requirements.txt"
    compiled = _compiled(PIP_COMPILE.format("pip-compile requirements.in")).encode()
    reqs.write_bytes(compiled)
    source = tmp_path / "requirements.in"
    source.write_bytes(b"fastlib\npurewheel\n")
    if case == "read-only":
        reqs.chmod(0o444)
    else:
        os.link(reqs, tmp_path / "requirements-link.txt")
    code, out, err = run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--write")
    assert code == 0, err
    assert source.read_bytes() == PIP_LINES + b"fastlib\npurewheel\n"
    assert reqs.read_bytes() == compiled


def test_write_pip_compile_round_trip_keeps_pip_order(capsys, fake_pypi, tmp_path):
    """What pip-compile 7.7.0 wrote after the lines went into requirements.in (--only-binary :all: first): the
    regenerated file reads as the plan, and lockdown sees settings in it."""
    (tmp_path / "requirements.in").write_bytes(b"fastlib\npurewheel\n")
    reqs = tmp_path / "requirements.txt"
    header = PIP_COMPILE.format("pip-compile --generate-hashes requirements.in")
    reqs.write_bytes(_compiled(header).encode())
    assert run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--write")[0] == 0
    reqs.write_bytes(_compiled(header + PIP_LINES.decode() + "\n").encode())
    assert _pip_reads(reqs) == {"fastlib": "source only", "purewheel": "wheel only"}


@pytest.mark.parametrize(
    "case,expected",
    [
        ("existing", "it has --only-binary or --no-binary lines"),
        ("none", "won't add build settings beside existing ones (--no-binary :none:)"),
        ("abbreviated", "won't add build settings beside existing ones (--only-b :none:)"),
        ("prefer", "won't add build settings beside --prefer-binary"),
        ("prefer-included", "won't add build settings beside --prefer-binary (constraints.txt:1)"),
        ("incomplete", "won't change the requirements file: the lockdown plan is incomplete"),
        ("split", "won't change the requirements file: the lockdown plan is incomplete"),
        ("missing", "won't change the requirements file: packages are missing on a checked target"),
        ("offline", "can't be used with --offline"),
        ("symlink", "needs an existing, regular project requirements file"),
        ("read-only", "won't replace a read-only requirements file"),
        ("hard-link", "won't replace a requirements file with other hard links to it"),
        ("hashed-no-in", "looks generated (it pins every requirement with --hash or has `# via` lines) but doesn't"),
        ("via-no-in", "looks generated (it pins every requirement with --hash or has `# via` lines) but doesn't"),
        # With a .in beside it, still refused: a uv pip compile --no-header file would break pip on a regenerate.
        ("headerless", "doesn't say by what, and a uv pip compile regenerate would drop these lines"),
        (
            "headerless-pip-compile",
            "if pip-compile makes it, add the lines lockdown prints without --write to its .in and regenerate with "
            "pip-tools 7.5.0 or later",
        ),
        ("headerless-via", "install with uv pip install, which reads them in either order, or move to a uv.lock"),
        ("pip-compile-no-in", "is generated by pip-compile, so regenerating it would drop lines added to it"),
        ("other-input", "is generated by pip-compile from something other than requirements.in"),
        ("uv-compile", "is generated by uv pip compile, which on a regenerate drops these lines (without"),
        (
            "uv-compile-emit",
            "add the lines lockdown prints without --write to requirements.in yourself and install with uv pip install",
        ),
        ("stale-in", "doesn't have newpkg from requirements.in: regenerate it"),
        ("in-has-options", "requirements.in: --write won't add build settings beside existing ones (--prefer-binary)"),
        ("in-includes-options", "beside existing ones in the files it includes"),
        ("in-symlink", "needs an existing, regular project requirements file"),
        ("in-read-only", "won't replace a read-only requirements file"),
    ],
)
def test_write_requirements_refusals_leave_files_unchanged(
    capsys, fake_pypi, deps_metadata, monkeypatch, tmp_path, case, expected
):
    project = tmp_path / "app"
    project.mkdir()
    reqs = project / "requirements.txt"
    source = project / "requirements.in"
    text = "fastlib==2.0.0\npurewheel==3.1\n"
    options = [*PIP_TARGET, "--deps"]
    header = PIP_COMPILE.format("pip-compile --generate-hashes requirements.in")
    if case == "existing":
        text = "--only-binary :all:\n" + text
    if case == "none":
        text = "--no-binary :none:\n" + text
    if case == "abbreviated":
        text = "--only-b :none:\n" + text
    if case == "prefer":
        text = "--prefer-binary\n" + text
    if case == "prefer-included":
        text = "-c constraints.txt\n" + text
        (project / "constraints.txt").write_bytes(b"--prefer-binary\n")
    if case == "incomplete":
        options.remove("--deps")
    if case == "split":
        options = ["-p", "3.13", "-t", "linux-x86_64,win-amd64", "--deps"]
    if case == "missing":
        options = ["-p", "3.13", "-t", "win-amd64", "--deps"]
        text = "cp314only==1.0\n"
    if case == "offline":
        options.append("--offline")
    if case in ("hashed-no-in", "in-has-options", "in-includes-options", "in-symlink", "in-read-only", "stale-in"):
        text = _compiled("# pinned\n" if case == "hashed-no-in" else header)
    if case in ("headerless", "headerless-pip-compile"):
        text = _compiled("")
    if case in ("via-no-in", "headerless-via"):
        text = "fastlib==2.0.0\n    # via -r requirements.in\npurewheel==3.1\n    # via -r requirements.in\n"
    if case == "pip-compile-no-in":
        text = _compiled(header)
    if case == "other-input":
        text = _compiled(PIP_COMPILE.format("pip-compile --output-file=requirements.txt pyproject.toml"))
    if case == "uv-compile":
        text = _compiled(UV_COMPILE.format("uv pip compile requirements.in -o requirements.txt --generate-hashes"))
    if case == "uv-compile-emit":
        text = _compiled(UV_COMPILE.format("uv pip compile requirements.in -o requirements.txt --emit-build-options"))
    reqs.write_bytes(text.encode())
    if case.startswith(("in-", "uv-compile", "headerless")) or case in ("stale-in", "other-input"):
        source.write_bytes(b"fastlib\npurewheel\n" + (b"newpkg\n" if case == "stale-in" else b""))
    if case == "in-has-options":
        source.write_bytes(b"--prefer-binary\nfastlib\npurewheel\n")
    if case == "in-includes-options":
        source.write_bytes(b"-r base.in\npurewheel\n")
        (project / "base.in").write_bytes(b"--no-binary :none:\n--prefer-binary\nfastlib\n")
    if case == "symlink":
        target = project / "pins.txt"
        reqs.rename(target)
        try:
            reqs.symlink_to(target.name)
        except OSError:
            pytest.skip("can't make symlinks here")
    if case == "in-symlink":
        target = project / "pins.in"
        source.rename(target)
        try:
            source.symlink_to(target.name)
        except OSError:
            pytest.skip("can't make symlinks here")
    if case == "read-only":
        reqs.chmod(0o444)
    if case == "in-read-only":
        source.chmod(0o444)
    if case == "hard-link":
        os.link(reqs, tmp_path / "requirements-link.txt")

    def files():
        return {file: file.read_bytes() for file in tmp_path.rglob("*") if file.is_file()}

    before = files()
    code, out, err = run(capsys, "lockdown", str(reqs), *options, "--write", "--exit-zero", "--json")
    assert code == 2 and expected in err
    assert expected in json.loads(out)["error"]["message"]
    assert files() == before


def test_write_requirements_wont_overwrite_edits_made_while_planning(capsys, fake_pypi, monkeypatch, tmp_path):
    """The generated file counts too when the lines go to its .in: a regenerate while planning stops the write."""
    reqs = tmp_path / "requirements.txt"
    reqs.write_bytes(_compiled(PIP_COMPILE.format("pip-compile requirements.in")).encode())
    source = tmp_path / "requirements.in"
    source.write_bytes(b"fastlib\npurewheel\n")
    regenerated = _compiled(PIP_COMPILE.format("pip-compile requirements.in"), ("fastlib==2.0.0",)).encode()
    make_plan = lockdown.plan

    def plan_then_edit(*args):
        result = make_plan(*args)
        reqs.write_bytes(regenerated)
        return result

    monkeypatch.setattr(lockdown, "plan", plan_then_edit)
    code, out, err = run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--write")
    assert code == 2 and not out and "requirements changed while planning" in err
    assert source.read_bytes() == b"fastlib\npurewheel\n"
    assert reqs.read_bytes() == regenerated


def test_write_requirements_checks_what_pip_reads_before_replacing(
    capsys, fake_pypi, deps_metadata, monkeypatch, tmp_path
):
    """The written file is read back as pip reads it before it replaces the original: if that isn't the plan, the
    original stays and nothing is left behind."""
    reqs = tmp_path / "requirements.txt"
    reqs.write_bytes(b"fastlib==2.0.0\npurewheel==3.1\n")
    paths = set(tmp_path.iterdir())
    real_edit = lockdown._edited_requirements
    monkeypatch.setattr(
        lockdown, "_edited_requirements", lambda target, settings: real_edit(target, list(reversed(settings)))
    )
    code, out, err = run(capsys, "lockdown", str(reqs), *PIP_TARGET, "--deps", "--write")
    assert code == 2 and not out and "--write can't safely edit this requirements file" in err
    assert reqs.read_bytes() == b"fastlib==2.0.0\npurewheel==3.1\n"
    assert set(tmp_path.iterdir()) == paths


# The GitHub Action's lockdown input (#922): `lockdown_gate` in the check's --json, asked for through
# lockdown.ACTION_VARIABLE, and each side's build settings in `wheelgap diff --json`.
LINUX_MUSL = ["-p", "3.13", "-t", "linux-x86_64,musl-aarch64"]
HALF = "half-1.0-cp313-cp313-manylinux_2_17_x86_64.whl"


def _gate(capsys, monkeypatch, *argv):
    monkeypatch.setenv(lockdown.ACTION_VARIABLE, "1")
    code, out, _ = run(capsys, *argv, "--fail-on", "missing", "--json", "--offline")
    return code, json.loads(out).get("lockdown_gate")


def test_the_gate_is_asked_for_only_by_the_action(capsys, tmp_path):
    lock = _uv_project(tmp_path, _app("native"), _pkg("native", "1.0"))
    _, out, _ = run(capsys, lock, *LINUX_MUSL, "--json", "--offline")
    assert "lockdown_gate" not in json.loads(out)


def test_the_gate_without_build_settings_asks_for_the_plan(capsys, monkeypatch, tmp_path):
    lock = _uv_project(tmp_path, _app("native"), _pkg("native", "1.0"))
    code, gate = _gate(capsys, monkeypatch, lock, *LINUX_MUSL)
    assert code == 0 and gate == {"settings": None}


@pytest.mark.parametrize(
    ("inputs", "why"),
    [
        # lockdown plans a pdm.lock, but its settings are in pyproject.toml, which the gate doesn't apply
        (["pdmproj"], "run wheelgap lockdown on it for the plan"),
        (["uvproj/uv.lock", "uvproj/uv.lock"], "--lockdown"),
    ],
)
def test_the_gate_refuses_what_lockdown_cant_plan_for(capsys, fixtures, monkeypatch, inputs, why):
    _, gate = _gate(capsys, monkeypatch, *[str(fixtures / i) for i in inputs], *LINUX_MUSL)
    assert set(gate) == {"refused"} and why in gate["refused"]


def test_the_gate_refuses_a_poetry_lock_or_pylock_whose_settings_it_cant_see(capsys, fixtures, monkeypatch, tmp_path):
    # --lockdown plans for a poetry.lock, and the check applies its poetry.toml, but the Action's input doesn't plan
    # the allow lines for it yet, so it refuses it.
    lock = _poetry_project(tmp_path, _poetry_package("native", "1.0", ["native-1.0.tar.gz"]))
    _, gate = _gate(capsys, monkeypatch, lock, *LINUX_MUSL)
    assert set(gate) == {"refused"} and "takes a project's uv.lock or a requirements file" in gate["refused"]
    # pylock.toml too: its settings go on the install command.
    _, gate = _gate(capsys, monkeypatch, str(fixtures / "pylockproj"), *LINUX_MUSL)
    assert set(gate) == {"refused"} and "takes a project's uv.lock or a requirements file" in gate["refused"]


def test_the_gate_names_each_refused_build_and_the_line_that_allows_it(capsys, monkeypatch, tmp_path):
    lock = _uv_project(
        tmp_path,
        _app("native", "half", "nofiles", "wheelonly"),
        _pkg("native", "1.0"),
        _pkg("half", "1.0", wheels=[HALF]),
        _pkg("nofiles", "1.0", sdist=False),
        _pkg("wheelonly", "2.0", sdist=False, wheels=["wheelonly-2.0-py3-none-any.whl"]),
    )
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text() + '\n[tool.uv]\nno-build = true\nno-binary-package = ["Zed_Pkg", "other"]\n',
        encoding="utf-8",
    )
    code, gate = _gate(capsys, monkeypatch, lock, *LINUX_MUSL)
    assert code == 1
    assert gate["settings"] == {"installer": "uv", "file": "pyproject.toml", "table": "[tool.uv]", "no_build": True}
    by_name = {b["name"]: b for b in gate["blocked"]}
    assert sorted(by_name) == ["half", "native"]
    assert by_name["native"]["builds_on"] == ["linux-x86_64", "musl-aarch64"] and by_name["native"]["allowed_exactly"]
    # A wheel on linux-x86_64: listing it would make it build there too, so it isn't allowed, and --fix had no say.
    assert by_name["half"]["builds_on"] == ["musl-aarch64"] and by_name["half"]["wheel_on"] == ["linux-x86_64"]
    assert not by_name["half"]["allowed_exactly"] and by_name["half"]["fix"] is None
    # No sdist and no wheel: missing with or without the settings, so no line lets it through.
    assert gate["missing"] == [{"name": "nofiles", "version": "1.0", "on": ["linux-x86_64", "musl-aarch64"]}]
    # The names already listed stay, as written and in their order.
    assert gate["allow"] == ['no-binary-package = ["Zed_Pkg", "other", "native"]']
    assert gate["unknown"] == []


def test_the_gate_passes_when_the_settings_allow_every_build(capsys, monkeypatch, tmp_path):
    lock = _uv_project(tmp_path, _app("native"), _pkg("native", "1.0"))
    with open(tmp_path / "pyproject.toml", "a", encoding="utf-8") as f:
        f.write('\n[tool.uv]\nno-build = true\nno-binary-package = ["native"]\n')
    code, gate = _gate(capsys, monkeypatch, lock, *LINUX_MUSL)
    assert code == 0
    assert gate["blocked"] == gate["missing"] == [] and gate["allow"] == []


@pytest.mark.parametrize(
    "settings, named",
    [
        # no-build-package names it: no-binary-package wouldn't let it build (uv's BuildOptions), so no line.
        ('no-build-package = ["native"]\n', True),
        # no-binary set at all: uv ignores no-binary-package then.
        ("no-build = true\nno-binary = false\n", False),
    ],
)
def test_the_gate_writes_no_line_that_wouldnt_allow_the_build(capsys, monkeypatch, tmp_path, settings, named):
    lock = _uv_project(tmp_path, _app("native"), _pkg("native", "1.0"))
    with open(tmp_path / "pyproject.toml", "a", encoding="utf-8") as f:
        f.write("\n[tool.uv]\n" + settings)
    code, gate = _gate(capsys, monkeypatch, lock, *LINUX_MUSL)
    assert code == 1 and gate["settings"]["no_build"] is False and gate["allow"] is None
    assert [(b["name"], b["allowed_exactly"], b["named"]) for b in gate["blocked"]] == [("native", False, named)]


def test_the_gate_for_requirements_adds_no_binary_lines(capsys, monkeypatch, fake_pypi, tmp_path):
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("--only-binary :all:\nnowheels==0.9\n", encoding="utf-8")
    monkeypatch.setenv(lockdown.ACTION_VARIABLE, "1")
    code, out, _ = run(capsys, str(reqs), "-p", "3.13", "-t", "linux-x86_64", "--fail-on", "missing", "--json")
    gate = json.loads(out)["lockdown_gate"]
    assert code == 1
    assert gate["settings"] == {"installer": "pip", "file": "requirements.txt", "table": None, "no_build": True}
    assert [b["name"] for b in gate["blocked"]] == ["nowheels"] and gate["allow"] == ["--no-binary nowheels"]


def test_the_gate_leaves_out_advisory_and_ignored_targets(capsys, monkeypatch, tmp_path):
    lock = _uv_project(tmp_path, _app("native", "other"), _pkg("native", "1.0"), _pkg("other", "1.0"))
    with open(tmp_path / "pyproject.toml", "a", encoding="utf-8") as f:
        f.write("\n[tool.uv]\nno-build = true\n")
    code, gate = _gate(capsys, monkeypatch, lock, *LINUX_MUSL, "--advisory", "musl-aarch64", "--ignore", "other")
    assert code == 1
    assert [(b["name"], b["builds_on"]) for b in gate["blocked"]] == [("native", ["linux-x86_64"])]


def test_settings_in_force_compare_what_uv_and_pip_apply(tmp_path):
    _uv_project(tmp_path, _app())
    lock = tmp_path / "uv.lock"
    pyproject = tmp_path / "pyproject.toml"
    base = pyproject.read_text()
    assert lockdown.settings_in_force(lock) == {
        "installer": "uv",
        "no-build": None,
        "no-binary": None,
        "no-build-package": [],
        "no-binary-package": [],
    }
    pyproject.write_text(base + '\n[tool.uv]\nno-build = true\nno-binary-package = ["B_x", "a"]\n', encoding="utf-8")
    on = lockdown.settings_in_force(lock)
    assert on["no-build"] is True and on["no-binary-package"] == ["a", "b-x"]
    # Another key, or another spelling of the same names, isn't a change to the build settings.
    pyproject.write_text(
        base + '\n[tool.uv]\nno-build = true\nno-binary-package = ["a", "b.x"]\nprerelease = "allow"\n',
        encoding="utf-8",
    )
    assert lockdown.settings_in_force(lock) == on
    reqs = tmp_path / "requirements.txt"
    reqs.write_text("--only-binary :all:\n--no-binary nowheels\nnowheels==0.9\n", encoding="utf-8")
    assert lockdown.settings_in_force(reqs) == {
        "installer": "pip",
        "only-binary": [":all:"],
        "no-binary": ["nowheels"],
    }
    (tmp_path / "poetry.lock").write_text("", encoding="utf-8")
    assert lockdown.settings_in_force(tmp_path / "poetry.lock") is None
    pyproject.write_text(base + "\n[tool.uv]\nno-build = 1\n", encoding="utf-8")
    assert lockdown.settings_in_force(lock) is None  # unreadable: never the same as the other side


def test_diff_reports_each_sides_build_settings_only_for_the_action(capsys, monkeypatch, tmp_path):
    from wheelgap.diff import main as diff_main

    sides = []
    for name, settings in (("old", ""), ("new", "\n[tool.uv]\nno-build = true\n")):
        folder = tmp_path / name
        folder.mkdir()
        sides.append(_uv_project(folder, _app()))
        with open(folder / "pyproject.toml", "a", encoding="utf-8") as f:
            f.write(settings)
    diff_main([*sides, *LINUX_MUSL, "--json"])
    assert "build_settings" not in json.loads(capsys.readouterr().out)
    monkeypatch.setenv(lockdown.ACTION_VARIABLE, "1")
    diff_main([*sides, *LINUX_MUSL, "--json"])
    found = json.loads(capsys.readouterr().out)["build_settings"]
    assert found["old"]["no-build"] is None and found["new"]["no-build"] is True


def _poetry_package(name, version, files=(), source=None):
    text = f'[[package]]\nname = "{name}"\nversion = "{version}"\ndescription = ""\noptional = false\n'
    text += 'python-versions = ">=3.9"\ngroups = ["main"]\n'
    text += "files = [" + ", ".join(f'{{file = "{f}", hash = "sha256:00"}}' for f in files) + "]\n"
    if source:
        text += f"\n[package.source]\n{source}\n"
    return text + "\n"


def _poetry_project(tmp_path, *packages, poetry_toml=None):
    (tmp_path / "poetry.lock").write_text(
        '[metadata]\nlock-version = "2.1"\npython-versions = ">=3.9"\ncontent-hash = "00"\n\n' + "".join(packages),
        encoding="utf-8",
    )
    if poetry_toml is not None:
        (tmp_path / "poetry.toml").write_text(poetry_toml, encoding="utf-8")
    return str(tmp_path / "poetry.lock")


POETRY_LOCK = (
    _poetry_package("SdistOnly", "1.0", ["SdistOnly-1.0.tar.gz"]),
    _poetry_package("haswheel", "2.0", ["haswheel-2.0-py3-none-any.whl", "haswheel-2.0.tar.gz"]),
    _poetry_package("localdir", "0.1", source='type = "directory"\nurl = "../localdir"'),
    _poetry_package("gitdep", "0.1", source='type = "git"\nurl = "https://github.com/example/gitdep"'),
    _poetry_package(
        "urlwheel", "1.0", source='type = "url"\nurl = "https://example.com/urlwheel-1.0-py3-none-any.whl"'
    ),
)
INTO_POETRY_TOML = (
    "add these keys to the [installer] table in poetry.toml beside the lock (start the table if there isn't one; "
)


def test_poetry_lock_gets_poetry_toml_keys(capsys, tmp_path):
    # Poetry 2.5.2 skips an sdist under only-binary = [":all:"] unless no-binary names the package (2.2.0 on), and
    # builds directory, git, file and url packages whatever they say.
    lock = _poetry_project(tmp_path, *POETRY_LOCK)
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 0
    assert INTO_POETRY_TOML + "Poetry 2.2.0 or later):\n\n" in out
    # Poetry compares the list's names as written against canonical ones, so they're written canonical.
    assert _settings(out) == 'only-binary = [":all:"]\nno-binary = ["sdistonly"]'
    assert "  SdistOnly 1.0  builds on every target → allowed below\n" in out
    assert "haswheel" not in out and "urlwheel" not in out
    assert (
        "Poetry builds a git, path or URL dependency whatever these keys say, so it isn't listed: localdir, gitdep."
        in out
    )
    assert "Poetry 2.0 and 2.1 let only-binary's :all: win over a name in no-binary" in out
    assert "POETRY_INSTALLER_ONLY_BINARY and POETRY_INSTALLER_NO_BINARY, where they're set" in out
    assert "with its global settings, not poetry.toml's" in out
    assert "Once they're in poetry.toml, `wheelgap --fail-on missing`" in out and "is the gate" in out
    assert "wheelgap reads poetry.toml only, not POETRY_INSTALLER_ONLY_BINARY" in out


def test_poetry_lock_package_from_another_index_with_no_files_is_unknown(capsys, tmp_path):
    # A source that gave Poetry no hashes leaves `files = []`, so the package isn't looked up. It still comes from an
    # index, so only-binary covers it: it isn't one Poetry builds whatever the keys say, and whether it builds is
    # unknown.
    private = _poetry_package(
        "corp-internal", "1.0", source='type = "legacy"\nurl = "https://pypi.corp.example/simple"\nreference = "corp"'
    )
    lock = _poetry_project(tmp_path, POETRY_LOCK[1], private)
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 1
    assert "! Not complete: couldn't look up corp-internal, so wheelgap can't say whether it builds." in out
    assert "whatever these keys say" not in out
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--json")
    plan = json.loads(out)["lockdown"]
    assert (plan["unknown"], plan["direct"]) == (["corp-internal"], [])


def test_poetry_lock_with_nothing_to_build(capsys, tmp_path):
    lock = _poetry_project(tmp_path, POETRY_LOCK[1])
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 0 and _settings(out) == 'only-binary = [":all:"]'
    assert INTO_POETRY_TOML + "Poetry 2.0.0 or later):" in out
    assert "Poetry 1.x has no only-binary." in out and "2.0 and 2.1" not in out


def test_poetry_lock_json(capsys, tmp_path):
    lock = _poetry_project(tmp_path, *POETRY_LOCK)
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--json")
    data = json.loads(out)
    _assert_matches_output_schema(data)
    plan = data["lockdown"]
    assert code == 0 and (plan["installer"], plan["file"], plan["table"]) == ("poetry", "poetry.toml", "[installer]")
    assert plan["settings"] == 'only-binary = [":all:"]\nno-binary = ["sdistonly"]\n' and "command" not in plan
    assert plan["direct"] == [{"name": "localdir", "source": "directory"}, {"name": "gitdep", "source": "git"}]
    assert plan["narrowed"] is False
    # A group selection checks only some of the lock, and the plan says so.
    (tmp_path / "pyproject.toml").write_text("[tool.poetry.group.dev.dependencies]\n", encoding="utf-8")
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--json", "--no-dev")
    assert code == 0 and json.loads(out)["lockdown"]["narrowed"] is True


@pytest.mark.parametrize(
    "poetry_toml,message",
    [
        ('[installer]\nno-binary = ["x"]\n', "poetry.toml sets installer.no-binary"),
        ("[installer]\nonly-binary = false\n", "poetry.toml sets installer.only-binary"),
        ("not toml [", "poetry.toml: can't read it for its installer settings"),
    ],
)
def test_poetry_lock_with_binary_settings_is_refused(capsys, tmp_path, poetry_toml, message):
    # Settings already in poetry.toml change what the check sees, so --lockdown plans only without them.
    lock = _poetry_project(tmp_path, *POETRY_LOCK, poetry_toml=poetry_toml)
    code, out, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 2 and out == "" and message in err


def _poetry_gate(capsys, lock):
    code, out, err = run(capsys, lock, *LINUX_WIN, "--offline", "--fail-on", "missing", "--json")
    statuses = {}
    for row in json.loads(out)["packages"]:
        statuses[row["name"]] = sorted(set(row["results"].values()))
    return code, statuses, err


SDIST_ONLY_AND_WHEEL = (
    POETRY_LOCK[0],
    POETRY_LOCK[1],
    _poetry_package("Other_Sdist", "1.0", ["Other_Sdist-1.0.tar.gz"]),
)


@pytest.mark.parametrize(
    "poetry_toml,code,statuses",
    [
        # No poetry.toml: both sdist-only packages build, and nothing fails.
        (None, 0, {"SdistOnly": ["source"], "haswheel": ["wheel"], "Other_Sdist": ["source"]}),
        # The plan's keys: the listed package still builds, the new one is refused (Poetry 2.2.0 on).
        (
            '[installer]\nonly-binary = [":all:"]\nno-binary = ["sdistonly"]\n',
            1,
            {"SdistOnly": ["source"], "haswheel": ["wheel"], "Other_Sdist": ["missing"]},
        ),
        # As a string, as POETRY_INSTALLER_* would give it: names are canonicalized, true is :all:.
        (
            '[installer]\nonly-binary = "true"\nno-binary = "SdistOnly, other-sdist"\n',
            0,
            {"SdistOnly": ["source"], "haswheel": ["wheel"], "Other_Sdist": ["source"]},
        ),
        # A package list: only the named package is refused a build.
        (
            '[installer]\nonly-binary = ["other-sdist"]\n',
            1,
            {"SdistOnly": ["source"], "haswheel": ["wheel"], "Other_Sdist": ["missing"]},
        ),
        # Poetry matches a list's names as written, so a non-canonical one names nothing.
        (
            '[installer]\nonly-binary = [":all:"]\nno-binary = ["SdistOnly", "other-sdist"]\n',
            1,
            {"SdistOnly": ["missing"], "haswheel": ["wheel"], "Other_Sdist": ["source"]},
        ),
        # no-binary takes the wheel away: haswheel builds from its sdist.
        (
            '[installer]\nno-binary = [":all:"]\n',
            0,
            {"SdistOnly": ["source"], "haswheel": ["source"], "Other_Sdist": ["source"]},
        ),
        # false is no list, as in Poetry.
        (
            "[installer]\nonly-binary = false\n",
            0,
            {"SdistOnly": ["source"], "haswheel": ["wheel"], "Other_Sdist": ["source"]},
        ),
    ],
)
def test_poetry_toml_settings_gate_the_check(capsys, tmp_path, poetry_toml, code, statuses):
    lock = _poetry_project(tmp_path, *SDIST_ONLY_AND_WHEEL, poetry_toml=poetry_toml)
    got_code, got, err = _poetry_gate(capsys, lock)
    assert (got_code, got) == (code, statuses)
    if poetry_toml is None or "false" in poetry_toml:
        assert "poetry.toml's installer" not in err
    else:
        assert "poetry.toml's installer." in err and "POETRY_INSTALLER_ONLY_BINARY" in err


@pytest.mark.parametrize(
    "poetry_toml,code,statuses",
    [
        # A list item that isn't a string stays in Poetry's set and names no package (#1050).
        (
            "[installer]\nno-binary = [1]\n",
            0,
            {"SdistOnly": ["source"], "haswheel": ["wheel"], "Other_Sdist": ["source"]},
        ),
        (
            '[installer]\nno-binary = ["haswheel", 1, true]\n',
            0,
            {"SdistOnly": ["source"], "haswheel": ["source"], "Other_Sdist": ["source"]},
        ),
        # Poetry reads a table by its keys, so this one names sdistonly.
        (
            "[installer]\nonly-binary = {sdistonly = 1}\n",
            1,
            {"SdistOnly": ["missing"], "haswheel": ["wheel"], "Other_Sdist": ["source"]},
        ),
        (
            '[installer]\nonly-binary = {":all:" = true}\n',
            1,
            {"SdistOnly": ["missing"], "haswheel": ["wheel"], "Other_Sdist": ["missing"]},
        ),
        # An empty table is no list, like an empty list.
        (
            "[installer]\nonly-binary = {}\n",
            0,
            {"SdistOnly": ["source"], "haswheel": ["wheel"], "Other_Sdist": ["source"]},
        ),
    ],
)
def test_poetry_toml_odd_values_are_read_as_poetry_reads_them(capsys, tmp_path, poetry_toml, code, statuses):
    lock = _poetry_project(tmp_path, *SDIST_ONLY_AND_WHEEL, poetry_toml=poetry_toml)
    got_code, got, _ = _poetry_gate(capsys, lock)
    assert (got_code, got) == (code, statuses)


def test_poetry_toml_note_says_poetry_1_ignores_only_binary(capsys, tmp_path):
    lock = _poetry_project(tmp_path, *SDIST_ONLY_AND_WHEEL, poetry_toml='[installer]\nonly-binary = ["other-sdist"]\n')
    assert "; Poetry 1.x ignores installer.only-binary" in _poetry_gate(capsys, lock)[2]
    # Poetry 1.x reads no-binary, so a file with only that key gets no such note.
    lock = _poetry_project(tmp_path, *SDIST_ONLY_AND_WHEEL, poetry_toml='[installer]\nno-binary = ["haswheel"]\n')
    err = _poetry_gate(capsys, lock)[2]
    assert "poetry.toml's installer.no-binary applied" in err and "Poetry 1.x" not in err


def test_poetry_toml_note_says_when_an_answer_needs_poetry_2_2(capsys, tmp_path):
    lock = _poetry_project(
        tmp_path, *SDIST_ONLY_AND_WHEEL, poetry_toml='[installer]\nonly-binary = [":all:"]\nno-binary = ["sdistonly"]\n'
    )
    assert "Poetry 2.0 and 2.1 refuse both files" in _poetry_gate(capsys, lock)[2]
    lock = _poetry_project(tmp_path, *SDIST_ONLY_AND_WHEEL, poetry_toml='[installer]\nonly-binary = ["other-sdist"]\n')
    err = _poetry_gate(capsys, lock)[2]
    assert "poetry.toml's installer.only-binary applied" in err and "2.0 and 2.1" not in err


@pytest.mark.parametrize(
    "poetry_toml,message",
    [
        ("[installer]\nonly-binary = true\n", "[installer] only-binary must be a string or a list of strings"),
        ("[installer]\nno-binary = 1\n", "[installer] no-binary must be a string or a list of strings"),
        ('[installer]\nno-binary = ["haswheel", ["sdistonly"]]\n', "[installer] no-binary must be a string or a list"),
        ('[installer]\nonly-binary = [{name = "haswheel"}]\n', "[installer] only-binary must be a string or a list"),
        ('installer = "x"\n', "installer must be a table"),
        ("not toml [", "can't read it for its installer settings"),
    ],
)
def test_poetry_toml_settings_poetry_would_fail_on_are_an_error(capsys, tmp_path, poetry_toml, message):
    lock = _poetry_project(tmp_path, *SDIST_ONLY_AND_WHEEL, poetry_toml=poetry_toml)
    code, out, err = run(capsys, lock, *LINUX_WIN, "--offline")
    assert code == 2 and message in err


def test_with_the_poetry_toml_keys_in_the_check_is_a_gate(capsys, tmp_path):
    """The lockdown plan for a poetry.lock, put in poetry.toml, passes --fail-on missing; a new sdist-only package
    fails it."""
    lock = _poetry_project(tmp_path, *POETRY_LOCK)
    _, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    (tmp_path / "poetry.toml").write_text("[installer]\n" + _settings(out) + "\n", encoding="utf-8")
    assert run(capsys, lock, *LINUX_WIN, "--offline", "-q", "--fail-on", "missing")[0] == 0
    lock = _poetry_project(tmp_path, *SDIST_ONLY_AND_WHEEL)
    code, out, _ = run(capsys, lock, *LINUX_WIN, "--offline", "-q", "--fail-on", "missing")
    assert code == 1 and "can't install at all" in out


def test_poetry_lock_with_other_poetry_toml_settings(capsys, tmp_path):
    lock = _poetry_project(tmp_path, *POETRY_LOCK, poetry_toml="[virtualenvs]\nin-project = true\n")
    assert run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")[0] == 0


def _pdm_package(name, version, files=(), extra=""):
    text = f'[[package]]\nname = "{name}"\nversion = "{version}"\ngroups = ["default"]\n'
    text += "files = [" + ", ".join(f'{{file = "{f}", hash = "sha256:00"}}' for f in files) + "]\n"
    return text + (extra + "\n" if extra else "") + "\n"


def _pdm_project(tmp_path, *packages, pyproject=None, groups=("default",)):
    head = f"[metadata]\ngroups = [{', '.join(repr(g) for g in groups)}]\n"
    head += 'strategy = ["cross_platform", "inherit_metadata"]\n\n'
    (tmp_path / "pdm.lock").write_text(head + "".join(packages), encoding="utf-8")
    if pyproject is not None:
        (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    return str(tmp_path / "pdm.lock")


PDM_LOCK = (
    _pdm_package("SdistOnly", "1.0", ["SdistOnly-1.0.tar.gz"]),
    _pdm_package("haswheel", "2.0", ["haswheel-2.0-py3-none-any.whl", "haswheel-2.0.tar.gz"]),
    _pdm_package("localdir", "0.1", extra='path = "../localdir"'),
    _pdm_package("gitdep", "0.1", extra='git = "https://example.com/gitdep"'),
    _pdm_package("urlwheel", "1.0", extra='url = "https://example.com/urlwheel-1.0-py3-none-any.whl"'),
)
INTO_PDM_PYPROJECT = (
    "add these keys to the [tool.pdm.resolution] table in pyproject.toml beside the lock "
    "(start the table if there isn't one; PDM 2.15.0 or later):"
)


def test_pdm_lock_gets_pyproject_keys(capsys, tmp_path):
    # PDM 2.29.8 refuses an sdist under only-binary = [":all:"] unless no-binary names it, and builds path, git, file
    # and url packages whatever the keys say (checked on a local index with an sdist-only and a wheel package).
    lock = _pdm_project(tmp_path, *PDM_LOCK)
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 0
    assert INTO_PDM_PYPROJECT in out
    assert _settings(out) == 'only-binary = [":all:"]\nno-binary = ["sdistonly"]'
    assert "  SdistOnly 1.0  builds on every target → allowed below\n" in out
    assert "haswheel" not in out and "urlwheel" not in out
    assert (
        "PDM builds a git, path or URL dependency whatever these keys say, so it isn't listed: localdir, gitdep." in out
    )
    assert "PDM_ONLY_BINARY and PDM_NO_BINARY, where they're set, take the place of these keys." in out
    assert "A package in no-binary still builds, always from source. What its build needs" in out
    assert "isolated environment" not in out
    assert "Then run `pdm lock` and commit pdm.lock" in out
    assert "wheelgap doesn't read pyproject.toml's [tool.pdm.resolution] keys" in out
    assert "is the gate" not in out


def test_pdm_lock_json(capsys, tmp_path):
    lock = _pdm_project(tmp_path, *PDM_LOCK)
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--json")
    data = json.loads(out)
    _assert_matches_output_schema(data)
    plan = data["lockdown"]
    assert code == 0 and (plan["installer"], plan["file"], plan["table"]) == (
        "pdm",
        "pyproject.toml",
        "[tool.pdm.resolution]",
    )
    assert plan["settings"] == 'only-binary = [":all:"]\nno-binary = ["sdistonly"]\n' and "command" not in plan
    assert plan["direct"] == [{"name": "localdir", "source": "path"}, {"name": "gitdep", "source": "git"}]
    assert plan["narrowed"] is False
    # A group selection checks only some of the lock, and the plan says so.
    pyproject = "[tool.pdm.dev-dependencies]\ndev = []\n"
    _pdm_project(tmp_path, *PDM_LOCK, pyproject=pyproject, groups=("default", "dev"))
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--json", "--no-dev")
    assert code == 0 and json.loads(out)["lockdown"]["narrowed"] is True


@pytest.mark.parametrize(
    "pyproject,message",
    [
        ('[tool.pdm.resolution]\nno-binary = ["x"]\n', "pyproject.toml sets tool.pdm.resolution.no-binary"),
        ("[tool.pdm.resolution]\nonly-binary = false\n", "pyproject.toml sets tool.pdm.resolution.only-binary"),
    ],
)
def test_pdm_lock_with_binary_settings_is_refused(capsys, tmp_path, pyproject, message):
    # The check doesn't apply these keys, so a plan over them would be wrong.
    lock = _pdm_project(tmp_path, *PDM_LOCK, pyproject=pyproject)
    code, out, err = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 2 and out == "" and message in err


def test_pdm_lock_with_other_pyproject_settings(capsys, tmp_path):
    lock = _pdm_project(tmp_path, *PDM_LOCK, pyproject='[tool.pdm.resolution]\nprefer-binary = [":all:"]\n')
    assert run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")[0] == 0


def _pylock(tmp_path, *entries):
    (tmp_path / "pylock.toml").write_text('lock-version = "1.0"\ncreated-by = "pip"\n\n' + "".join(entries))
    return str(tmp_path / "pylock.toml")


def _pylock_package(name, version, *, sdist=True, wheels=(), extra=""):
    text = f'[[packages]]\nname = "{name}"\nversion = "{version}"\n{extra}'
    if sdist:
        text += f'sdist = {{ url = "https://files.example/{name}-{version}.tar.gz", hashes = {{ sha256 = "00" }} }}\n'
    if wheels:
        items = ", ".join(f'{{ url = "https://files.example/{w}", hashes = {{ sha256 = "00" }} }}' for w in wheels)
        text += f"wheels = [{items}]\n"
    return text + "\n"


PYLOCK = (
    _pylock_package("sdistonly", "1.0"),
    _pylock_package("haswheel", "2.0", wheels=["haswheel-2.0-py3-none-any.whl"]),
    '[[packages]]\nname = "localdir"\ndirectory = { path = "../localdir" }\n\n',
    '[[packages]]\nname = "gitdep"\n'
    'vcs = { type = "git", url = "https://github.com/example/gitdep", commit-id = "0" }\n\n',
    '[[packages]]\nname = "sdistarchive"\narchive = { url = "https://files.example/sdistarchive-1.0.tar.gz" }\n\n',
    '[[packages]]\nname = "wheelarchive"\narchive = { path = "dist/wheelarchive-1.0-py3-none-any.whl" }\n\n',
)
PYLOCK_COMMAND = (
    "pip install -r pylock.toml --only-binary :all: --no-binary gitdep --no-binary localdir --no-binary sdistarchive "
    "--no-binary sdistonly"
)


def test_pylock_gets_an_install_command(capsys, tmp_path):
    # pip 26.3 builds a directory, vcs or sdist archive entry under --only-binary :all:; uv 0.13.13 only when
    # --no-binary names it. Both refuse sdistonly unless named, and pip only reads the options in this order.
    lock = _pylock(tmp_path, *PYLOCK)
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 0
    assert (
        "install from the lock's folder with these options, --only-binary :all: first (pip 26.3 or later; uv pip "
        f"install -r takes the same options in either order):\n\n  {PYLOCK_COMMAND}\n\n"
    ) in out
    assert "  gitdep         built from its vcs source → allowed below\n" in out
    assert "haswheel" not in out and "wheelarchive" not in out
    assert (
        "and uv pip only when a --no-binary option names it, so these are listed: gitdep, localdir, sdistarchive."
        in out
    )
    assert "wheelgap doesn't read an install command's options" in out and "is the gate" not in out


def test_pylock_json(capsys, tmp_path):
    lock = _pylock(tmp_path, *PYLOCK)
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline", "--json")
    data = json.loads(out)
    _assert_matches_output_schema(data)
    plan = data["lockdown"]
    assert code == 0 and (plan["installer"], plan["file"], plan["table"]) == ("pip", "pylock.toml", None)
    assert plan["command"] == PYLOCK_COMMAND
    assert plan["settings"].splitlines()[:2] == ["--only-binary :all:", "--no-binary gitdep"]
    assert {"name": "localdir", "version": None, "source": "directory"} in plan["allowed"]


def test_pylock_source_tree_sharing_a_name_with_an_index_package_with_wheels_is_split(capsys, tmp_path):
    lock = _pylock(
        tmp_path,
        _pylock_package(
            "shared", "2.0", wheels=["shared-2.0-py3-none-any.whl"], extra="marker = \"sys_platform == 'linux'\"\n"
        ),
        '[[packages]]\nname = "shared"\nmarker = "sys_platform == \'win32\'"\ndirectory = { path = "../shared" }\n\n',
    )
    code, out, _ = run(capsys, "lockdown", lock, *LINUX_WIN, "--offline")
    assert code == 1
    assert "built from its directory source, and the index's shared has wheels → --no-binary goes by name" in out
    assert "--no-binary shared" not in out


@pytest.mark.parametrize("flag", ["--write", "--lockdown-format=env"])
@pytest.mark.parametrize("kind", ["poetry", "pdm", "pylock"])
def test_print_only_inputs_are_print_only(capsys, tmp_path, flag, kind):
    if kind == "poetry":
        lock = _poetry_project(tmp_path, *POETRY_LOCK)
    elif kind == "pdm":
        lock = _pdm_project(tmp_path, *PDM_LOCK)
    else:
        lock = _pylock(tmp_path, *PYLOCK)
    before = (tmp_path / Path(lock).name).read_bytes()
    code, out, err = run(capsys, "lockdown", lock, *LINUX_WIN, *(["--offline"] if flag != "--write" else []), flag)
    assert code == 2 and out == ""
    where = (
        "poetry.toml"
        if kind == "poetry"
        else "[tool.pdm.resolution] in pyproject.toml"
        if kind == "pdm"
        else "the install command"
    )
    assert (
        "takes a uv.lock, not"
        if flag != "--write"
        else f"--write takes a project's uv.lock or a requirements file: add what lockdown prints to {where} yourself"
    ) in err
    assert sorted(p.name for p in tmp_path.iterdir()) == [Path(lock).name]
    assert (tmp_path / Path(lock).name).read_bytes() == before
