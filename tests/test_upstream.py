"""--fix: where a gap with no fix stands upstream, from the tracker's feed (#1030)."""

import datetime as dt
import json
import urllib.error

import pytest
from test_cli import _assert_matches_output_schema, run

from wheelgap import cache, pypi, upstream
from wheelgap.targets import build_targets

NOWHEELS = ["nowheels==0.9", "-p", "3.14t", "-t", "win-arm64"]
NO_FIX_LINE = (
    "  nowheels 0.9: publishes no wheel for any Python or platform, only its sdist (every install builds it)\n"
)
ISSUE = "https://github.com/example/nowheels/issues/7"
PULL = "https://github.com/example/nowheels/pull/9"
ASK = "https://github.com/example/nowheels/issues"
WIN_ARM = build_targets(["3.14t"], ["win-arm64"])[0]


def fix_text(capsys, *extra):
    code, out, err = run(capsys, *NOWHEELS, "--fix", *extra)
    assert code == 1
    return out, err


def test_without_the_package_in_the_feed_nothing_is_added(capsys, fake_pypi, upstream_status):
    out, err = fix_text(capsys)
    assert out.endswith("No fix yet:\n" + NO_FIX_LINE)
    assert "upstream" not in out + err
    assert upstream_status.calls == 1


@pytest.mark.parametrize(
    "state, fields, package, said",
    [
        ("none", {}, {}, "no issue or pull request asks for this wheel yet"),
        ("none", {"where_to_ask": ASK}, {}, f"no issue or pull request asks for this wheel yet: ask at {ASK}"),
        ("requested", {"url": ISSUE}, {}, f"an open issue asks for this wheel: {ISSUE}"),
        ("pr-open", {"url": PULL}, {}, f"an open pull request adds this wheel: {PULL}"),
        (
            "pr-open",
            {"url": PULL, "date": "2026-12-02"},
            {},
            f"an open pull request adds this wheel, last active on 2 Dec 2026: {PULL}",
        ),
        (
            "merged-unreleased",
            {"url": PULL},
            {},
            f"a change that adds this wheel was merged but isn't released yet: {PULL}",
        ),
        (
            "merged-unreleased",
            {"url": PULL, "date": "2026-12-02"},
            {"last_release": "2026-10-03", "median_release_days": 60},
            f"a change that adds this wheel was merged on 2 Dec 2026 but isn't released yet: {PULL}; "
            "nowheels usually releases every ~60 days (last on 3 Oct 2026)",
        ),
        (
            # too few releases to name a cadence: the line says nothing about one
            "merged-unreleased",
            {"url": PULL, "date": "2026-12-02"},
            {"last_release": "2026-10-03", "median_release_days": None},
            f"a change that adds this wheel was merged on 2 Dec 2026 but isn't released yet: {PULL}",
        ),
    ],
)
def test_fix_says_where_the_wheel_stands(capsys, fake_pypi, upstream_status, state, fields, package, said):
    upstream_status.add("nowheels", "3.14t", state, package=package, **fields)
    out, _ = fix_text(capsys)
    assert out.endswith("No fix yet:\n" + NO_FIX_LINE + f"    upstream: {said}\n")


def test_released_adds_nothing(capsys, fake_pypi, upstream_status):
    """The wheel is out: the next check picks it up itself."""
    upstream_status.add("nowheels", "3.14t", "released", url=PULL)
    out, _ = fix_text(capsys)
    assert out.endswith("No fix yet:\n" + NO_FIX_LINE)


def test_the_exact_target_wins_over_its_python(capsys, fake_pypi, upstream_status):
    upstream_status.add("nowheels", "3.14t", "requested", url=ISSUE)
    upstream_status.add("nowheels", "3.14t win-arm64", "pr-open", url=PULL)
    upstream_status.add("nowheels", "3.14t musl-aarch64", "none")
    out, _ = fix_text(capsys)
    assert f"    upstream: an open pull request adds this wheel: {PULL}\n" in out
    assert ISSUE not in out


