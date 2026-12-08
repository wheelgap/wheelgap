"""Exact Python patch pins keep minor/ABI labels but change compatibility decisions."""

import json

import pytest
from conftest import FAKE_INDEX

from wheelgap import pypi
from wheelgap.check import marker_holds, pdm_python_value
from wheelgap.cli import main
from wheelgap.diff import main as diff_main
from wheelgap.sources import uv_ignores_python_rejection
from wheelgap.targets import TargetError, build_targets

PLATFORM = "linux-x86_64"
REQUIRES = "!=3.9.0,!=3.9.1,>=3.7"


@pytest.fixture
def cryptography_index(fake_pypi, monkeypatch):
    monkeypatch.setitem(
        FAKE_INDEX,
        "cryptography",
        {
            "44.0.0": [
                {"filename": "cryptography-44.0.0-cp37-abi3-manylinux_2_17_x86_64.whl", "requires_python": REQUIRES}
            ]
        },
    )


@pytest.mark.parametrize("python,expected", [("3.9.0", False), ("3.9.1", False), ("3.9.2", True), ("3.9", True)])
def test_requires_python_uses_exact_patch(python, expected):
    assert pypi._supports_python({"requires_python": REQUIRES}, python) is expected


@pytest.mark.parametrize("python,expected", [("3.9.0", 1), ("3.9.1", 1), ("3.9.2", 0), ("3.9", 0)])
def test_cli_cryptography_patch(cryptography_index, capsys, python, expected):
    assert main(["cryptography==44.0.0", "-p", python, "-t", PLATFORM, "--json"]) == expected
    report = json.loads(capsys.readouterr().out)
    assert report["targets"][0]["python"] == "3.9"
    assert report["targets"][0]["label"] == PLATFORM
    assert report["targets"][0].get("python_patch") == (python if python.count(".") == 2 else None)
    assert report["packages"][0]["results"][PLATFORM] == ("missing" if expected else "wheel")


def test_image_and_project_pin(cryptography_index, tmp_path, capsys):
    req = tmp_path / "requirements.txt"
    req.write_text("cryptography==44.0.0\n", encoding="utf-8")
    docker = tmp_path / "Dockerfile"
    docker.write_text("FROM python:3.9.1-slim\n", encoding="utf-8")
    assert main([str(req), "--dockerfile", str(docker), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["targets"][0]["python_patch"] == "3.9.1"
    (tmp_path / ".python-version").write_text("3.9.1\n", encoding="utf-8")
    assert main([str(req), "-t", PLATFORM, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["targets"][0]["python_patch"] == "3.9.1"
    assert main([str(req), "-p", "3.9.2", "-t", PLATFORM, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["targets"][0]["python_patch"] == "3.9.2"


@pytest.mark.parametrize("marker", ["python_full_version", "implementation_version"])
def test_marker_and_target_cache_distinguish_patches(marker):
    first = build_targets(["3.9.1"], [PLATFORM])[0]
    second = build_targets(["3.9.2"], [PLATFORM])[0]
    minor = build_targets(["3.9"], [PLATFORM])[0]
    assert first != second and first.tags == second.tags == minor.tags
    assert first.marker_env["python_version"] == "3.9"
    text = f"{marker} >= '3.9.2'"
    assert not marker_holds(text, first)
    assert marker_holds(text, second)
    assert marker_holds(text, minor)  # unknown is conservatively kept
    assert not marker_holds(text, first)
    assert pdm_python_value(">=3.9.2", first) is False
    assert pdm_python_value(">=3.9.2", second) is True
    assert pdm_python_value(">=3.9.2", minor) is None


def test_uv_lower_bound_rule_is_unchanged():
    assert not uv_ignores_python_rejection(">=3.9.2", "3.9.1")
    assert uv_ignores_python_rejection(">=3.8,<3.9.2", "3.9.3")
    assert not uv_ignores_python_rejection(">=3.8,<3.9.2", "3.9.1")


@pytest.mark.parametrize("versions", [["3.9.1", "3.9.2"], ["3.9", "3.9.1"], ["3.14.0t", "3.14.1t"]])
def test_same_label_different_pins_refused(versions):
    with pytest.raises(TargetError, match="target labels would collide"):
        build_targets(versions, [PLATFORM])


def test_same_label_refusal_names_both_versions():
    with pytest.raises(TargetError) as e:
        build_targets(["3.9.1,3.9.2"], [PLATFORM])
    assert str(e.value).startswith("Python 3.9.1 and 3.9.2 would both be checked as 3.9: choose one patch release")


def test_same_pin_deduplicated_and_abi_distinct():
    targets = build_targets(["3.14.0,3.14.0", "3.14.1t"], [PLATFORM])
    assert [t.python for t in targets] == ["3.14", "3.14t"]
    assert [t.python_patch for t in targets] == ["3.14.0", "3.14.1"]
    assert [t.python_spec for t in targets] == ["3.14.0", "3.14.1t"]


def test_diff_same_minor_patch_move(cryptography_index, tmp_path, capsys):
    old, new = tmp_path / "old", tmp_path / "new"
    for folder, pin in ((old, "3.9.2"), (new, "3.9.1")):
        folder.mkdir()
        (folder / ".python-version").write_text(pin + "\n", encoding="utf-8")
        (folder / "requirements.txt").write_text("cryptography==44.0.0\n", encoding="utf-8")
    assert diff_main([str(old / "requirements.txt"), str(new / "requirements.txt"), "-t", PLATFORM, "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["targets"][0]["python_patch"] == "3.9.1"
    assert data["interpreter"]["old"]["python_patches"] == {"3.9": "3.9.2"}
    assert data["interpreter"]["new"]["python_patches"] == {"3.9": "3.9.1"}
    assert data["worse"][0]["targets"][PLATFORM]["old_status"] == "wheel"
    assert data["worse"][0]["targets"][PLATFORM]["new_status"] == "missing"


def test_multiple_python_resolutions(cryptography_index, capsys):
    assert main(["cryptography==44.0.0", "-p", "3.9.1,3.10.1", "-t", PLATFORM, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert {
        label: status
        for package in report["packages"]
        for label, status in package["results"].items()
        if status != "n/a"
    } == {
        "3.9 linux-x86_64": "missing",
        "3.10 linux-x86_64": "wheel",
    }
