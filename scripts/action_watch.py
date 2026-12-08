"""The GitHub Action's watch input (#969): one issue in the repository that lists the gaps that now have a fix.

    python3 scripts/action_watch.py plan --report fix.json --exit-code 0 --lockfile uv.lock --issues issues.json \\
        --login 'github-actions[bot]' --head 9f8e7d6... --markdown summary.md --payload issue.json [--dry-run]

It prints what the step should do, `create`, `edit ID`, `reopen ID`, `close ID` or `none`, and writes the issue's JSON
body for GitHub's issues API to --payload (its title, body and state) and what happened to --markdown for the job
summary. It exits 2, printing nothing, when it can't be sure: a report it can't read, or an exit code that disagrees.

The Action runs this with the runner's own Python, like action_compare.py, whose escaping it uses: it only imports
the standard library and that file, never wheelgap.

- The input is `wheelgap --fix --json --exit-zero` on the lockfile: by package, each gap target's `fix`. A gap "has a
  fix" when that's an official upgrade or a gap wheel; its key is the package's normalised name and the target.
- The issue is the first one in --issues (`gh api --paginate` output, the token's own issues) opened by --login,
  that isn't a pull request and whose body starts with this lockfile's marker. No other issue, and no comment, is
  ever written.
- The issue keeps the last run's state (each key and its fix) in a second hidden marker, base64 JSON, so nothing is
  committed. A body someone edited into anything else reads as no state.
- No gap has a fix: an open issue is closed (its body says so), else nothing. Some do: no issue, so one is opened; an
  open issue is edited when the set changed; a closed one is reopened only when a gap has a fix it didn't have when the
  issue was closed, so a person's closing stands until there's something new.
- A gap the open issue lists that this run couldn't answer for (its releases weren't looked up, or its status is
  `unknown`) leaves the issue as it is: a lookup that failed once mustn't close it, or drop a fix that's still there.
- Each row carries the evidence for its fix, never a date: the release's files on PyPI, or the gap wheel's download
  URL and its sha256.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import action_compare as ac  # noqa: E402

MARKER = "<!-- wheelgap-watch lockfile={} -->"
STATE = re.compile(r"^<!-- wheelgap-watch-state ([A-Za-z0-9+/]*={0,2}) -->$", re.MULTILINE)
MAX_ROWS = 100  # table rows; past that, a count
# gapwheels.DOWNLOAD: where every gap wheel's `url` points.
GAP_WHEEL_URL = re.compile(r"https://github\.com/wheelgap/wheels/releases/download/gap-wheels/[A-Za-z0-9_.%+!-]+\.whl")
SHA256 = re.compile(r"[0-9a-f]{64}")
WHAT_FIXES = ("upgrade", "gap_wheel")
FOOTER = (
    "<p>A scheduled wheelgap run keeps this issue up to date: it edits it as fixes come and go, and closes it when no "
    "gap with a fix is left. It never comments.</p>"
)


def marker(lockfile: str) -> str:
    """As action_compare.marker: the path percent-encoded, `-` included, so it can't close the HTML comment."""
    return MARKER.format(quote(lockfile, safe="/._").replace("-", "%2D"))


def normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def gap_key(name: str, target: str) -> str:
    return f"{normalise(name)}|{target}"


def fix_summary(fix: dict) -> str:
    """What the state remembers of a fix: its kind and the release or wheel it names."""
    what = fix.get("version") if fix.get("kind") == "upgrade" else fix.get("wheel")
    return f"{fix.get('kind')} {what}"


def load(path: str, exit_code: int) -> tuple[dict | None, str]:
    """wheelgap's --json report when it and the exit code agree (--exit-zero: 0), else None and why not (escaped)."""
    check = "<code>wheelgap --fix --json</code>"
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None, f"{check} exited {int(exit_code)} without a report; the log says why."
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        return None, f"{check} couldn't check it: {ac.code(data['error'].get('message', '?'), ac.MAX_MESSAGE)}"
    if not isinstance(data, dict) or not isinstance(data.get("packages"), list) or exit_code != 0:
        return None, f"{check} exited {int(exit_code)} and printed something other than its report."
    for pkg in data["packages"]:
        if not (
            isinstance(pkg, dict)
            and isinstance(pkg.get("name"), str)
            and isinstance(pkg.get("results"), dict)
            and isinstance(pkg.get("fix"), dict)  # --fix gives every package one, {} when it has no gap
        ):
            return None, f"{check} printed a report without --fix&#39;s answers."
    return data, ""


