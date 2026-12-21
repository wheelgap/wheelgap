"""`wheelgap gh:OWNER/NAME[@REF]` (src/wheelgap/ghrepo.py), against a fake GitHub: no network."""

import http.client
import json
import sys
import tempfile
import urllib.error
from pathlib import Path

import pytest
from conftest import FIXTURES

from wheelgap import cli, ghrepo, pypi, sources

SHA = "a" * 40
OTHER_SHA = "b" * 40
UV_LOCK = (FIXTURES / "uvproj" / "uv.lock").read_bytes()


class FakeGitHub:
    """Public repositories by OWNER/NAME: {"default_branch", "private", "refs": {ref: sha}, "files": {path: bytes}},
    where files holds every file of the repository (subfolders too) and symlinks as ("symlink", target)."""

    def __init__(self) -> None:
        self.repos: dict[str, dict] = {}
        self.calls: list[str] = []
        self.refuse: int | None = None  # an HTTP status every API request gets

    def add(self, repo, files, branch="main", private=False, refs=None):
        self.repos[repo] = {
            "default_branch": branch,
            "private": private,
            "refs": {branch: SHA, **(refs or {})},
            "files": files,
        }

    def _http(self, url, code):
        return urllib.error.HTTPError(url, code, "error", {}, None)  # type: ignore[arg-type]

    def _tree(self, repo, folder):
        entries = {}
        for path, data in self.repos[repo]["files"].items():
            if folder and not path.startswith(folder + "/"):
                continue
            rest = path[len(folder) + 1 :] if folder else path
            name, slash, _ = rest.partition("/")
            if slash:
                entries[name] = {
                    "path": name,
                    "mode": "040000",
                    "type": "tree",
                    "sha": "tree-" + f"{folder}/{name}".strip("/").replace("/", "~"),
                }
            elif isinstance(data, tuple):
                entries[name] = {"path": name, "mode": "120000", "type": "blob", "sha": "x", "size": len(data[1])}
            else:
                entries[name] = {"path": name, "mode": "100644", "type": "blob", "sha": "x", "size": len(data)}
        return {"sha": "t", "tree": sorted(entries.values(), key=lambda e: e["path"]), "truncated": False}

    def fetch_json(self, path, timeout=20.0):
        url = f"{pypi.GITHUB_API}{path}"
        self.calls.append(url)
        if self.refuse:
            raise self._http(url, self.refuse)
        parts = path.split("/")  # ["", "repos", OWNER, NAME, ...]
        repo = f"{parts[2]}/{parts[3]}"
        if repo not in self.repos or self.repos[repo]["private"]:
            raise self._http(url, 404)
        info = self.repos[repo]
        if len(parts) == 4:
            return {"full_name": repo, "private": False, "default_branch": info["default_branch"]}
        if parts[4:6] == ["git", "trees"]:
            tree = parts[6]
            if tree in info["refs"].values():
                return self._tree(repo, "")
            if tree.startswith("tree-"):
                return self._tree(repo, tree[len("tree-") :].replace("~", "/"))
        raise self._http(url, 404)

    def fetch_commit(self, repo, ref, timeout=20.0):
        url = f"{pypi.GITHUB_API}/repos/{repo}/commits/{ref}"
        self.calls.append(url)
        if self.refuse:
            raise self._http(url, self.refuse)
        if repo not in self.repos or ref not in self.repos[repo]["refs"]:
            raise self._http(url, 422)
        return self.repos[repo]["refs"][ref]

    def fetch_file(self, repo, commit, path, timeout=30.0):
        url = f"{pypi.GITHUB_RAW}/{repo}/{commit}/{path}"
        self.calls.append(url)
        data = self.repos[repo]["files"].get(path)
        if data is None or isinstance(data, tuple):
            raise self._http(url, 404)
        return data


@pytest.fixture
def github(monkeypatch):
    fake = FakeGitHub()
    monkeypatch.setattr(pypi, "fetch_github_json", fake.fetch_json)
    monkeypatch.setattr(pypi, "fetch_github_commit", fake.fetch_commit)
    monkeypatch.setattr(pypi, "fetch_github_file", fake.fetch_file)
    return fake


