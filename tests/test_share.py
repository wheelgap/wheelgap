"""`wheelgap --share`: the checker link for a public GitHub repository, with a fake git remote and a faked GitHub."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from wheelgap import pypi, share
from wheelgap.cli import main, share_repo

ROOT = Path(__file__).resolve().parent.parent
CHECKER = "https://wheelgap.github.io/tracker/check/"
PUBLIC = {"private": False, "default_branch": "main"}
PLATFORMS = "linux-x86_64,linux-aarch64,musl-x86_64,musl-aarch64,macos-arm64,macos-x86_64,win-amd64,win-arm64"


def git(folder: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)


def commit(folder: Path, *args: str) -> None:
    git(folder, "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", "commit", *args)


@pytest.fixture
def github(monkeypatch):
    """pypi.fetch_json answering GitHub's repository API: `answers` maps a URL to its JSON; the URLs asked are kept."""
    calls: list[str] = []
    answers: dict[str, dict] = {}

    def fake_fetch_json(url, *args, **kwargs):
        calls.append(url)
        if url.startswith("https://api.github.com/repos/"):
            return answers[url]
        raise AssertionError(f"unexpected request: {url}")

    monkeypatch.setattr(pypi, "fetch_json", fake_fetch_json)
    return calls, answers


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A copy of the uvproj fixture as a git checkout, committed and fetched as origin/main, with origin set to
    `remote` (or no remote when None)."""

    def make(remote: str | None = "https://github.com/Owner/Name.git") -> Path:
        work = tmp_path / "work"
        shutil.copytree(ROOT / "tests" / "fixtures" / "uvproj", work)
        git(work, "init", "-q")
        git(work, "add", "-A")
        commit(work, "-qm", "c")
        if remote is not None:
            git(work, "remote", "add", "origin", remote)
            git(work, "update-ref", "refs/remotes/origin/main", "HEAD")
        monkeypatch.chdir(work)
        return work

    return make


@pytest.mark.parametrize(
    ("remote", "repo"),
    [
        ("https://github.com/Owner/Name.git", "Owner/Name"),
        ("https://github.com/Owner/Name", "Owner/Name"),
        ("https://github.com/Owner/Name/", None),
        ("git@github.com:Owner/Name.git", "Owner/Name"),
        ("ssh://git@github.com/Owner/Name.git", "Owner/Name"),
        ("https://user:token@github.com/Owner/Name.git", None),
        ("https://github.com/Owner/Name.git/", None),
        ("https://gitlab.com/Owner/Name.git", None),
        ("https://github.com/Owner/Name/tree/main", None),
        ("https://github.com/../Name.git", None),
        ("/srv/git/Name.git", None),
    ],
)
def test_github_repo_reads_github_remotes(remote, repo):
    assert share.github_repo(remote) == repo


def test_share_prints_the_checker_link_for_a_public_repo(project, github, capsys):
    calls, answers = github
    answers["https://api.github.com/repos/Owner/Name"] = PUBLIC
    project()
    assert main(["--share", "--exit-zero", "-p", "next", "-t", "all"]) == 0
    out = capsys.readouterr()
    assert out.out.splitlines()[-1] == f"{CHECKER}?repo=Owner/Name&lock=uv.lock&py=3.15&t={PLATFORMS}"
    assert calls == ["https://api.github.com/repos/Owner/Name"]


def test_share_link_with_fix(project, github, capsys):
    """--fix only adds each gap's way out (the page's Fix column), so the check is still the one the link reruns."""
    calls, answers = github
    answers["https://api.github.com/repos/Owner/Name"] = PUBLIC
    project()
    assert main(["--share", "--fix", "--exit-zero", "-p", "3.13", "-t", "linux-x86_64"]) == 0
    out = capsys.readouterr()
    assert out.out.splitlines()[-1] == f"{CHECKER}?repo=Owner/Name&lock=uv.lock&py=3.13&t=linux-x86_64"
    assert [url for url in calls if url.startswith("https://api.github.com/")] == [
        "https://api.github.com/repos/Owner/Name"
    ]


@pytest.mark.parametrize("output", ["--markdown", "--json"])
def test_share_with_json_or_markdown_prints_the_link_on_stderr(project, github, capsys, output):
    calls, answers = github
    answers["https://api.github.com/repos/Owner/Name"] = PUBLIC
    project()
    assert main(["--share", output, "--exit-zero", "-p", "3.13", "-t", "linux-x86_64"]) == 0
    out = capsys.readouterr()
    link = f"{CHECKER}?repo=Owner/Name&lock=uv.lock&py=3.13&t=linux-x86_64"
    assert out.err.splitlines()[-1] == link
    assert link not in out.out
    if output == "--json":
        assert json.loads(out.out)["targets"]  # the run's own report, as printed without --share


def test_share_says_why_for_a_private_repo(project, github, capsys):
    calls, answers = github
    answers["https://api.github.com/repos/Owner/Name"] = {"private": True}
    project()
    assert main(["--share", "--exit-zero", "-p", "3.13", "-t", "linux-x86_64"]) == 0
    out = capsys.readouterr()
    assert CHECKER not in out.out
    assert "wheelgap: note: --share: no link: Owner/Name is private" in out.err


def test_share_says_why_without_a_remote(project, github, capsys):
    calls, _ = github
    project(remote=None)
    assert main(["--share", "--exit-zero", "-p", "3.13", "-t", "linux-x86_64"]) == 0
    out = capsys.readouterr()
    assert CHECKER not in out.out
    assert "no git remote named origin" in out.err
    assert calls == []


def test_share_says_why_for_a_remote_that_is_not_github(project, github, capsys):
    calls, _ = github
    project(remote="https://gitlab.com/Owner/Name.git")
    assert main(["--share", "--exit-zero", "-p", "3.13", "-t", "linux-x86_64"]) == 0
    out = capsys.readouterr()
    assert CHECKER not in out.out
    assert "origin isn't a github.com repository" in out.err
    assert calls == []


def test_share_never_asks_github_with_offline(project, github, capsys):
    calls, _ = github
    project()
    assert main(["--share", "--offline", "--exit-zero", "-p", "3.13", "-t", "linux-x86_64"]) == 0
    out = capsys.readouterr()
    assert CHECKER not in out.out
    assert "--offline sends no request" in out.err
    assert calls == []


@pytest.mark.parametrize("args", [["--dist", "dist"], ["--glibc", "2.28"], ["diff", "uv.lock", "uv.lock"]])
def test_share_has_no_link_for_what_the_checker_cannot_repeat(project, github, capsys, args):
    calls, answers = github
    answers["https://api.github.com/repos/Owner/Name"] = PUBLIC
    project()
    main(["--share", "--exit-zero", *args])
    out = capsys.readouterr()
    assert CHECKER not in out.out
    assert "can't be repeated on the checker page" in out.err
    assert not any(url.startswith("https://api.github.com/") for url in calls)  # the run's own PyPI lookups are not it


@pytest.mark.parametrize("change", ["edit", "unpushed"])
def test_share_has_no_link_when_the_file_is_not_the_one_on_the_default_branch(project, github, capsys, change):
    _, answers = github
    answers["https://api.github.com/repos/Owner/Name"] = PUBLIC
    work = project()
    lock = work / "uv.lock"
    lock.write_text(lock.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    if change == "unpushed":
        commit(work, "-qam", "c2")
    assert main(["--share", "--exit-zero", "-p", "3.13", "-t", "linux-x86_64"]) == 0
    out = capsys.readouterr()
    assert CHECKER not in out.out
    assert "isn't the same as on origin/main" in out.err


def test_share_has_no_link_with_a_mirror_index(project, github, monkeypatch):
    calls, _ = github
    project()
    monkeypatch.setenv("WHEELGAP_INDEX_URL", "https://mirror.example/pypi")
    repo, _, why = share_repo(["-p", "3.13"])
    assert repo is None
    assert "WHEELGAP_INDEX_URL is set" in why
    assert calls == []


@pytest.mark.parametrize("item", ["nowheels==0.9", "lockdown"])
def test_share_never_asks_github_for_an_input_that_is_not_a_file_here(project, github, item):
    calls, _ = github
    project()
    repo, _, why = share_repo(["-p", "3.13", item])
    assert repo is None
    assert "isn't a file or folder here" in why
    assert calls == []


def test_no_link_for_a_pinned_python_patch():
    report = {"sources": ["uv.lock"], "targets": [{"python": "3.13", "platform": "linux-x86_64"}]}
    assert share.targets(report) == (["3.13"], ["linux-x86_64"])
    report["targets"][0]["python_patch"] = "3.13.1"
    assert share.targets(report) is None  # the page checks 3.13 only
