"""Links from a gap to the package's page on the coverage tracker (#982): under --explain's first reason, as
`tracker_url` in --json and on the name in --markdown. Only for names known to be PyPI's that the tracker's package
list has, never offline or from another index."""

import json
import urllib.error
import zlib
from pathlib import Path

import pytest
from test_cli import _assert_matches_output_schema

from wheelgap import cache, notes, pypi
from wheelgap.cli import main

PYPI = "https://pypi.org/simple"
URL = "https://wheelgap.github.io/tracker/p/pkg/"
LIVE_SHAPE = Path(__file__).parent / "fixtures" / "tracker-packages.json"  # a trimmed copy of the real file


def uv_lock(tmp_path, name: str = "pkg", registry: str = PYPI) -> str:
    """A uv.lock with one sdist-only package: a gap on every target."""
    (tmp_path / "uv.lock").write_text(
        'version = 1\nrequires-python = ">=3.13"\n'
        f'\n[[package]]\nname = "{name}"\nversion = "1.0"\nsource = {{ registry = "{registry}" }}\n'
        f'sdist = {{ url = "https://files.example/{name}-1.0.tar.gz", hash = "sha256:00", size = 1 }}\n',
        encoding="utf-8",
    )
    return str(tmp_path)


def run(capsys, *argv):
    code = main([*argv, "-p", "3.13", "-t", "linux-x86_64"])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_the_list_is_read_in_the_live_files_shape_and_cached(tracker, monkeypatch):
    live = json.loads(LIVE_SHAPE.read_text(encoding="utf-8"))
    monkeypatch.setattr(pypi, "fetch_tracker_packages", lambda: live)
    names = notes.load_packages()
    assert {"numpy", "zope-interface", "pyyaml", "onnxruntime"} <= names and len(names) == len(live["packages"])
    monkeypatch.setattr(pypi, "fetch_tracker_packages", lambda: pytest.fail("read again within a day"))
    assert notes.load_packages() == names


def test_names_are_normalized(monkeypatch):
    names = {"Zope.Interface": "1", "typing_extensions": "1", "PyYAML": "1"}
    monkeypatch.setattr(pypi, "fetch_tracker_packages", lambda: {"schema": 1, "packages": names})
    assert notes.load_packages(read_cache=False) == {"zope-interface", "typing-extensions", "pyyaml"}


@pytest.mark.parametrize(
    "answer",
    [
        urllib.error.URLError("unreachable"),
        urllib.error.HTTPError("u", 404, "Not Found", {}, None),
        TimeoutError("timed out"),
        ValueError("not JSON"),
        pypi.ResponseTooLarge("over the cap"),
        # A cut-off or corrupt gzip body fails inside the read, and deep JSON nesting while parsing: neither may stop
        # the check, since the links are extra.
        zlib.error("incomplete or truncated stream"),
        EOFError("compressed file ended before the end-of-stream marker"),
        RecursionError("maximum recursion depth exceeded"),
        pypi.DeadlineExceeded("deadline"),
        {"schema": 1, "packages": ["pkg"]},  # a list: not the tracker's shape
        {"schema": 2, "packages": {"pkg": "1.0"}},  # a format this version doesn't read
        {"schema": 1},
        ["pkg"],
    ],
)
def test_no_list_means_no_links_and_nothing_cached(monkeypatch, answer):
    def fetch(timeout=5.0):
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(pypi, "fetch_tracker_packages", fetch)
    assert notes.load_packages() == frozenset()
    assert cache.load_tracker_packages(pypi.TRACKER_PACKAGES_URL) is None


def test_the_fetch_is_one_capped_request(tracker, monkeypatch):
    seen = []

    def fetch_json(url, timeout=20.0, attempts=4, max_bytes=None, deadline=None):
        seen.append((url, attempts, max_bytes))
        assert deadline is not None  # name resolution and a slow server are bounded too
        return {"schema": 1, "packages": {}}

    monkeypatch.setattr(pypi, "fetch_json", fetch_json)
    assert tracker.real_fetch_packages() == {"schema": 1, "packages": {}}
    assert seen == [("https://wheelgap.github.io/tracker/data/packages.json", 1, pypi.TRACKER_PACKAGES_MAX_BYTES)]


def test_a_pypi_gap_links_its_tracker_page(capsys, tmp_path, tracker):
    tracker.packages = ["pkg"]
    folder = uv_lock(tmp_path)
    code, out, err = run(capsys, folder, "--explain")
    assert code == 1 and "note:" not in err
    assert out.count(f"  tracker: {URL}") == 1  # once per package, under its first gap
    code, out, _ = run(capsys, folder, "--json")
    assert code == 1 and json.loads(out)["packages"][0]["tracker_url"] == URL
    _assert_matches_output_schema(json.loads(out))  # docs/wheelgap-output.schema.json has the key
    code, out, _ = run(capsys, folder, "--markdown")
    assert code == 1 and f"| [pkg]({URL}) | 1.0 |" in out
    assert tracker.package_list_calls == 1  # then from the cache
    assert tracker.calls == []  # no package name sent


def test_the_table_alone_reads_no_list_and_shows_no_link(capsys, tmp_path, tracker):
    tracker.packages = ["pkg"]
    code, out, _ = run(capsys, uv_lock(tmp_path))
    assert code == 1 and "tracker" not in out and tracker.package_list_calls == 0


def test_no_link_for_a_package_the_tracker_has_no_page_for(capsys, tmp_path, tracker):
    tracker.packages = ["other"]
    code, out, _ = run(capsys, uv_lock(tmp_path), "--json", "--explain")
    assert code == 1 and "tracker_url" not in json.loads(out)["packages"][0]


@pytest.mark.parametrize(
    "flags,env",
    [
        (["--offline"], {}),
        (["--index-url", "https://private.example/simple"], {}),
        ([], {"WHEELGAP_INDEX_URL": "https://mirror.example/pypi"}),
    ],
)
def test_no_link_offline_or_from_another_index(capsys, tmp_path, tracker, monkeypatch, flags, env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    tracker.packages = ["pkg"]
    folder = uv_lock(tmp_path)
    for output in (["--explain"], ["--json", "--explain"], ["--markdown"]):
        code, out, _ = run(capsys, folder, *output, *flags)
        assert code == 1 and "wheelgap.github.io/tracker/p/" not in out and "tracker_url" not in out
    assert tracker.package_list_calls == 0


def test_no_link_for_a_private_name(capsys, tmp_path, tracker):
    tracker.packages = ["pkg"]  # the same name as a PyPI package with a page
    folder = uv_lock(tmp_path, registry="https://private.example/simple")
    for output in (["--explain"], ["--json", "--explain"], ["--markdown"]):
        code, out, _ = run(capsys, folder, *output)
        assert code == 1 and "wheelgap.github.io/tracker/p/" not in out and "tracker_url" not in out
    assert tracker.package_list_calls == 0  # nothing to link, so the list isn't read


def test_no_link_when_the_list_cant_be_read(capsys, tmp_path, tracker):
    tracker.packages = urllib.error.URLError("unreachable")
    code, out, err = run(capsys, uv_lock(tmp_path), "--json", "--explain")
    assert code == 1 and "note:" not in err and "tracker_url" not in json.loads(out)["packages"][0]