def test_gh_checks_a_uv_lock_at_the_default_branch(github, capsys):
    github.add(
        "acme/app",
        {
            "uv.lock": UV_LOCK,
            "pyproject.toml": b'[project]\nname = "app"\nversion = "1"\n',
            "README.md": b"# app\n",
            "src/app/__init__.py": b"",
            "services/api/uv.lock": b"not read",
        },
        branch="trunk",
    )

    code = cli.main(["gh:acme/app", "-p", "3.13", "-t", "linux-x86_64"])

    captured = capsys.readouterr()
    assert code == 1  # nativeext builds from source there
    assert f"gh:acme/app: acme/app at commit {SHA} (trunk); fetched pyproject.toml, uv.lock" in captured.err
    assert "uv.lock" in captured.out
    # The repository, the commit the ref named, the root listing, then the two files at that commit: nothing else.
    assert github.calls == [
        "https://api.github.com/repos/acme/app",
        "https://api.github.com/repos/acme/app/commits/trunk",
        f"https://api.github.com/repos/acme/app/git/trees/{SHA}",
        f"https://raw.githubusercontent.com/acme/app/{SHA}/pyproject.toml",
        f"https://raw.githubusercontent.com/acme/app/{SHA}/uv.lock",
    ]


def test_gh_json_names_the_repo_commit_and_files(github, capsys):
    github.add("acme/app", {"uv.lock": UV_LOCK}, refs={"v1.0": OTHER_SHA})

    cli.main(["gh:acme/app@v1.0", "-p", "3.13", "-t", "linux-x86_64", "--json"])

    report = json.loads(capsys.readouterr().out)
    assert report["github"] == {"repo": "acme/app", "ref": "v1.0", "commit": OTHER_SHA, "files": ["uv.lock"]}
    assert report["sources"] == ["uv.lock"]
    assert report["directory_inputs"][0]["directory"] == f"gh:acme/app@{OTHER_SHA}"
    assert report["directory_inputs"][0]["file"] == "uv.lock"


def test_gh_checks_a_requirements_txt_as_wheelgap_dir_does(github, fake_pypi, capsys):
    github.add(
        "acme/reqs",
        {
            "requirements.txt": b"fastlib==2.0.0\n-r requirements/base.txt\n",
            "requirements/base.txt": b"purewheel==3.1\n",
            "docs/requirements.txt": b"sphinx==8.0\n",
        },
    )

    assert cli.main(["gh:acme/reqs", "-p", "3.13", "-t", "linux-x86_64,linux-aarch64"]) == 1

    captured = capsys.readouterr()
    assert "fetched requirements.txt, requirements/base.txt" in captured.err
    assert "fastlib" in captured.out and "source" in captured.out
    assert sorted(fake_pypi) == [
        "https://pypi.org/pypi/fastlib/2.0.0/json",
        "https://pypi.org/pypi/purewheel/3.1/json",
    ]
    assert not any("docs" in url for url in github.calls)


def test_gh_checks_a_pyproject_toml(github, fake_pypi, capsys):
    github.add(
        "acme/lib",
        {
            "pyproject.toml": b'[project]\nname = "lib"\nversion = "1"\ndependencies = ["purewheel==3.1"]\n',
            ".python-version": b"3.13\n",
        },
    )

    assert cli.main(["gh:acme/lib", "-t", "linux-x86_64"]) == 0

    captured = capsys.readouterr()
    assert "fetched .python-version, pyproject.toml" in captured.err
    assert "pyproject.toml · 1 package · Python 3.13" in captured.out
    # Notes name the files as the repository has them, not in the temporary folder.
    assert "wheelgap-gh-" not in captured.err + captured.out