def test_another_python_or_target_says_nothing(capsys, fake_pypi, upstream_status):
    upstream_status.add("nowheels", "3.14", "requested", url=ISSUE)  # not the free-threaded build
    upstream_status.add("nowheels", "3.15t", "requested", url=ISSUE)
    upstream_status.add("nowheels", "3.14t win-amd64", "requested", url=ISSUE)
    out, _ = fix_text(capsys)
    assert "upstream" not in out


def test_the_name_is_matched_canonically(capsys, fake_pypi, upstream_status):
    upstream_status.add("NoWheels", "3.14t", "requested", url=ISSUE)
    out, _ = fix_text(capsys)
    assert f"    upstream: an open issue asks for this wheel: {ISSUE}\n" in out


def test_markdown_and_json_carry_it_too(capsys, fake_pypi, upstream_status):
    upstream_status.add(
        "nowheels",
        "3.14t",
        "merged-unreleased",
        url=PULL,
        date="2026-12-02",
        package={"last_release": "2026-10-03", "median_release_days": 60},
    )
    _, out, _ = run(capsys, *NOWHEELS, "--fix", "--markdown")
    assert "\n    upstream: a change that adds this wheel was merged on 2 Dec 2026" in out
    _, out, _ = run(capsys, *NOWHEELS, "--fix", "--json")
    data = json.loads(out)
    _assert_matches_output_schema(data)
    (cell,) = data["packages"][0]["fix"].values()
    assert cell["kind"] == "none"
    assert cell["upstream"] == {
        "state": "merged-unreleased",
        "text": f"a change that adds this wheel was merged on 2 Dec 2026 but isn't released yet: {PULL}; "
        "nowheels usually releases every ~60 days (last on 3 Oct 2026)",
        "url": PULL,
        "date": "2026-12-02",
        "where_to_ask": None,
        "last_release": "2026-10-03",
        "median_release_days": 60,
    }


def test_json_has_no_upstream_key_when_the_feed_says_nothing(capsys, fake_pypi, upstream_status):
    _, out, _ = run(capsys, *NOWHEELS, "--fix", "--json")
    (cell,) = json.loads(out)["packages"][0]["fix"].values()
    assert "upstream" not in cell


def test_json_says_released_even_though_the_text_adds_nothing(capsys, fake_pypi, upstream_status):
    upstream_status.add("nowheels", "3.14t", "released", url=PULL)
    _, out, _ = run(capsys, *NOWHEELS, "--fix", "--json")
    (cell,) = json.loads(out)["packages"][0]["fix"].values()
    assert cell["upstream"]["state"] == "released" and cell["upstream"]["text"] is None


@pytest.mark.parametrize(
    "doc",
    [
        urllib.error.URLError("unreachable"),
        urllib.error.HTTPError(pypi.UPSTREAM_STATUS_URL, 404, "Not Found", {}, None),
        json.JSONDecodeError("Expecting value", "<html>", 0),
        TimeoutError("timed out"),
        [],
        {"schema": 2, "packages": {"nowheels": {"targets": {"3.14t": {"state": "requested", "url": ISSUE}}}}},
        {"schema": 1, "packages": []},
        {"schema": 1},
    ],
)
def test_a_feed_that_cant_be_fetched_or_read_changes_nothing(capsys, fake_pypi, upstream_status, doc):
    code_before, out_before, err_before = run(capsys, *NOWHEELS, "--fix", "--no-cache")
    upstream_status.doc = doc
    code, out, err = run(capsys, *NOWHEELS, "--fix", "--no-cache")
    assert (code, out) == (code_before, out_before)
    assert "upstream" not in out + err
    assert err == err_before  # no note either: it says nothing rather than guess


def test_without_fix_the_feed_is_not_read(capsys, fake_pypi, upstream_status):
    upstream_status.add("nowheels", "3.14t", "requested", url=ISSUE)
    _, out, _ = run(capsys, *NOWHEELS)
    assert upstream_status.calls == 0 and "upstream" not in out


