"""The GitHub Action's watch input (#969): scripts/action_watch.py, which decides what to do with the one issue and
writes it, and the step that runs it (scripts/action_watch_step.sh) under `bash -e` with stub `pipx`, `python3` and
`gh` on PATH, as tests/test_action_step.py runs the compare step."""

import base64
import html
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_action_step import STUBS, TOKEN

ROOT = Path(__file__).parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "actioncompare"
MARK = "<!-- wheelgap-watch lockfile=uv.lock -->"
ARGS = "uv.lock -p 3.13 -t linux-x86_64,musl-aarch64"


def _load():
    sys.path.insert(0, str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("wheelgap_action_watch", ROOT / "scripts" / "action_watch.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


aw = _load()
ac_note_link = '<a href="https://wheelgap.github.io/wheelgap/recipes/#installing-from-the-gap-wheel-index">'


def upgrade(version="1.6.0", **extra):
    return {
        "kind": "upgrade",
        "version": version,
        "how": "run uv lock",
        "how_parts": [{"text": "run uv lock"}],
        **extra,
    }


def report(*packages):
    return {"packages": list(packages)}


def package(name="armlib", version="1.5.0", fixes=None, results=None):
    fixes = {"musl-aarch64": upgrade()} if fixes is None else fixes
    results = results or {target: "source" for target in fixes}
    return {"name": name, "version": version, "results": results, "fix": fixes}


def issue(number=5, state="open", body=MARK, login="github-actions[bot]", **extra):
    return {"number": number, "state": state, "body": body, "user": {"login": login}, **extra}


def body_with(gaps):
    return aw.body(gaps, {}, "uv.lock", "")


# -- the helper ---------------------------------------------------------------------------------------------------


def test_only_upgrades_and_gap_wheels_count_as_fixes():
    data = report(
        package(),
        package("nativeext", "0.3", {"linux-x86_64": {"kind": "none", "reason": "no_newer_release"}}),
        package("purewheel", "3.1", {}),
        package("filled", "1.0", {"linux-x86_64": {"kind": "gap_wheel", "wheel": "filled-1.0-cp313.whl"}}),
    )
    assert list(aw.fixed_gaps(data)) == ["armlib|musl-aarch64", "filled|linux-x86_64"]


@pytest.mark.parametrize(
    "found, before_state, expected",
    [
        (None, None, "none"),  # nothing has a fix, no issue
        ({"a|t": upgrade()}, None, "create"),
        ({}, "open", "close"),
        ({}, "closed", "none"),
        ({"a|t": upgrade()}, "open-same", "none"),  # nothing changed: no edit, though the commit did
        ({"a|t": upgrade("2.0")}, "open-same", "edit"),  # a newer release with the wheel
        ({"a|t": upgrade(), "b|t": upgrade()}, "open-same", "edit"),
        ({"a|t": upgrade()}, "closed-same", "none"),  # someone closed it: it stays closed
        ({"a|t": upgrade(), "b|t": upgrade()}, "closed-same", "reopen"),  # until a gap gets a new fix
        ({"a|t": upgrade()}, "closed-empty", "reopen"),  # closed by the run when nothing was left
    ],
)
def test_decide(found, before_state, expected):
    current = {k: {"fix": f} for k, f in (found or {}).items()}
    if before_state is None:
        existing = None
    else:
        state, _, which = before_state.partition("-")
        before = {"a|t": {"fix": upgrade()}} if which == "same" else {}
        existing = issue(state=state, body=f"{MARK}\n{aw.state_line(before)}\nbody")
    assert aw.decide(current, existing) == expected


def encoded(state: object) -> str:
    return f"{MARK}\n<!-- wheelgap-watch-state {base64.b64encode(json.dumps(state).encode()).decode()} -->"


@pytest.mark.parametrize(
    "body",
    [
        "no marker",
        f"{MARK}\n<!-- wheelgap-watch-state not!base64 -->",
        encoded([1, 2]),
        encoded({"v": 2, "gaps": {}}),
        encoded({"v": 1, "gaps": {"a": 1}}),
        None,
    ],
)
def test_a_state_someone_edited_reads_as_none(body):
    assert aw.read_state(body) == {}


def test_the_state_round_trips():
    gaps = {"armlib|musl-aarch64": {"fix": upgrade()}}
    assert aw.read_state(f"{MARK}\n{aw.state_line(gaps)}\n") == {"armlib|musl-aarch64": "upgrade 1.6.0"}


def test_only_the_tokens_own_issue_for_this_lockfile_is_picked():
    listing = [
        issue(1, login="mallory"),
        issue(2, body=f"quoting {MARK}"),
        issue(3, pull_request={"url": "x"}),
        issue(4, body="<!-- wheelgap-watch lockfile=other.lock -->"),
        issue(5, state="closed"),
        issue(6),
    ]
    assert aw.pick(listing, "github-actions[bot]", "uv.lock")["number"] == 5
    assert aw.pick(listing[:4], "github-actions[bot]", "uv.lock") is None
    assert aw.pick(listing, "mallory", "uv.lock")["number"] == 1


def test_the_body_has_the_evidence_and_no_dates():
    gaps = aw.fixed_gaps(
        report(
            package(),
            package(
                "filled",
                "1.0",
                {
                    "linux-x86_64": {
                        "kind": "gap_wheel",
                        "wheel": "filled-1.0-cp313-cp313-linux_x86_64.whl",
                        "url": "https://github.com/wheelgap/wheels/releases/download/gap-wheels/filled-1.0-cp313-cp313-linux_x86_64.whl",
                        "sha256": "a" * 64,
                    }
                },
            ),
        )
    )
    text = aw.body(gaps, {"armlib|musl-aarch64": "upgrade 1.6.0"}, "uv.lock", "9f8e7d6")
    lines = text.splitlines()
    assert lines[0] == MARK and lines[1].startswith("<!-- wheelgap-watch-state ")
    assert lines[2] == "### wheelgap: 2 gaps now have a fix"
    assert '<a href="https://pypi.org/project/armlib/1.6.0/#files">armlib 1&#46;6&#46;0&#39;s files on PyPI</a>' in text
    assert (
        '<a href="https://github.com/wheelgap/wheels/releases/download/gap-wheels/filled-1.0-cp313-cp313-linux_x86_64.whl">'
        in text
    )
    assert f"(sha256 <code>{'a' * 64}</code>)" in text
    rows = [line for line in lines if line.startswith("<tr><td>")]
    assert ["new since the last check" in row for row in rows] == [False, True]  # armlib was there last time
    assert "<p>How to fix:</p>" in text and "Gap wheels are unofficial" in text
    assert "202" not in text  # no year, so no date


NASTY = 'x"><script>|[a](b)@team#1‮'


def test_the_body_is_inert_and_links_only_plain_names():
    gaps = aw.fixed_gaps(
        report(
            package(NASTY, NASTY, {NASTY: upgrade(NASTY, gap_wheel={"wheel": NASTY, "url": f"https://x/{NASTY}"})}),
            package("g", "1", {"t": {"kind": "gap_wheel", "wheel": "g.whl", "url": "https://evil.example/g.whl"}}),
        )
    )
    text = body_with(gaps)
    for line in text.splitlines()[2:]:
        assert "<script>" not in line and "](" not in line and "@team" not in line and "‮" not in line
    # Neither the nasty name nor a gap wheel off wheelgap's index is linked: only the gap wheel note's own link.
    assert text.count("<a href=") == 1 and ac_note_link in text


def test_no_fix_left_closes_with_a_body_that_says_so():
    text = body_with({})
    assert text.splitlines()[2] == "### wheelgap: no gap has a fix right now"
    assert "so this issue is closed. The next run that finds one reopens it." in text


@pytest.mark.parametrize(
    "doc, exit_code",
    [
        ({"error": {"message": "uv.lock: no such file"}}, 2),
        ({"packages": [{"name": "a", "results": {}}]}, 0),  # no --fix
        (report(package()), 1),
        ("not json", 0),
    ],
)
def test_a_report_it_cant_trust_is_exit_2(tmp_path, doc, exit_code):
    (tmp_path / "r.json").write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
    (tmp_path / "i.json").write_text("[]", encoding="utf-8")
    argv = ["plan", "--report", str(tmp_path / "r.json"), "--exit-code", str(exit_code), "--lockfile", "uv.lock"]
    argv += ["--issues", str(tmp_path / "i.json"), "--login", "me", "--markdown", str(tmp_path / "s.md")]
    assert aw.main([*argv, "--payload", str(tmp_path / "p.json")]) == 2
    assert "The check couldn&#39;t run" in (tmp_path / "s.md").read_text(encoding="utf-8")
    assert not (tmp_path / "p.json").exists()


# -- the step -----------------------------------------------------------------------------------------------------

GH_STUB = r"""#!/bin/bash
printf '%s\n' "$*" >> "$GH_LOG"
[ "$GH_TOKEN" = "TOKEN_HERE" ] || { echo "gh: no token (HTTP 401)" >&2; exit 4; }
case "$*" in
  "api user --jq .login")
    echo "gh: Resource not accessible by integration (HTTP 403)" >&2; exit 1 ;;
  *--paginate*)
    [ -n "${GH_LIST_FAIL:-}" ] && { echo "gh: Server Error (HTTP $GH_LIST_FAIL)" >&2; exit 1; }
    printf '%s\n' "${GH_ISSUES:-[]}" ;;
  *"-X POST"* | *"-X PATCH"*)
    [ -n "${GH_WRITE_FAIL:-}" ] && { echo "gh: Forbidden (HTTP $GH_WRITE_FAIL)" >&2; exit 1; }
    for a in "$@"; do [ "$prev" = --input ] && cp "$a" "$GH_LOG.body"; prev=$a; done
    echo 12 ;;
esac
""".replace("TOKEN_HERE", TOKEN)


@pytest.fixture
def watch(tmp_path):
    if sys.platform == "win32" or not shutil.which("bash"):
        pytest.skip("the Action's step is bash, run on Linux and macOS runners")
    work = tmp_path / "work"
    work.mkdir()
    shutil.copy(FIXTURES / "head" / "uv.lock", work / "uv.lock")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, text in {**STUBS, "gh": GH_STUB}.items():
        (stubs / name).write_text(text, encoding="utf-8")
        (stubs / name).chmod(0o755)

    def go(**overrides):
        out = tmp_path / "out"
        if out.exists():
            shutil.rmtree(out)
        out.mkdir()
        env = {
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "PYTHON_REAL": sys.executable,
            "LEAK_FILE": str(out / "leaks"),
            "GH_LOG": str(out / "gh.log"),
            "PYPI_LOG": str(out / "pypi.log"),
            "RUNNER_TEMP": str(out),
            "GITHUB_ACTION_PATH": str(ROOT),
            "GITHUB_OUTPUT": str(out / "output"),
            "GITHUB_STEP_SUMMARY": str(out / "summary"),
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_SHA": "9f8e7d6" + "0" * 33,
            "WHEELGAP_WATCH": "true",
            "WHEELGAP_DRY_RUN": "false",
            "WHEELGAP_ARGS": ARGS,
            "WHEELGAP_DIST": "",
            "WHEELGAP_SUMMARY": "true",
            "WHEELGAP_COMPARE_TO": "",
            "WHEELGAP_TOKEN": TOKEN,
            "WHEELGAP_COMMENT_AUTHOR": "",
            "WHEELGAP_EVENT": "schedule",
            "STUB_RELEASES": "1",  # armlib 1.6.0 has the musl-aarch64 wheel 1.5.0 lacks
            **overrides,
        }
        script = ROOT / "scripts" / "action_watch_step.sh"
        done = subprocess.run(["bash", "-e", str(script)], cwd=work, env=env, capture_output=True, text=True)
        assert not (out / "leaks").exists(), "the token reached pipx or python"

        def read(name):
            path = out / name
            return path.read_text(encoding="utf-8") if path.exists() else ""

        return {
            "code": done.returncode,
            "log": done.stdout + done.stderr,
            "summary": read("summary"),
            "gh": read("gh.log").splitlines(),
            "sent": json.loads(read("gh.log.body")) if read("gh.log.body") else None,
        }

    go.work = work  # type: ignore[attr-defined]
    return go


def writes(r):
    return [call.split(" --input ")[0] for call in r["gh"] if " -X " in call]


def test_a_new_fix_opens_one_issue(watch):
    r = watch()
    assert r["code"] == 0, r["log"]
    assert r["gh"][1] == "api --paginate repos/o/r/issues?state=all&creator=github-actions%5Bbot%5D&per_page=100"
    assert writes(r) == ["api -X POST repos/o/r/issues"]
    assert r["sent"]["title"] == "wheelgap: 1 gap now has a fix" and "state" not in r["sent"]
    text = html.unescape(r["sent"]["body"])
    assert text.startswith(MARK + "\n")
    assert "<td><code>armlib</code></td><td><code>1.5.0</code></td><td><code>musl-aarch64</code></td>" in text
    assert "upgrade to <code>1.6.0</code> (new since the last check)" in text
    assert "::notice::wheelgap: opened issue #12" in r["log"]
    assert "1 gap has a fix (1 new since the last check), so this run opens an issue." in r["summary"]


def test_the_same_fixes_change_nothing_and_a_new_one_edits(watch):
    first = watch()
    listing = [issue(7, body=first["sent"]["body"])]
    r = watch(GH_ISSUES=json.dumps(listing))
    assert r["code"] == 0 and writes(r) == [], r["log"]
    assert "so this run changes nothing." in r["summary"]
    # The issue lists a fix the lock no longer needs: edited in place, never a second issue.
    stale = aw.state_line({"armlib|musl-aarch64": {"fix": upgrade()}, "gone|linux-x86_64": {"fix": upgrade()}})
    r = watch(GH_ISSUES=json.dumps([issue(7, body=f"{MARK}\n{stale}\nold")]))
    assert writes(r) == ["api -X PATCH repos/o/r/issues/7"] and "state" not in r["sent"]


def test_no_fix_left_closes_the_issue(watch):
    shutil.copy(FIXTURES / "base" / "uv.lock", watch.work / "uv.lock")  # armlib 1.4.0 has every wheel
    stale = aw.state_line({"armlib|musl-aarch64": {"fix": upgrade()}})
    r = watch(GH_ISSUES=json.dumps([issue(7, body=f"{MARK}\n{stale}\nold")]))
    assert r["code"] == 0 and writes(r) == ["api -X PATCH repos/o/r/issues/7"]
    assert r["sent"]["state"] == "closed" and r["sent"]["state_reason"] == "completed"
    assert "::notice::wheelgap: closed issue #7" in r["log"]
    r = watch(GH_ISSUES=json.dumps([issue(7, state="closed", body=r["sent"]["body"])]))
    assert writes(r) == []


def test_a_closed_issue_reopens_only_for_a_new_fix(watch):
    same = aw.state_line({"armlib|musl-aarch64": {"fix": upgrade()}})
    r = watch(GH_ISSUES=json.dumps([issue(7, state="closed", body=f"{MARK}\n{same}\nold")]))
    assert writes(r) == []
    r = watch(GH_ISSUES=json.dumps([issue(7, state="closed", body=f"{MARK}\n{aw.state_line({})}\nold")]))
    assert writes(r) == ["api -X PATCH repos/o/r/issues/7"] and r["sent"]["state"] == "open"


def test_a_dry_run_writes_nothing_and_shows_the_issue(watch):
    r = watch(WHEELGAP_DRY_RUN="True")
    assert r["code"] == 0 and writes(r) == []
    assert "Dry run: 1 gap has a fix (1 new since the last check), so this run would open an issue." in r["summary"]
    assert "<details><summary>The issue</summary>" in r["summary"] and MARK not in r["summary"]


@pytest.mark.parametrize(
    "overrides, says",
    [
        ({"WHEELGAP_WATCH": "yes"}, "watch must be true or false"),
        ({"WHEELGAP_DRY_RUN": "1"}, "dry-run must be true or false"),
        ({"WHEELGAP_COMPARE_TO": "base"}, "watch can't be combined with compare-to"),
        ({"WHEELGAP_DIST": "dist"}, "watch can't be combined with dist"),
        ({"WHEELGAP_LOCKDOWN": "true"}, "watch can't be combined with lockdown"),
        ({"WHEELGAP_LOCKDOWN": "True"}, "watch can't be combined with lockdown"),
        ({"WHEELGAP_EVENT": "pull_request"}, "not on pull requests"),
        ({"WHEELGAP_EVENT": "pull_request_target"}, "not on pull requests"),
        ({"WHEELGAP_ARGS": f"{ARGS} --json"}, "args can't set --json"),
        ({"WHEELGAP_ARGS": f"{ARGS} --exit-zero"}, "args can't set --json"),
        ({"WHEELGAP_ARGS": f"{ARGS} --fa=missing"}, "args can't set --json"),  # an abbreviation of --fail-on
        ({"WHEELGAP_ARGS": f"{ARGS} --exi"}, "args can't set --json"),
        ({"WHEELGAP_ARGS": f"{ARGS} --mar"}, "args can't set --json"),
        ({"WHEELGAP_ARGS": f"{ARGS} --lockdown-format env"}, "args can't set --json"),
        ({"WHEELGAP_ARGS": "-p 3.13 uv.lock"}, "args must start with the lockfile's path"),
        ({"WHEELGAP_ARGS": "nope.lock"}, "and that file must exist"),
        ({"WHEELGAP_COMMENT_AUTHOR": "my app"}, "comment-author must be a GitHub login"),
        ({"GITHUB_SERVER_URL": "http://ghe.example.com"}, "isn't an https URL"),
    ],
)
def test_refusals(watch, overrides, says):
    r = watch(**overrides)
    assert r["code"] == 2
    assert r["log"].startswith("::error::wheelgap: ") and says in r["log"].splitlines()[0]
    assert r["summary"] == "" and writes(r) == []


@pytest.mark.parametrize(
    "overrides, says",
    [
        ({"GH_LIST_FAIL": "500"}, "couldn't list this repository's issues, so none was opened (HTTP 500)"),
        ({"GH_WRITE_FAIL": "403"}, "couldn't open the issue (HTTP 403): the workflow needs permissions: issues: write"),
    ],
)
def test_a_failed_request_fails_the_step(watch, overrides, says):
    r = watch(**overrides)
    assert r["code"] == 2 and f"::error::wheelgap: {says}" in r["log"]


def test_an_option_that_only_starts_like_a_refused_one_is_passed_on(watch):
    r = watch(WHEELGAP_ARGS=f"{ARGS} --distro alpine")  # not --dist
    assert r["code"] == 0, r["log"]
    assert writes(r) == ["api -X POST repos/o/r/issues"]


def test_an_open_issue_stays_as_it_is_while_its_gaps_cant_be_looked_up():
    listed = {"armlib|musl-aarch64": {"fix": upgrade()}, "other|linux-x86_64": {"fix": upgrade()}}
    existing = issue(7, body=f"{MARK}\n{aw.state_line(listed)}\nold")
    data = report(
        package(),
        package("other", "1.0", {"linux-x86_64": {"kind": "none", "reason": "not_looked_up"}}),
    )
    current = aw.fixed_gaps(data)
    assert list(current) == ["armlib|musl-aarch64"]
    assert aw.decide(current, existing, aw.unsure_gaps(data)) == "none"
    # Nor closed when the lookup failed for all of them (the status is unknown).
    data = report(package(fixes={}, results={"musl-aarch64": "unknown"}), package("other", "1.0", {}))
    assert aw.decide(aw.fixed_gaps(data), existing, aw.unsure_gaps(data)) == "none"
    # A gap that's really gone still edits or closes it.
    data = report(package(), package("other", "1.0", {}))
    assert aw.decide(aw.fixed_gaps(data), existing, aw.unsure_gaps(data)) == "edit"
    assert aw.decide({}, existing, set()) == "close"


def test_an_apps_login_reads_only_its_own_issues(watch):
    r = watch(WHEELGAP_COMMENT_AUTHOR="my-app[bot]", GH_ISSUES=json.dumps([issue(7)]))
    assert r["gh"][0] == "api --paginate repos/o/r/issues?state=all&creator=my-app%5Bbot%5D&per_page=100"
    assert writes(r) == ["api -X POST repos/o/r/issues"]  # issue 7 is github-actions[bot]'s, not the app's


def test_the_action_routes_watch_to_its_own_step():
    text = (ROOT / "action.yml").read_text(encoding="utf-8")
    assert "      if: inputs.watch != 'false' && inputs.watch != ''\n" in text
    # The check and compare steps stand aside for watch (and watch refuses compare-to and lockdown).
    assert (
        "      if: inputs.compare-to == '' && (inputs.lockdown == 'false' || inputs.lockdown == '')"
        " && (inputs.watch == 'false' || inputs.watch == '')\n"
    ) in text
    assert (
        "      if: (inputs.compare-to != '' || (inputs.lockdown != 'false' && inputs.lockdown != ''))"
        " && (inputs.watch == 'false' || inputs.watch == '')\n"
    ) in text
    assert '      run: bash -eo pipefail "$GITHUB_ACTION_PATH/scripts/action_watch_step.sh"\n' in text


def test_gap_wheel_links_follow_wheelgaps_download_url():
    from wheelgap import gapwheels

    assert aw.GAP_WHEEL_URL.fullmatch(f"{gapwheels.DOWNLOAD}/pyyaml-6.0.3-cp315-cp315-manylinux_2_28_x86_64.whl")


# -- where a gap with no fix stands upstream (#1030) ----------------------------------------------------------------

PULL = "https://github.com/example/slowlib/pull/9"


def waiting_fix(state="pr-open", text=f"an open pull request adds this wheel: {PULL}"):
    upstream = {"state": state, "text": text, "url": PULL, "date": None, "where_to_ask": None}
    return {
        "kind": "none",
        "reason": "no_newer_release",
        "abi3_only": False,
        "build_packages": None,
        "upstream": upstream,
    }


def slowlib(state="pr-open", **kwargs):
    return package("slowlib", "2.0", {"musl-aarch64": waiting_fix(state, **kwargs)}, {"musl-aarch64": "missing"})


def plan(tmp_path, data, issues=(), *extra):
    """scripts/action_watch.py plan on a report, as the step runs it: (what it printed, the payload, the summary)."""
    (tmp_path / "fix.json").write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "issues.json").write_text(json.dumps(list(issues)), encoding="utf-8")
    script = ROOT / "scripts" / "action_watch.py"
    args = ["plan", "--report", "fix.json", "--exit-code", "0", "--lockfile", "uv.lock", "--issues", "issues.json"]
    args += ["--login", "github-actions[bot]", "--markdown", "summary.md", "--payload", "payload.json", *extra]
    done = subprocess.run([sys.executable, str(script), *args], cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    payload = json.loads((tmp_path / "payload.json").read_text(encoding="utf-8"))
    return done.stdout.strip(), payload, (tmp_path / "summary.md").read_text(encoding="utf-8")


def test_the_issue_lists_the_gaps_still_waiting_with_wheelgaps_own_line(tmp_path):
    action, payload, _ = plan(tmp_path, report(package(), slowlib()))
    assert action == "create"
    text = html.unescape(payload["body"])
    assert "<p>No fix yet, and where each wheel stands upstream:</p>" in text
    assert (
        "<li><code>slowlib</code> <code>2.0</code> for <code>musl-aarch64</code>: "
        f"an open pull request adds this wheel: {PULL}</li>"
    ) in text
    assert payload["title"] == "wheelgap: 1 gap now has a fix"  # the count is still of gaps with a fix
    assert aw.read_upstream(payload["body"]) == {"slowlib|musl-aarch64": "pr-open"}
    assert aw.read_state(payload["body"]) == {"armlib|musl-aarch64": "upgrade 1.6.0"}


def test_a_dry_run_shows_the_line(tmp_path):
    action, _, summary = plan(tmp_path, report(package(), slowlib()), (), "--dry-run")
    assert action == "create"
    assert "Dry run: 1 gap has a fix" in summary and "would open an issue" in summary
    assert f"an open pull request adds this wheel: {PULL}" in html.unescape(summary)


def test_a_state_that_moves_edits_the_open_issue_and_the_same_state_does_not(tmp_path):
    _, first, _ = plan(tmp_path, report(package(), slowlib("requested", text="an open issue asks for this wheel: x")))
    listing = [issue(7, body=first["body"])]
    # the same state: nothing is written
    action, _, summary = plan(
        tmp_path, report(package(), slowlib("requested", text="an open issue asks for this wheel: x")), listing
    )
    assert action == "none" and "changes nothing" in summary
    # the pull request opened: the issue is edited in place, with no state change and nothing that pings
    action, edited, _ = plan(tmp_path, report(package(), slowlib("pr-open")), listing)
    assert action == "edit 7"
    assert set(edited) == {"title", "body"}
    assert "an open pull request adds this wheel" in html.unescape(edited["body"])
    assert "@" not in edited["body"]
    assert aw.read_upstream(edited["body"]) == {"slowlib|musl-aarch64": "pr-open"}
    # merged, then released: each is one more quiet edit, and a released gap has no line left
    listing = [issue(7, body=edited["body"])]
    merged = "a change that adds this wheel was merged but isn't released yet: " + PULL
    action, edited, _ = plan(tmp_path, report(package(), slowlib("merged-unreleased", text=merged)), listing)
    assert action == "edit 7" and merged in html.unescape(edited["body"])
    action, edited, _ = plan(
        tmp_path, report(package(), slowlib("released", text=None)), [issue(7, body=edited["body"])]
    )
    assert action == "edit 7"
    assert "No fix yet" not in edited["body"] and "slowlib" not in edited["body"]
    assert aw.read_upstream(edited["body"]) == {"slowlib|musl-aarch64": "released"}


def test_an_issue_from_before_gets_the_lines_on_its_next_run(tmp_path):
    old = aw.body({"armlib|musl-aarch64": package_entry()}, {}, "uv.lock", "")
    assert aw.read_upstream(old) == {}
    action, edited, _ = plan(tmp_path, report(package(), slowlib()), [issue(7, body=old)])
    assert action == "edit 7" and "No fix yet, and where each wheel stands upstream" in edited["body"]


def package_entry():
    return {"name": "armlib", "version": "1.5.0", "target": "musl-aarch64", "status": "source", "fix": upgrade()}


def test_waiting_gaps_alone_never_open_reopen_or_close_an_issue(tmp_path):
    only_waiting = report(slowlib())
    action, _, summary = plan(tmp_path, only_waiting)
    assert action == "none" and "0 gaps have a fix" in summary
    closed = aw.body({}, {}, "uv.lock", "")
    action, _, _ = plan(tmp_path, only_waiting, [issue(7, state="closed", body=closed)])
    assert action == "none"
    # an open issue whose last fix went away is closed as before, and its closing body lists nothing
    opened = aw.body({"armlib|musl-aarch64": package_entry()}, {}, "uv.lock", "", aw.waiting_gaps(only_waiting))
    action, payload, _ = plan(tmp_path, only_waiting, [issue(7, body=opened)])
    assert action == "close 7" and payload["state"] == "closed"
    assert "slowlib" not in payload["body"] and aw.read_upstream(payload["body"]) == {}


def test_a_run_with_no_upstream_state_at_all_leaves_the_issue_as_it_is(tmp_path):
    """The feed couldn't be read: that isn't "every state is gone", so nothing is edited on its account."""
    _, first, _ = plan(tmp_path, report(package(), slowlib()))
    bare = package(
        "slowlib", "2.0", {"musl-aarch64": {"kind": "none", "reason": "no_newer_release"}}, {"musl-aarch64": "missing"}
    )
    action, _, _ = plan(tmp_path, report(package(), bare), [issue(7, body=first["body"])])
    assert action == "none"


def test_what_the_report_says_about_upstream_is_untrusted_too():
    hostile = "</li><script>alert(1)</script> @everyone <a href='https://evil.example'>x</a>"
    waiting = aw.waiting_gaps(report(slowlib(text=hostile)))
    text = "\n".join(aw.waiting_lines(waiting))
    assert "<script" not in text and "<a " not in text and "@everyone" not in text
    assert aw.waiting_gaps(report(slowlib("abandoned"))) == {}  # a state wheelgap doesn't write
    assert (
        aw.waiting_gaps(report(package("slowlib", "2.0", {"musl-aarch64": {"kind": "none", "upstream": "soon"}}))) == {}
    )
    # a fix that isn't "none" has no upstream line, whatever it carries
    assert aw.waiting_gaps(report(package(fixes={"musl-aarch64": upgrade(upstream=waiting_fix()["upstream"])}))) == {}


@pytest.mark.parametrize(
    "marker_state", [{"v": 1, "gaps": {}, "upstream": {"a|b": "soon"}}, {"v": 1, "gaps": {}, "upstream": []}]
)
def test_an_upstream_state_someone_edited_reads_as_none(marker_state):
    line = "<!-- wheelgap-watch-state " + base64.b64encode(json.dumps(marker_state).encode()).decode() + " -->"
    assert aw.read_upstream(f"{MARK}\n{line}\n") == {}


def test_the_waiting_list_is_capped():
    packages = [slowlib() | {"name": f"slow{k}"} for k in range(aw.MAX_WAITING + 10)]
    waiting = aw.waiting_gaps(report(*packages))
    lines = aw.waiting_lines(*aw.shortened(waiting, aw.MAX_WAITING - 1))
    assert sum(line.startswith("<li>") for line in lines) == aw.MAX_WAITING
    assert "<li>and 11 more</li>" in lines


# -- the waiting list gives way to the fixes when the issue would be too long (#1056) ------------------------------

LONG = "x" * 1500  # a long upstream line: escaped whole, so 50 of them are tens of kilobytes


def waiting_package(k, text=None):
    return package(
        f"slow{k}", "2.0", {"musl-aarch64": waiting_fix(text=text or f"{LONG} {k}")}, {"musl-aarch64": "missing"}
    )


def fix_packages(n):
    """n gaps with a fix, each with a how line of its own, so the fixes table alone comes near the limit."""
    return [
        package(f"fixed{k}", "1.0", {"musl-aarch64": upgrade(how=f"run uv lock {'y' * 400} {k}")}) for k in range(n)
    ]


def near_the_limit():
    """As many fixes as fit with room to spare, and 50 long waiting gaps on top."""
    n = 1
    while len(aw.body(aw.fixed_gaps(report(*fix_packages(n + 10))), {}, "uv.lock", "")) < aw.ac.MAX_COMMENT - 8_000:
        n += 10
    return report(*fix_packages(n), *(waiting_package(k) for k in range(50)))


def test_a_long_waiting_list_is_shortened_instead_of_failing(tmp_path):
    data = near_the_limit()
    full = aw.body(aw.fixed_gaps(data), {}, "uv.lock", "", aw.waiting_gaps(data))
    assert len(full) > aw.ac.MAX_COMMENT, "the control: the whole list would not fit"
    action, payload, _ = plan(tmp_path, data)
    assert action == "create"
    assert len(payload["body"]) <= aw.ac.MAX_COMMENT
    text = html.unescape(payload["body"])
    assert text.count("<td><code>fixed") == len(aw.fixed_gaps(data))  # every fix is still listed
    shown = aw.read_upstream(payload["body"])
    assert 0 < len(shown) < 50
    assert f"<li>and {50 - len(shown)} more</li>" in text
    assert aw.read_upstream_more(payload["body"]) == 50 - len(shown)


def test_the_same_shortened_list_makes_no_second_edit(tmp_path):
    data = near_the_limit()
    _, first, _ = plan(tmp_path, data)
    action, _, summary = plan(tmp_path, data, [issue(7, body=first["body"])])
    assert action == "none" and "changes nothing" in summary


def test_a_list_that_cannot_fit_at_all_is_left_out(tmp_path, monkeypatch):
    data = report(*fix_packages(3), *(waiting_package(k) for k in range(5)))
    without = aw.body(aw.fixed_gaps(data), {}, "uv.lock", "")
    monkeypatch.setattr(aw.ac, "MAX_COMMENT", len(without) + 60)  # room for the fixes and not one waiting line
    action, payload, _ = plan_in_process(tmp_path, data)
    assert action == "create"
    assert aw.WAITING_HEAD not in payload["body"]
    assert aw.read_upstream(payload["body"]) == {} and aw.read_upstream_more(payload["body"]) == 0


def test_the_fixes_alone_too_long_is_still_exit_2(tmp_path, monkeypatch):
    data = report(*fix_packages(3), waiting_package(0))
    monkeypatch.setattr(aw.ac, "MAX_COMMENT", 200)
    code, _ = run_in_process(tmp_path, data)
    assert code == 2


def test_a_shorter_list_than_last_time_edits_the_issue(tmp_path):
    data = report(package(), *(waiting_package(k, text=f"short {k}") for k in range(60)))
    _, first, _ = plan(tmp_path, data)
    assert aw.read_upstream_more(first["body"]) == 60 - (aw.MAX_WAITING - 1)
    fewer = report(package(), *(waiting_package(k, text=f"short {k}") for k in range(55)))
    action, edited, _ = plan(tmp_path, fewer, [issue(7, body=first["body"])])
    assert action == "edit 7" and "<li>and 6 more</li>" in edited["body"]


# -- a run that can't read the feed keeps the list the issue had ------------------------------------------------------


def no_upstream(pkg):
    """The same package as the feed couldn't say anything about it: a no-fix cell with no upstream key."""
    return {**pkg, "fix": {t: {k: v for k, v in f.items() if k != "upstream"} for t, f in pkg["fix"].items()}}


def test_an_edit_for_a_fix_keeps_the_list_when_the_feed_was_not_read(tmp_path):
    _, first, _ = plan(tmp_path, report(package(), slowlib()))
    assert aw.WAITING_HEAD in first["body"]
    another = package("other", "1.0", {"linux-x86_64": upgrade("2.0")}, {"linux-x86_64": "source"})
    action, edited, _ = plan(
        tmp_path, report(package(), another, no_upstream(slowlib())), [issue(7, body=first["body"])]
    )
    assert action == "edit 7"  # a new fix: the issue is edited ...
    assert f"an open pull request adds this wheel: {PULL}" in html.unescape(edited["body"])  # ... and keeps the list
    assert aw.read_upstream(edited["body"]) == aw.read_upstream(first["body"])
    # and the next run with the feed back and the same state is no change
    action, _, _ = plan(tmp_path, report(package(), another, slowlib()), [issue(7, body=edited["body"])])
    assert action == "none"


def test_a_list_someone_edited_is_not_carried_over(tmp_path):
    _, first, _ = plan(tmp_path, report(package(), slowlib()))
    head = aw.WAITING_HEAD + "\n<ul>\n"
    assert head in first["body"]
    tampered = first["body"].replace(head, head + "<li><a href='https://evil.example'>x</a></li>\n", 1)
    another = package("other", "1.0", {"linux-x86_64": upgrade("2.0")}, {"linux-x86_64": "source"})
    _, edited, _ = plan(tmp_path, report(package(), another, no_upstream(slowlib())), [issue(7, body=tampered)])
    assert "evil.example" not in edited["body"]
    assert aw.WAITING_HEAD not in edited["body"] and aw.read_upstream(edited["body"]) == {}


def plan_in_process(tmp_path, data, issues=()):
    code, out = run_in_process(tmp_path, data, issues)
    assert code == 0
    payload = json.loads((tmp_path / "payload.json").read_text(encoding="utf-8"))
    return out, payload, (tmp_path / "summary.md").read_text(encoding="utf-8")


def run_in_process(tmp_path, data, issues=()):
    """action_watch.plan in this process, so a monkeypatched limit applies."""
    import contextlib
    import io

    (tmp_path / "fix.json").write_text(json.dumps(data), encoding="utf-8")
    (tmp_path / "issues.json").write_text(json.dumps(list(issues)), encoding="utf-8")
    args = ["plan", "--report", str(tmp_path / "fix.json"), "--exit-code", "0", "--lockfile", "uv.lock"]
    args += ["--issues", str(tmp_path / "issues.json"), "--login", "github-actions[bot]"]
    args += ["--markdown", str(tmp_path / "summary.md"), "--payload", str(tmp_path / "payload.json")]
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = aw.main(args)
    return code, out.getvalue().strip()


def test_a_gap_that_got_a_fix_drops_the_carried_list(tmp_path):
    # The only waiting gap is released with a wheel: waiting is empty because it's fixed, not because the feed failed.
    _, first, _ = plan(tmp_path, report(package(), slowlib()))
    assert aw.WAITING_HEAD in first["body"]
    fixed = package("slowlib", "2.0", {"musl-aarch64": upgrade("2.1")}, {"musl-aarch64": "missing"})
    action, edited, _ = plan(tmp_path, report(package(), fixed), [issue(7, body=first["body"])])
    assert action == "edit 7"
    assert aw.WAITING_HEAD not in edited["body"] and aw.read_upstream(edited["body"]) == {}


def test_a_gap_that_left_the_lockfile_drops_the_carried_list(tmp_path):
    _, first, _ = plan(tmp_path, report(package(), slowlib()))
    another = package("other", "1.0", {"linux-x86_64": upgrade("2.0")}, {"linux-x86_64": "source"})
    action, edited, _ = plan(tmp_path, report(package(), another), [issue(7, body=first["body"])])
    assert action == "edit 7" and aw.WAITING_HEAD not in edited["body"]


def test_a_list_of_only_and_n_more_keeps_its_count_in_the_marker():
    assert aw.read_upstream_more(aw.state_line(aw.fixed_gaps(report(package())), {}, 7)) == 7
    current = aw.fixed_gaps(report(package()))
    old = issue(7, body=aw.body(current, {}, "uv.lock", "", {}, 5))
    assert aw.read_upstream_more(old["body"]) == 5
    assert aw.decide(current, old, set(), {}, 7) == "edit"  # "and 5 more" became "and 7 more"
    assert aw.decide(current, old, set(), {}, 5) == "none"
    assert aw.decide(current, old, set(), {}, 0) == "none"  # nothing this time reads as a feed that wasn't read