def test_gh_reads_the_repos_tool_wheelgap(github, capsys):
    github.add(
        "acme/app",
        {
            "uv.lock": UV_LOCK,
            "pyproject.toml": b'[project]\nname = "app"\n[tool.wheelgap]\npython = ["3.13"]\ntargets = ["win-arm64"]\n',
        },
    )
    cli.main(["gh:acme/app", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert [t["label"] for t in report["targets"]] == ["win-arm64"]


WORKFLOW = b"""\
name: CI
on: [push]
jobs:
  test:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        os: [ubuntu-latest, windows-latest]
        python-version: ["3.12", "3.13"]
    steps:
      - uses: actions/setup-python@v5
        with:
          python-version: ${{ matrix.python-version }}
"""


def test_gh_takes_pythons_and_targets_from_its_workflows(github, capsys):
    github.add(
        "acme/app",
        {
            "uv.lock": UV_LOCK,
            "pyproject.toml": b'[project]\nname = "app"\nversion = "1"\n',
            ".github/workflows/ci.yml": WORKFLOW,
        },
    )

    cli.main(["gh:acme/app", "--json"])

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert {(t["python"], t["platform"]) for t in report["targets"]} == {
        ("3.12", "linux-x86_64"),
        ("3.12", "win-amd64"),
        ("3.13", "linux-x86_64"),
        ("3.13", "win-amd64"),
    }
    assert report["targets_from"] == {
        "python": {
            "source": "CI",
            "values": ["3.12", "3.13"],
            "findings": report["targets_from"]["python"]["findings"],
        },
        "targets": {
            "source": "CI",
            "values": ["linux-x86_64", "win-amd64"],
            "findings": report["targets_from"]["targets"]["findings"],
        },
    }
    assert {f["file"] for f in report["targets_from"]["python"]["findings"]} == {".github/workflows/ci.yml"}
    assert "fetched pyproject.toml, uv.lock, .github/workflows/ci.yml" in captured.err
    assert "Pythons and targets from .github/workflows/ci.yml: 3.12, 3.13, linux-x86_64, win-amd64" in captured.err


# Shaped like pallets/flask's tests.yml: a matrix with an `os` expression, which the workflow reader refuses to guess.
FLASK_WORKFLOW = b"""\
name: Tests
on: [push, pull_request]
jobs:
  tests:
    name: ${{ matrix.name || matrix.python }}
    runs-on: ${{ matrix.os || 'ubuntu-latest' }}
    strategy:
      matrix:
        include:
          - {python: '3.15'}
          - {python: '3.14'}
          - {python: '3.14t'}
          - {name: Windows, python: '3.14', os: windows-latest}
          - {name: PyPy, python: 'pypy-3.11'}
    steps:
      - uses: actions/setup-python@v7
        with:
          python-version: ${{ matrix.python }}
"""


def test_gh_says_what_of_the_ci_it_could_not_read(github, capsys):
    """#1048 review: the Windows and macOS legs of a matrix like flask's are dropped, so the answer must say so
    instead of presenting the rest as the repository's own Pythons and targets."""
    github.add(
        "acme/app",
        {"uv.lock": UV_LOCK, ".github/workflows/tests.yml": FLASK_WORKFLOW},
    )

    cli.main(["gh:acme/app", "--json"])

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["targets_from"]["python"]["values"] == ["3.14", "3.14t", "3.15"]
    assert "targets" not in report["targets_from"]  # nothing readable named a platform: the defaults stand
    assert (
        ".github/workflows/tests.yml:6: job tests: runs-on: ${{ matrix.os || 'ubuntu-latest' }} is an expression, "
        "so what it names isn't checked"
    ) in captured.err
    assert "python-version pypy-3.11 isn't a CPython version wheelgap can read" in captured.err
    assert "Pythons from .github/workflows/tests.yml, as far as its CI could be read: 3.14, 3.14t, 3.15" in captured.err


def test_gh_keeps_the_projects_own_declared_environments(github, capsys):
    """#1048 review: [tool.uv] required-environments is the project's own word on its targets, so it wins over CI."""
    github.add(
        "acme/app",
        {
            "uv.lock": UV_LOCK,
            "pyproject.toml": b'[project]\nname = "app"\nversion = "1"\n[tool.uv]\n'
            b"required-environments = [\"platform_machine == 'ARM64' and sys_platform == 'win32'\"]\n",
            ".github/workflows/ci.yml": WORKFLOW,
        },
    )

    cli.main(["gh:acme/app", "--json"])

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert {t["platform"] for t in report["targets"]} == {"win-arm64"}
    assert report["targets_from"]["targets"]["source"] == "pyproject.toml [tool.uv] required-environments"
    assert "targets from .github/workflows" not in captured.err  # the Pythons still come from CI
    assert "Pythons from .github/workflows/ci.yml: 3.12, 3.13" in captured.err


def test_gh_a_workflow_that_cant_be_downloaded_still_says_the_set_is_partial(github, capsys, monkeypatch):
    """#1048 review: a file that didn't download is a note of its own, and the values read from the others are still
    only what could be read."""
    github.add(
        "acme/app",
        {
            "uv.lock": UV_LOCK,
            ".github/workflows/ci.yml": WORKFLOW,
            ".github/workflows/docs.yml": WORKFLOW,
        },
    )
    fetch = pypi.fetch_github_file

    def fetch_file(repo, commit, path, timeout=30.0):
        if path.endswith(".github/workflows/docs.yml"):
            raise urllib.error.HTTPError(f"{pypi.GITHUB_RAW}/{repo}/{commit}/{path}", 500, "error", {}, None)  # type: ignore[arg-type]
        return fetch(repo, commit, path, timeout=timeout)

    monkeypatch.setattr(pypi, "fetch_github_file", fetch_file)

    cli.main(["gh:acme/app", "--json"])

    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["targets_from"]["python"]["values"] == ["3.12", "3.13"]
    assert (
        "GitHub answered HTTP 500 for .github/workflows/docs.yml in acme/app at aaaaaaaaaaaa: "
        "the workflows read so far still stand"
    ) in captured.err
    assert "Pythons and targets from .github/workflows/ci.yml, as far as its CI could be read" in captured.err


def test_gh_json_names_where_the_pythons_and_targets_came_from(github, capsys):
    github.add("acme/app", {"uv.lock": UV_LOCK})

    cli.main(["gh:acme/app", "-p", "3.13", "-t", "linux-x86_64", "--json"])

    report = json.loads(capsys.readouterr().out)
    assert report["targets_from"] == {
        "python": {"source": "-p", "values": ["3.13"]},
        "targets": {"source": "-t", "values": ["linux-x86_64"]},
    }


def test_gh_flags_win_over_the_workflows(github, capsys):
    github.add(
        "acme/app",
        {"uv.lock": UV_LOCK, ".github/workflows/ci.yml": WORKFLOW},
    )

    cli.main(["gh:acme/app", "-p", "3.13", "-t", "linux-x86_64", "--json"])

    captured = capsys.readouterr()
    assert {t["label"] for t in json.loads(captured.out)["targets"]} == {"linux-x86_64"}
    assert "from .github/workflows" not in captured.err  # they weren't used, so nothing is claimed
    # Fetched all the same: the file list names it, and only its targets went unused.
    assert ".github/workflows/ci.yml" in captured.err


def test_gh_without_workflows_reads_nothing_more(github, capsys):
    github.add("acme/app", {"uv.lock": UV_LOCK})

    cli.main(["gh:acme/app", "-p", "3.13", "-t", "linux-x86_64"])

    captured = capsys.readouterr()
    assert "from .github" not in captured.err
    assert github.calls == [
        "https://api.github.com/repos/acme/app",
        "https://api.github.com/repos/acme/app/commits/main",
        f"https://api.github.com/repos/acme/app/git/trees/{SHA}",
        f"https://raw.githubusercontent.com/acme/app/{SHA}/uv.lock",
    ]


def test_gh_a_workflow_that_cant_be_read_falls_back_with_a_note(github, capsys, monkeypatch):
    github.add("acme/app", {"uv.lock": UV_LOCK, ".github/workflows/ci.yml": WORKFLOW})
    ask = pypi.fetch_github_json

    def fetch_json(path, timeout=20.0):
        if ".github" in path:
            raise urllib.error.HTTPError(f"{pypi.GITHUB_API}{path}", 500, "error", {}, None)  # type: ignore[arg-type]
        return ask(path, timeout=timeout)

    monkeypatch.setattr(pypi, "fetch_github_json", fetch_json)

    code = cli.main(["gh:acme/app", "-p", "3.13", "-t", "linux-x86_64", "--json"])

    captured = capsys.readouterr()
    assert code == 1  # the lock still says what it says: a workflow is a suggestion, never the answer
    assert "GitHub answered HTTP 500 for .github in acme/app at aaaaaaaaaaaa: its CI isn't read" in captured.err
    assert {t["label"] for t in json.loads(captured.out)["targets"]} == {"linux-x86_64"}


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"README.md": b"hi\n"}, "no lockfile, requirements file or pyproject.toml at the root of acme/app"),
        ({"backend/uv.lock": UV_LOCK}, "gh: reads only the root"),
        ({"requirements.txt": b"# nothing yet\n"}, "has nothing to check"),
        ({"pyproject.toml": b'[project]\nname = "app"\nversion = "1"\n'}, "has nothing to check"),
        ({"requirements.txt": b"-r ../../../../etc/hosts\n"}, "outside the repository, which gh: never reads"),
        ({"requirements.txt": b"--requirement=/etc/hosts\n"}, "outside the repository, which gh: never reads"),
        ({"requirements.txt": b"purewheel==3.1 \\\n  -c/etc/hosts\n"}, "outside the repository"),
        ({"requirements.txt": b"--constr ../x.txt\n"}, "outside the repository"),
        ({"requirements.txt": b"-r ${HOME}/reqs.txt\n"}, "outside the repository"),
        ({"requirements.txt": b"-r https://example.com/reqs.txt\n"}, "outside the repository"),
        ({"requirements.txt": b"-r deps/base.txt\n", "deps/base.txt": b"purewheel==3.1\n"}, "isn't there"),
        ({"uv.lock": ("symlink", b"locks/uv.lock")}, "uv.lock in acme/app at aaaaaaaaaaaa is a symlink"),
        (
            {"uv.lock": UV_LOCK, "pyproject.toml": b'[tool.wheelgap]\nindex-url = "https://example.com/simple"\n'},
            "sets index-url in [tool.wheelgap], which gh: doesn't follow",
        ),
    ],
)
def test_gh_refuses_what_the_root_cant_answer(github, capsys, files, message):
    github.add("acme/app", files)

    assert cli.main(["gh:acme/app", "-p", "3.13", "-t", "linux-x86_64"]) == 2

    captured = capsys.readouterr()
    assert message in captured.err
    assert captured.out == ""