def test_another_index_never_reads_the_feed(capsys, fake_pypi, upstream_status, monkeypatch):
    upstream_status.add("nowheels", "3.14t", "requested", url=ISSUE)
    monkeypatch.setenv("WHEELGAP_INDEX_URL", "https://mirror.example/pypi")
    _, out, _ = run(capsys, *NOWHEELS, "--fix")
    assert upstream_status.calls == 0 and "upstream" not in out


def test_a_gap_with_an_upgrade_does_not_read_the_feed(capsys, fake_pypi, upstream_status):
    """Only a gap that no newer release fixes is waiting on upstream."""
    upstream_status.add("fastlib", "3.13", "requested", url=ISSUE)
    _, out, _ = run(capsys, "fastlib==2.0.0", "-p", "3.13", "-t", "linux-x86_64", "--fix")
    assert upstream_status.calls == 0 and "upstream" not in out


def test_the_feed_is_cached_and_no_cache_skips_it(capsys, fake_pypi, upstream_status):
    upstream_status.add("nowheels", "3.14t", "requested", url=ISSUE)
    fix_text(capsys)
    fix_text(capsys)
    assert upstream_status.calls == 1
    assert cache.load_upstream_status(pypi.UPSTREAM_STATUS_URL) == upstream_status.doc
    fix_text(capsys, "--no-cache")
    assert upstream_status.calls == 2
    fix_text(capsys, "--online")
    assert upstream_status.calls == 3


@pytest.mark.parametrize(
    "failure",
    [
        urllib.error.URLError("timed out"),
        urllib.error.HTTPError(pypi.UPSTREAM_STATUS_URL, 404, "Not Found", {}, None),
        TimeoutError("timed out"),
    ],
)
def test_a_failed_fetch_is_remembered_for_a_few_minutes(capsys, fake_pypi, upstream_status, monkeypatch, failure):
    """#1055: until the feed is up (or on a network that drops packets), each --fix run mustn't wait for it again."""
    now = 1_800_000_000.0
    monkeypatch.setattr(cache, "_now", lambda: now)
    upstream_status.doc = failure
    fix_text(capsys)
    fix_text(capsys)
    assert upstream_status.calls == 1
    fix_text(capsys, "--no-cache")
    assert upstream_status.calls == 2
    fix_text(capsys, "--online")
    assert upstream_status.calls == 3
    now += cache.UPSTREAM_STATUS_RETRY_AGE + 1
    upstream_status.doc = {"schema": 1, "packages": {}}
    upstream_status.add("nowheels", "3.14t", "requested", url=ISSUE)
    out, _ = fix_text(capsys)
    assert upstream_status.calls == 4
    assert ISSUE in out


def test_a_good_fetch_after_a_failed_one_is_used(capsys, fake_pypi, upstream_status):
    upstream_status.doc = TimeoutError("timed out")
    fix_text(capsys)
    upstream_status.doc = {"schema": 1, "packages": {}}
    upstream_status.add("nowheels", "3.14t", "requested", url=ISSUE)
    out, _ = fix_text(capsys, "--online")
    assert ISSUE in out
    out, _ = fix_text(capsys)  # from the cache now, not held back by the failure
    assert upstream_status.calls == 2
    assert ISSUE in out


def test_a_bad_feed_is_not_cached(capsys, fake_pypi, upstream_status):
    upstream_status.doc = {"schema": 2, "packages": {}}
    fix_text(capsys)
    assert cache.load_upstream_status(pypi.UPSTREAM_STATUS_URL) is None


# ---- the feed itself: every entry is untrusted


def states(**targets):
    return {"schema": 1, "packages": {"pkg": {"targets": targets}}}