def fixed_gaps(data: dict) -> dict[str, dict]:
    """By key, each gap the report has an official upgrade or a gap wheel for, in the report's order."""
    out: dict[str, dict] = {}
    for pkg in data["packages"]:
        for target, fix in pkg["fix"].items():
            if isinstance(target, str) and isinstance(fix, dict) and fix.get("kind") in WHAT_FIXES:
                out.setdefault(
                    gap_key(pkg["name"], target),
                    {
                        "name": pkg["name"],
                        "version": pkg.get("version"),
                        "target": target,
                        "status": pkg["results"].get(target),
                        "fix": fix,
                    },
                )
    return out


def unsure_gaps(data: dict) -> set[str]:
    """Keys this run can't answer for: a gap whose releases weren't looked up, or a target whose status is unknown."""
    out: set[str] = set()
    for pkg in data["packages"]:
        for target, fix in pkg["fix"].items():
            if isinstance(fix, dict) and fix.get("kind") == "none" and fix.get("reason") == "not_looked_up":
                out.add(gap_key(pkg["name"], str(target)))
        for target, status in pkg["results"].items():
            if status == "unknown":
                out.add(gap_key(pkg["name"], str(target)))
    return out


def read_state(body: object) -> dict[str, str]:
    """The last run's gaps with a fix, from the issue's state marker; {} for anything but what this file wrote."""
    if not isinstance(body, str) or not (found := STATE.search(body)):
        return {}
    try:
        state = json.loads(base64.b64decode(found.group(1), validate=True).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return {}
    gaps = state.get("gaps") if isinstance(state, dict) and state.get("v") == 1 else None
    if not isinstance(gaps, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in gaps.items()):
        return {}
    return gaps


def state_line(gaps: dict[str, dict]) -> str:
    state = {"v": 1, "gaps": {key: fix_summary(entry["fix"]) for key, entry in gaps.items()}}
    encoded = base64.b64encode(json.dumps(state, sort_keys=True).encode("utf-8")).decode("ascii")
    return f"<!-- wheelgap-watch-state {encoded} -->"


def pick(listing: list, login: str, lockfile: str) -> dict | None:
    """This lockfile's issue: the first by `login`, not a pull request, whose body starts with the marker."""
    start = marker(lockfile)
    for issue in listing:
        if not isinstance(issue, dict) or not isinstance(issue.get("number"), int) or "pull_request" in issue:
            continue
        user, body = issue.get("user"), issue.get("body")
        author = user.get("login") if isinstance(user, dict) else None
        if isinstance(author, str) and author.lower() == login.lower() and isinstance(body, str):
            if body.startswith(start) and issue.get("state") in ("open", "closed"):
                return issue
    return None


def decide(current: dict[str, dict], issue: dict | None, unsure: set[str] | frozenset[str] = frozenset()) -> str:
    """What to do with the issue: create, edit, reopen, close or none. `unsure`: keys this run can't answer for."""
    now = {key: fix_summary(entry["fix"]) for key, entry in current.items()}
    if issue is None:
        return "create" if now else "none"
    before = read_state(issue.get("body"))
    if issue["state"] == "open":
        if (set(before) - set(now)) & unsure:
            return "none"  # a gap it lists couldn't be looked up this time: keep it, rather than say it's gone
        if not now:
            return "close"
        return "edit" if now != before else "none"
    # Closed: by this run when nothing was left, or by a person. Either way, only something new reopens it.
    return "reopen" if set(now) - set(before) else "none"


def evidence(entry: dict) -> str:
    """Where the fix was found: a link built only from plain names, else the name in <code>."""
    fix = entry["fix"]
    if fix.get("kind") == "upgrade":
        name, version = ac.plain(entry["name"], re.compile(ac.NAME)), ac.plain(fix.get("version"))
        if name and version:
            url = f"https://pypi.org/project/{quote(normalise(name), safe='')}/{quote(version, safe='')}/#files"
            text = f"{ac.esc(name)} {ac.esc(version)}&#39;s files on PyPI"
            out = f'<a href="{url}">{text}</a>'
        else:
            out = f"{ac.code(entry['name'])} {ac.code(fix.get('version'))} on PyPI"
        wheel = fix.get("gap_wheel")
        if isinstance(wheel, dict):
            out += f"; fallback: {gap_wheel_evidence(wheel)}"
        return out
    return gap_wheel_evidence(fix)


def gap_wheel_evidence(wheel: dict) -> str:
    url, sha = wheel.get("url"), wheel.get("sha256")
    name = ac.code(wheel.get("wheel"))
    shown = f'<a href="{url}">{name}</a>' if isinstance(url, str) and GAP_WHEEL_URL.fullmatch(url) else name
    if isinstance(sha, str) and SHA256.fullmatch(sha):
        shown += f" (sha256 {ac.code(sha)})"
    return f"{shown}, one of wheelgap&#39;s gap wheels"


def title(n: int) -> str:
    if not n:
        return "wheelgap: no gap has a fix right now"
    return f"wheelgap: {n} gap{'s' * (n != 1)} now {'has' if n == 1 else 'have'} a fix"


def body(current: dict[str, dict], previous: dict[str, str], lockfile: str, head: str) -> str:
    """The issue's body, markers first; the rest inert HTML, as action_compare.py writes its report."""
    at = f" at {ac.code(head)}" if head else ""
    out = [marker(lockfile), state_line(current), f"### {title(len(current))}", ""]  # fixed text and a count
    if not current:
        out += [
            f"<p>Checked {ac.code(lockfile)}{at}. No gap in it has a fix right now, so this issue is closed. The "
            "next run that finds one reopens it.</p>",
            "",
            FOOTER,
        ]
        return "\n".join(out)
    out += [
        f"<p>Checked {ac.code(lockfile)}{at}. These gaps (a build from source, or no install at all) now have a way "
        "out: an official release with a wheel for the target, or else an unofficial gap wheel.</p>",
        "",
        "<table>",
        "<tr><th>Package</th><th>Locked</th><th>Target</th><th>Status</th><th>Fix</th><th>Evidence</th></tr>",
    ]
    rows = []
    for key, entry in current.items():
        status = entry["status"]
        shown = ac.CELLS[status] if isinstance(status, str) and status in ac.CELLS else ac.code(status)
        version = ac.code(entry["version"]) if isinstance(entry["version"], str) else "?"
        new = " (new since the last check)" if key not in previous else ""
        rows.append(
            f"<tr><td>{ac.code(entry['name'])}</td><td>{version}</td><td>{ac.code(entry['target'])}</td>"
            f"<td>{shown}</td><td>{ac.fix_cell(entry['fix'])}{new}</td><td>{evidence(entry)}</td></tr>"
        )
    if len(rows) > MAX_ROWS:
        rows = [*rows[: MAX_ROWS - 1], f'<tr><td colspan="6">and {len(rows) - MAX_ROWS + 1} more rows</td></tr>']
    out += [*rows, "</table>"]
    hows: dict[str, str] = {}
    gap_wheels = False
    for entry in current.values():
        fix = entry["fix"]
        how = fix.get("how")
        if fix.get("kind") == "upgrade" and isinstance(how, str) and how not in hows:
            hows[how] = ac.how_html(how, fix.get("how_parts"))
        gap_wheels = gap_wheels or fix.get("kind") == "gap_wheel" or isinstance(fix.get("gap_wheel"), dict)
    items = [f"<li>{shown}</li>" for shown in hows.values()]
    if hows:
        items.append(f"<li>{ac.esc(ac.RESOLVE_NOTE)}</li>")
    if gap_wheels:
        items.append(f"<li>{ac.GAP_WHEEL_NOTE}</li>")
    if items:
        out += ["", "<p>How to fix:</p>", "<ul>", *items, "</ul>"]
    out += ["", FOOTER]
    return "\n".join(out)


WORDS = {
    "create": ("opens an issue", "would open an issue"),
    "edit": ("edits issue #{}", "would edit issue #{}"),
    "reopen": ("reopens issue #{}", "would reopen issue #{}"),
    "close": ("closes issue #{}", "would close issue #{}"),
    "none": ("changes nothing", "would change nothing"),
}


def run(args: argparse.Namespace) -> int:
    head = args.head if ac.SHA.match(args.head) else ""
    data, problem = load(args.report, args.exit_code)
    if data is None:
        with open(args.markdown, "w", encoding="utf-8") as f:
            f.write(f"### wheelgap watch\n\n<p>The check couldn&#39;t run: {problem}</p>\n")
        print("wheelgap: watch couldn't check the lockfile; the job summary and the log above say why.")
        return 2
    with open(args.issues, encoding="utf-8") as f:
        issue = pick(ac.comments(f.read()), args.login, args.lockfile)
    current = fixed_gaps(data)
    unsure = unsure_gaps(data)
    action = decide(current, issue, unsure)
    previous = read_state(issue.get("body")) if issue is not None else {}
    text = body(current, previous, args.lockfile, head[:7])
    if len(text) > ac.MAX_COMMENT:
        print("wheelgap: watch: the issue would be too long for GitHub; the log has the check.")
        return 2
    payload: dict[str, object] = {"title": title(len(current)), "body": text}
    if action == "reopen":
        payload["state"] = "open"
    elif action == "close":
        payload["state"], payload["state_reason"] = "closed", "completed"
    with open(args.payload, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    number = issue["number"] if issue is not None else None
    said = WORDS[action][1 if args.dry_run else 0].format(number)
    n, new = len(current), len(set(current) - set(previous))
    found = f"{n} gap{'s' * (n != 1)} {'has' if n == 1 else 'have'} a fix ({new} new since the last check)"
    summary = [
        "### wheelgap watch",
        "",
        f"<p>{'Dry run: ' if args.dry_run else ''}{found}, so this run {said}.</p>",
    ]
    if issue is not None and action == "none" and (set(read_state(issue.get("body"))) - set(current)) & unsure:
        summary += [
            "",
            "<p>Some gaps the issue lists couldn&#39;t be looked up this time (the log says why), so it&#39;s left as "
            "it is until a run can.</p>",
        ]
    if action != "none" or args.dry_run:
        summary += ["", "<details><summary>The issue</summary>", "", text.split("\n", 2)[2], "", "</details>"]
    with open(args.markdown, "w", encoding="utf-8") as f:
        f.write("\n".join(summary) + "\n")
    print(f"wheelgap: watch: {found}; this run {said}.", file=sys.stderr)
    print(f"{action} {number}" if action in ("edit", "reopen", "close") else action)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    w = sub.add_parser("plan", help="print what to do with the issue, and write its body")
    w.add_argument("--report", required=True, help="what `wheelgap --fix --json --exit-zero` printed")
    w.add_argument("--exit-code", type=int, default=2, help="its exit code")
    w.add_argument("--lockfile", required=True)
    w.add_argument("--issues", required=True, help="what `gh api --paginate` printed for the token's issues")
    w.add_argument("--login", required=True, help="the token's identity: only its issue is written")
    w.add_argument("--head", default="", help="the commit checked, shown in the issue")
    w.add_argument("--markdown", required=True, help="write the job summary's part here")
    w.add_argument("--payload", required=True, help="write the issues API's JSON body here")
    w.add_argument("--dry-run", action="store_true", help="say what the step would do; it writes nothing")
    args = p.parse_args(argv)
    try:
        return run(args)
    except Exception as e:  # never a traceback in the log: it could quote the lockfile's text
        print(f"wheelgap: the watch helper failed ({type(e).__name__})", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