def test_gh_refuses_an_include_outside_the_repository(github, tmp_path, capsys, monkeypatch):
    # An absolute -r path that exists on this machine: it's read by nobody's checkout of the repository.
    outside = tmp_path / "outside.txt"
    outside.write_text("purewheel==3.1\n", encoding="utf-8")
    github.add("acme/app", {"requirements.txt": f"-r {outside.as_posix()}\n".encode()})

    assert cli.main(["gh:acme/app", "-p", "3.13", "-t", "linux-x86_64"]) == 2

    assert "outside the repository, which gh: never reads" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ("gh:acme/private", "isn't a public repository on GitHub"),
        ("gh:nobody/nothing", "isn't a public repository on GitHub"),
        ("gh:acme/app@no-such-branch", "no-such-branch isn't a branch, tag or commit in acme/app"),
    ],
)
def test_gh_repository_and_ref_errors(github, capsys, spec, message):
    github.add("acme/app", {"uv.lock": UV_LOCK})
    github.add("acme/private", {"uv.lock": UV_LOCK}, private=True)

    assert cli.main([spec, "-p", "3.13", "-t", "linux-x86_64"]) == 2
    assert message in capsys.readouterr().err


def test_gh_rate_limit_says_so(github, capsys):
    github.add("acme/app", {"uv.lock": UV_LOCK})
    github.refuse = 403
    assert cli.main(["gh:acme/app", "--json"]) == 2
    captured = capsys.readouterr()
    assert "60 requests an hour" in captured.err
    assert json.loads(captured.out)["error"]["type"] == "GitHubError"


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["gh:acme/app", "--offline"], "can't be used with --offline (it sends no request"),
        (["gh:acme/app", "uv.lock"], "is checked on its own"),
        (["gh:acme/app", "--dockerfile", "Dockerfile"], "can't be used with --dockerfile"),
        (["gh:acme"], "expected gh:OWNER/NAME"),
        (["gh:acme/app/extra"], "expected gh:OWNER/NAME"),
        (["gh:acme/.."], "expected gh:OWNER/NAME"),
        (["gh:acme/app@../x"], "isn't a branch, tag or commit name"),
        (["gh:acme/app@"], "isn't a branch, tag or commit name"),
    ],
)
def test_gh_usage_errors(github, capsys, argv, message):
    with pytest.raises(SystemExit) as exit_info:
        cli.main(argv)
    assert exit_info.value.code == 2
    assert message in capsys.readouterr().err
    assert github.calls == []