def test_parse_reads_a_whole_entry():
    feed = upstream.parse(
        {
            "schema": 1,
            "generated": "2026-12-11T02:00:00+00:00",
            "packages": {
                "Num_Expr": {
                    "last_release": "2026-10-03",
                    "median_release_days": 60,
                    "targets": {
                        "3.15": {"state": "merged-unreleased", "url": PULL, "date": "2026-12-02"},
                        "3.14 win-arm64": {"state": "none", "where_to_ask": ASK},
                    },
                }
            },
        }
    )
    assert feed == {
        "num-expr": {
            "3.15": upstream.State("merged-unreleased", PULL, dt.date(2026, 12, 2), None, dt.date(2026, 10, 3), 60),
            "3.14 win-arm64": upstream.State("none", None, None, ASK, dt.date(2026, 10, 3), 60),
        }
    }


@pytest.mark.parametrize(
    "doc",
    [None, [], "x", {"schema": 2, "packages": {}}, {"schema": "1", "packages": {}}, {"schema": 1, "packages": []}],
)
def test_parse_refuses_a_document_of_another_shape(doc):
    assert upstream.parse(doc) is None


@pytest.mark.parametrize(
    "entry",
    [
        "requested",
        {},
        {"targets": []},
        {"targets": {"3.15": "requested"}},
        {"targets": {"3.15": {"state": 1}}},
        {"targets": {"3.15": {"url": ISSUE}}},
        {"targets": {"3.15": {"state": "requested"}}},  # nothing to trace it to
        {"targets": {"3.15": {"state": "pr-open", "url": None}}},
        {"targets": {"3.15": {"state": "requested", "url": "http://example.com/1"}}},
        {"targets": {"3.15": {"state": "requested", "url": "javascript:alert(1)"}}},
        {"targets": {"3.15": {"state": "requested", "url": ISSUE + "\n::error::x"}}},
        {"targets": {"3.15": {"state": "requested", "url": ISSUE + ") [x](https://evil.example"}}},
        {"targets": {"3.15": {"state": "requested", "url": ISSUE + "`"}}},
        {"targets": {"3.15": {"state": "requested", "url": "https://example.com/" + "a" * 300}}},
        {"targets": {"3.15": {"state": "requested", "url": "https://example.com/@user/1"}}},
        {"targets": {"3.15": {"state": "requested", "url": 7}}},
        {"targets": {"3.15": {"state": "none", "where_to_ask": "ask the author"}}},
        {"targets": {"3.15": {"state": "merged-unreleased", "url": PULL, "date": "2 Dec"}}},
        {"targets": {"3.15": {"state": "merged-unreleased", "url": PULL, "date": "2026-13-40"}}},
        {"targets": {"3.15": {"state": "merged-unreleased", "url": PULL, "date": 20261202}}},
        {"targets": {"3.15\n::error::x": {"state": "none"}}},
        {"targets": {"python 3.15": {"state": "none"}}},
    ],
)
def test_parse_drops_a_package_whose_entry_is_not_exactly_right(entry):
    good = {"targets": {"3.15": {"state": "requested", "url": ISSUE}}}
    feed = upstream.parse({"schema": 1, "packages": {"bad": entry, "good": good}})
    assert feed == {"good": {"3.15": upstream.State("requested", ISSUE)}}


def test_parse_drops_only_bad_optional_fields_and_rounds_float_cadence():
    feed = upstream.parse(
        {
            "schema": 1,
            "packages": {
                "float-cadence": {
                    "last_release": "2026-12-01T12:00:00Z",
                    "median_release_days": 45.5,
                    "targets": {"3.15": {"state": "merged-unreleased", "url": PULL}},
                },
                "bad-cadence": {
                    "last_release": "2026-10-03",
                    "median_release_days": "60",
                    "targets": {"3.15": {"state": "merged-unreleased", "url": PULL}},
                },
                "zero-cadence": {
                    "median_release_days": 0,
                    "targets": {"3.15": {"state": "none"}},
                },
                "bool-cadence": {
                    "median_release_days": True,
                    "targets": {"3.15": {"state": "none"}},
                },
                "huge-cadence": {
                    "median_release_days": 100000,
                    "targets": {"3.15": {"state": "none"}},
                },
            },
        }
    )
    assert feed == {
        "float-cadence": {"3.15": upstream.State("merged-unreleased", PULL, None, None, None, 46)},
        "bad-cadence": {"3.15": upstream.State("merged-unreleased", PULL, None, None, dt.date(2026, 10, 3), None)},
        "zero-cadence": {"3.15": upstream.State("none")},
        "bool-cadence": {"3.15": upstream.State("none")},
        "huge-cadence": {"3.15": upstream.State("none")},
    }