def test_gh_temporary_folder_is_removed(github, monkeypatch, capsys):
    github.add("acme/app", {"uv.lock": UV_LOCK})
    made = []
    real = ghrepo.fetch

    def fetch(spec, root):
        made.append(root)
        return real(spec, root)

    monkeypatch.setattr(ghrepo, "fetch", fetch)
    cli.main(["gh:acme/app", "-p", "3.13", "-t", "linux-x86_64"])
    github.add("acme/empty", {"README.md": b""})
    cli.main(["gh:acme/empty", "-p", "3.13", "-t", "linux-x86_64"])
    assert len(made) == 2 and not any(root.parent.exists() for root in made)


def test_gh_reads_nothing_above_its_temporary_folder(github, tmp_path, monkeypatch, capsys):
    # uv's settings and workspace search goes past a checkout's root; above gh:'s folder is this machine, not the repo.
    outer = tmp_path / "outer"
    outer.mkdir()
    (outer / "pyproject.toml").write_text('secret = "not closed\n', encoding="utf-8")
    (outer / "uv.toml").write_text("no-build = true\n", encoding="utf-8")
    monkeypatch.setattr(tempfile, "tempdir", str(outer))
    github.add("acme/app", {"uv.lock": UV_LOCK, "pyproject.toml": b'[project]\nname = "app"\nversion = "1"\n'})

    code = cli.main(["gh:acme/app", "-p", "3.13", "-t", "linux-x86_64"])

    captured = capsys.readouterr()
    assert code == 1, captured.err  # nativeext builds from source there, as in the first test
    assert "outer" not in captured.err + captured.out and "no-build" not in captured.err + captured.out
    assert sources._CEILING == ()


def test_gh_a_response_cut_short_is_an_error_not_a_traceback(github, monkeypatch, capsys):
    github.add("acme/app", {"uv.lock": UV_LOCK})

    def cut_short(repo, commit, path, timeout=30.0):
        raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(pypi, "fetch_github_file", cut_short)
    assert cli.main(["gh:acme/app", "-p", "3.13", "-t", "linux-x86_64"]) == 2
    assert "couldn't read uv.lock in acme/app" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="a Windows file name can't hold ':'")
def test_a_file_named_like_a_gh_spec_is_an_input(github, tmp_path, monkeypatch, fake_pypi, capsys):
    monkeypatch.chdir(tmp_path)
    Path("gh:acme").mkdir()
    (Path("gh:acme") / "requirements.txt").write_text("purewheel==3.1\n", encoding="utf-8")
    assert cli.main(["gh:acme", "-p", "3.13", "-t", "linux-x86_64"]) == 0
    assert github.calls == []


def test_github_fetches_send_no_token(monkeypatch):
    """pypi.fetch_github_*: https only, to GitHub's own hosts, and never an Authorization header."""
    seen = []

    class Response:
        headers: dict[str, str] = {}

        def __init__(self, body):
            self.body = body

        def read(self, n=-1):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def open_(req, timeout=None):
        seen.append((req.full_url, dict(req.header_items())))
        if "/commits/" in req.full_url:
            return Response(SHA.encode())
        if req.full_url.startswith(pypi.GITHUB_RAW):
            return Response(b"data")
        return Response(b"{}")

    monkeypatch.setenv("GITHUB_TOKEN", "secret-token")
    monkeypatch.setattr(pypi._OPENER, "open", open_)
    assert pypi.fetch_github_commit("acme/app", "feature/x") == SHA
    assert pypi.fetch_github_file("acme/app", SHA, "requirements/base dev.txt") == b"data"
    assert pypi.fetch_github_json("/repos/acme/app") == {}
    assert [url for url, _ in seen] == [
        "https://api.github.com/repos/acme/app/commits/feature/x",
        f"https://raw.githubusercontent.com/acme/app/{SHA}/requirements/base%20dev.txt",
        "https://api.github.com/repos/acme/app",
    ]
    for _, headers in seen:
        assert not any(name.lower() == "authorization" for name in headers)
        assert "secret-token" not in json.dumps(headers)