def test_parse_drops_only_the_bad_target_and_keeps_valid_siblings():
    feed = upstream.parse(
        {
            "schema": 1,
            "packages": {
                "pkg": {
                    "targets": {
                        "python 3.15": {"state": "none"},
                        "3.14": {"state": "requested", "url": "https://example.com/@user/1"},
                        "3.13": {"state": "pr-open", "url": PULL},
                    }
                }
            },
        }
    )
    assert feed == {"pkg": {"3.13": upstream.State("pr-open", PULL)}}


def test_text_handles_singular_day_and_omits_stale_cadence():
    one_day = upstream.State("merged-unreleased", PULL, None, None, dt.date.today() - dt.timedelta(days=1), 1)
    assert "every ~1 day (last on" in upstream.text("pkg", one_day)

    stale = upstream.State("merged-unreleased", PULL, None, None, dt.date.today() - dt.timedelta(days=200), 60)
    said = upstream.text("pkg", stale)
    assert "usually releases" not in said
    assert said == f"a change that adds this wheel was merged but isn't released yet: {PULL}"


@pytest.mark.parametrize("name", ["", "-x", "a b", "a/b", "x\n::error::y", "ñ"])
def test_parse_drops_a_name_that_is_not_a_package_name(name):
    good = {"targets": {"3.15": {"state": "none"}}}
    assert upstream.parse({"schema": 1, "packages": {name: good, "ok": good}}) == {
        "ok": {"3.15": upstream.State("none")}
    }


def test_a_state_wheelgap_does_not_know_says_nothing_for_that_target():
    """A newer feed may add a state: it must not turn into something wrong, and the other targets still count."""
    feed = upstream.parse(states(**{"3.15": {"state": "abandoned", "url": PULL}, "3.14": {"state": "none"}}))
    assert feed == {"pkg": {"3.14": upstream.State("none")}}
    assert upstream.parse(states(**{"3.15": {"state": "abandoned"}})) == {}


def test_look_up_takes_the_exact_target_then_the_python():
    exact, python = upstream.State("pr-open", PULL), upstream.State("requested", ISSUE)
    assert upstream.look_up({"pkg": {"3.14t win-arm64": exact, "3.14t": python}}, "pkg", WIN_ARM) is exact
    assert upstream.look_up({"pkg": {"3.14t": python}}, "pkg", WIN_ARM) is python
    assert upstream.look_up({"pkg": {"3.14": python, "3.14t linux-x86_64": exact}}, "pkg", WIN_ARM) is None
    assert upstream.look_up({}, "pkg", WIN_ARM) is None


def test_the_fetch_is_one_capped_request_that_names_no_package(monkeypatch, upstream_status):
    seen = {}

    def fetch_json(url, timeout=20.0, attempts=4, max_bytes=None, deadline=None):
        seen.update(url=url, timeout=timeout, attempts=attempts, max_bytes=max_bytes, deadline=deadline)
        return {"schema": 1, "packages": {}}

    monkeypatch.setattr(pypi, "fetch_json", fetch_json)
    monkeypatch.setattr(pypi, "_clock", lambda: 100.0)
    assert upstream_status.real() == {"schema": 1, "packages": {}}
    assert seen == {
        "url": "https://wheelgap.github.io/tracker/data/upstream-status.json",
        "timeout": 3.0,
        "attempts": 1,  # #1055: one short try, so the worst case is under 5 s
        "max_bytes": pypi.UPSTREAM_STATUS_MAX_BYTES,
        "deadline": 103.0,
    }
