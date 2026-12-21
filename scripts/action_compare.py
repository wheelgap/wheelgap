"""The GitHub Action's compare-to helper (#201): the job summary, the PR comment, and safe log lines.

    python3 scripts/action_compare.py report --diff-json diff.json --exit-code 1 --lockfile uv.lock \\
        --base 1a2b3c4 --base-branch --head 9f8e7d6 --markdown report.md --payload comment.json
    python3 scripts/action_compare.py pick --comments comments.json --login 'github-actions[bot]' --lockfile uv.lock
    python3 scripts/action_compare.py log diff.err

The Action runs this with the runner's own Python, not wheelgap's, so it uses only the standard library and
doesn't import wheelgap.

- `report` writes the Markdown report (for $GITHUB_STEP_SUMMARY) and, with --payload, the JSON body for GitHub's
  comment API: the same report under a hidden marker that names the lockfile (--comment-markdown writes that body as
  Markdown too). When `wheelgap diff --fix` gave a `fix` for a cell, the table has a Fix column (an upgrade, an
  unofficial gap wheel, or none and why) and a "How to fix" list after it with the `how` of each upgrade. Its exit
  code is the step's result: 0 only when `wheelgap diff` exited 0 with a valid report listing nothing, 1 when it
  exited 1 with a valid report listing something, and 2 for anything else (no report, an error, or an exit code that
  disagrees with the report), so the step never passes on a guess.
  Targets `wheelgap diff` didn't compare (its `not_compared`: a Python a lockfile's requires-python leaves out) are
  listed after the counts with the reason, and never count as worse. A Python only the new lockfile leaves out is one
  the change dropped: its paragraph leads with "This change drops Python X.Y support", and the log gets a
  `::warning::` line naming only that version (checked to be one, never other text from the report).
  Gaps `wheelgap diff` didn't count (its `not_counted`, #808: every install that needs them already needed a package
  with no wheel or sdist on that target, its `blocked_targets`) get one paragraph per target after that, naming them in
  a collapsed list, and never count as worse either; a comment whose only gaps are those isn't marked "Resolved.".
- `pick` prints the id of this lockfile's comment from `gh api --paginate` output: the first one by `--login`
  (the token's own identity) whose body starts with the marker. Anyone else's comment is never edited.
- `log` copies wheelgap's stderr to stdout with anything the Actions runner would run as a workflow command
  defused: a line whose first non-blank text is `::`, and `##[` anywhere.
- `lockdown-mode` prints `plan` or `gate` for the Action's `lockdown` input (#922): what the check's
  `lockdown_gate` (wheelgap's --json, asked for through _WHEELGAP_ACTION_LOCKDOWN) says about the input's build
  settings, so the step knows whether to ask `wheelgap lockdown` for the plan. Nothing for anything else.
- `lockdown` writes the report, comment and log lines for `lockdown: true` without compare-to: the plan while the
  project has no build settings (never a failure), else the gate (`--fail-on missing`): each package the settings
  refuse to build, and the `no-binary-package` line (or pip's `--no-binary` lines) that would allow the ones that
  can be allowed exactly. `report` takes the same two files with compare-to, and adds them to the comparison: when
  the change edits the build settings (diff's `build_settings`, each side's own), every build is checked against the
  new ones, so the gate's result counts too; when it doesn't, the comparison alone decides, as without lockdown.

`report` also prints, after the counts, one `::error` annotation per package that got worse or is new with gaps, on its
line (`file` and `line` in the report: the lockfile, or a file it includes) as the plain check's annotations are, naming
the package, its version and targets. A name or version is printed only when it's plain package text (letters, digits
and `._/+!-`), else the annotation says "A package" (or leaves the version out), and the whole line is escaped as
workflow command data either way.

Package names, versions and wheelgap's messages come from the pull request. They reach the log only through `log` and
those annotations, and the report escapes them: every character but ASCII letters, digits, spaces and `-` becomes an
HTML character reference, inside `<code>` in a raw HTML block. Markdown doesn't parse an HTML block, so nothing can
become a table cell, a link or emphasis, and GitHub doesn't turn text inside `<code>` into @mentions or issue links.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import quote

# As wheelgap's own text output shows each status (check.CELL; a test keeps the two in step).
CELLS = {
    "wheel": "✓",
    "source": "● source",
    "missing": "✗ missing",
    "unknown": "? unknown",
    "n/a": "–",
    "bundled": "✓ bundled",
}
MAX_ESCAPED = 400  # characters of one escaped name, version or target
MAX_MESSAGE = 2_000  # characters of an escaped error message
MAX_COMMENT = 65_536  # GitHub refuses longer comments
MAX_UNCHECKED = 20  # names listed as unchecked
MARKER = "<!-- wheelgap-compare lockfile={} -->"
LOCKDOWN_MARKER = "<!-- wheelgap-lockdown lockfile={} -->"  # lockdown: true without compare-to
# fix.REASON_TEXT and fix.RESOLVE_NOTE, as --fix words them (a test keeps them in step).
FIX_REASONS = {
    "no_newer_release": "no newer release has a wheel",
    "sdist_only": "publishes no wheel for any Python or platform, only its sdist (every install builds it)",
    "loses_wheel": "every newer release with a wheel drops one it has elsewhere",
    "uv_may_fork": "every newer release with a wheel drops one it has on another Python",
    "no_binary": "--no-binary, so pip uses no wheel for it",
    "held_back": "another package's requirement on it rules out the newer release with a wheel",
}
RESOLVE_NOTE = "wheelgap doesn't resolve dependencies: the rest of them must allow these releases."
GAP_WHEEL_NOTE = (
    "Gap wheels are unofficial: built by wheelgap from the PyPI sdist, not by the package's maintainers "
    '(<a href="https://wheelgap.github.io/wheelgap/recipes/#installing-from-the-gap-wheel-index">how to use them</a>).'
)
SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
PYTHON = re.compile(r"[0-9]{1,2}\.[0-9]{1,3}t?")  # a target Python as wheelgap labels it: 3.13, 3.14t


def esc(text: object, limit: int = MAX_ESCAPED) -> str:
    """`text` as inert HTML of at most `limit` characters (then `…`): letters, digits, spaces and `-` as they
    are, everything else as `&#N;`. Control and format characters (line breaks, bidi overrides) are shown as
    `\\uXXXX` instead, so they can't reorder or split what's around them."""
    out: list[str] = []
    size = 0
    for ch in str(text):
        if ch.isascii() and (ch.isalnum() or ch in " -"):
            piece = ch
        elif unicodedata.category(ch).startswith("C"):
            piece = "".join(f"&#{ord(c)};" for c in f"\\u{ord(ch):04x}")
        else:
            piece = f"&#{ord(ch)};"
        if size + len(piece) > limit:
            out.append("…")
            break
        out.append(piece)
        size += len(piece)
    return "".join(out)


def code(text: object, limit: int = MAX_ESCAPED) -> str:
    return f"<code>{esc(text, limit)}</code>"


def versions(vs: list) -> str:
    return ", ".join(code(v) for v in vs) if vs else "?"


def cell(side: dict, prefix: str = "") -> str:
    status = side.get(f"{prefix}status")
    if status == "skipped":
        return f"skipped ({code(side.get(f'{prefix}skip_reason', '?'))})"
    if isinstance(status, str) and status in CELLS:
        return CELLS[status]
    return code(status)


def name_cell(pkg: dict, target: str) -> str:
    """The package's name, with the direct dependency that brings it in on this target, as `wheelgap diff` words it."""
    name = code(pkg.get("name"))
    direct = pkg.get("direct")
    via = direct.get(target) if isinstance(direct, dict) else None
    if isinstance(via, list) and via and all(isinstance(v, str) for v in via):
        name += f" (via {code(via[0])}{f' +{len(via) - 1}' if len(via) > 1 else ''})"
    return name


def _holder(entry: object) -> bool:
    return isinstance(entry, dict) and isinstance(entry.get("package"), str) and isinstance(entry.get("requires"), str)


def fix_cell(fix: object) -> str:
    """One cell's way out, from `wheelgap diff --fix --json`'s `fix` (fix.to_json), in --fix's words."""
    if not isinstance(fix, dict):
        return ""  # an unknown or skipped cell: --fix has no answer for it
    kind = fix.get("kind")
    if kind == "upgrade":
        text = f"upgrade to {code(fix.get('version'))}"
        if fix.get("prerelease") is True:
            text += " (a pre-release)"
        c = fix.get("constraint")
        if isinstance(c, dict) and c.get("allows") is False and isinstance(c.get("requirements"), list):
            reqs = ", ".join(code(r) for r in c["requirements"])
            if c.get("via") == "constraint":
                text += f" (needs {reqs} in the -c constraints of {code(c.get('file'))} relaxed)"
            else:
                text += f" (needs {code(c.get('file'))}'s {reqs} relaxed)"
        if isinstance(fix.get("gap_wheel"), dict):
            text += "; if you can't, an unofficial gap wheel"
        return text
    if kind == "gap_wheel":
        return f"an unofficial gap wheel: {code(fix.get('wheel'))}"
    if kind == "none":
        reason = fix.get("reason")
        if reason == "not_looked_up":
            return "newer releases weren't looked up (the log says why)"
        held = fix.get("held_by")
        if reason == "held_back" and isinstance(held, list) and held and all(_holder(h) for h in held):
            # As --fix's line says it: the release with the wheel, what rules it out, and what to move first.
            newer = fix.get("newer")
            text = "no fix yet: " + (f"{code(newer)} has the wheel, but " if isinstance(newer, str) else "")
            text += ", ".join(f"{code(h['package'])} requires {code(h['requires'])}" for h in held)
            text += f"; upgrade or relax {', '.join(dict.fromkeys(code(h['package']) for h in held))} first"
            return text
        text = f"no fix yet: {esc(FIX_REASONS[reason]) if reason in FIX_REASONS else code(reason)}"
        if fix.get("abi3_only") is True:
            text += "; only abi3 wheels, which free-threaded Python can't use"
        return text
    return code(kind)


def has_fixes(data: dict) -> bool:
    """Whether `wheelgap diff --fix` gave a way out for any cell, so the table gets its Fix column."""
    return any(
        isinstance(side.get("fix"), dict) for pkg in data["worse"] + data["new"] for side in pkg["targets"].values()
    )


def how_html(how: str, parts: object) -> str:
    """A `how`, each name, file and command in its own <code> and the prose around them plain, from its
    `how_parts`; all of it in one <code> when they're missing or don't spell `how`."""
    pieces = parts if isinstance(parts, list) else []
    if (
        not all(isinstance(p, dict) and isinstance(p.get("text"), str) for p in pieces)
        or "".join(p["text"] for p in pieces) != how
        or len(how) > MAX_MESSAGE
    ):
        return code(how, MAX_MESSAGE)
    return "".join(
        code(p["text"], MAX_MESSAGE) if p.get("code") is True else esc(p["text"], MAX_MESSAGE) for p in pieces
    )


def how_lines(data: dict) -> list[str]:
    """After the table: what to run or change for each upgrade (--fix's `how`, once each), and the notes --fix adds."""
    hows: dict[str, str] = {}
    gap_wheels = False
    for pkg in data["worse"] + data["new"]:
        for side in pkg["targets"].values():
            fix = side.get("fix")
            if not isinstance(fix, dict):
                continue
            how = fix.get("how")
            if fix.get("kind") == "upgrade" and isinstance(how, str) and how not in hows:
                hows[how] = how_html(how, fix.get("how_parts"))
            gap_wheels = gap_wheels or fix.get("kind") == "gap_wheel" or isinstance(fix.get("gap_wheel"), dict)
    items = [f"<li>{shown}</li>" for shown in hows.values()]
    if hows:
        items.append(f"<li>{esc(RESOLVE_NOTE)}</li>")
    if gap_wheels:
        items.append(f"<li>{GAP_WHEEL_NOTE}</li>")
    return ["", "<p>How to fix:</p>", "<ul>", *items, "</ul>"] if items else []


# Only reproduce recognised diff options, never arbitrary command text or secrets in Action arguments.
VERIFY_VALUES = {
    "-p": r"(?:[0-9]+\.[0-9]+t?|next(?:-t)?)(?:,(?:[0-9]+\.[0-9]+t?|next(?:-t)?))*",
    "-t": r"[A-Za-z0-9_-]+(?:,[A-Za-z0-9_-]+)*",
    "--glibc": r"[0-9]+\.[0-9]+",
    "--musl": r"[0-9]+\.[0-9]+",
    "--distro": r"[A-Za-z0-9_.-]+",
    "--macos": r"[0-9]+\.[0-9]+",
    "--ios": r"[0-9]+\.[0-9]+",
    "--android-api": r"[0-9]+",
    "--dockerfile": r"[A-Za-z0-9_./-]+",
    "--old-dockerfile": r"[A-Za-z0-9_./-]+",
}
VERIFY_ALIASES = {"--python": "-p", "--target": "-t"}
SAFE_PATH = re.compile(r"[A-Za-z0-9_./-]+")
SAFE_REF = re.compile(r"[A-Za-z0-9_./-]+")
# The pieces of a `how` the prompt repeats. A file, folder or requirement comes from the pull request's files, so
# only wheelgap's own command shapes and a requirement may have spaces; anything else is one path-like word.
NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
PROMPT_COMMAND = re.compile(
    rf"uv lock(?: --(?:upgrade|refresh)-package {NAME})*|uv sync|(?:poetry|pdm) update {NAME}(?: {NAME})*"
)
SPECIFIER = r"(?:===|==|~=|!=|<=|>=|<|>) ?[A-Za-z0-9.*+!_-]+"
PROMPT_REQUIREMENT = re.compile(rf"{NAME}(?:\[{NAME}(?:,{NAME})*\])? ?{SPECIFIER}(?: ?, ?{SPECIFIER})*")
PROMPT_WORD = re.compile(r"[A-Za-z0-9_./-]+")
# fix.py's reason for a plain requirements file's pin edit, the one `fix_commands` entry without a command the prompt
# repeats (a test keeps them in step): the edit is exact, there's just no installer command to run.
REQUIREMENTS_EDIT = "The requirements need manual edits, not an installer command."


def verification(lockfile: str, base: str, args: list[str]) -> str | None:
    """The actual gate's arguments, not guessed targets (a Dockerfile or config may supply them)."""
    if (
        not SAFE_PATH.fullmatch(lockfile)
        or lockfile.startswith(("/", "-"))
        or ".." in Path(lockfile).parts
        or not SAFE_REF.fullmatch(base)
        or base.startswith("-")
        or ".." in base
    ):
        return None
    options = []
    it = iter(args)
    for arg in it:
        if arg in ("--fix", "--json"):
            continue
        flag, equal, value = arg.partition("=")
        flag = VERIFY_ALIASES.get(flag, flag)
        pattern = VERIFY_VALUES.get(flag)
        if not pattern:
            return None
        if not equal:
            value = next(it, "")
        if not re.fullmatch(pattern, value) or value.startswith("-"):
            return None
        if flag.endswith("dockerfile") and (value.startswith("/") or ".." in Path(value).parts):
            return None
        options.extend((flag, value))
    return " ".join(["uvx", "wheelgap@latest", "diff", f"{base}:./{lockfile}", lockfile, *options])


def exact_upgrades(data: dict) -> dict[str, set[str]]:
    """By package name (normalised), the target labels whose upgrade `fix_commands` gives an exact command or pin edit
    for. A package any entry has only a `reason` for (a [manifest] override, a lock uv lock can't update, a cutoff to
    move, a requirement to relax) is left out, whatever its `how` says."""
    entries = data.get("fix_commands")
    exact: dict[str, set[str]] = {}
    manual: set[str] = set()
    for entry in entries if isinstance(entries, list) else []:
        packages, targets = (entry.get(k) if isinstance(entry, dict) else None for k in ("packages", "targets"))
        if not (
            isinstance(packages, list)
            and isinstance(targets, list)
            and all(isinstance(p, str) for p in packages + targets)
        ):
            continue
        command = entry.get("command")
        reason = entry.get("reason")
        names = {re.sub(r"[-_.]+", "-", p).lower() for p in packages}
        if (reason is None and isinstance(command, list) and command and all(isinstance(a, str) for a in command)) or (
            reason == REQUIREMENTS_EDIT and command is None
        ):
            for name in names:
                exact.setdefault(name, set()).update(targets)
        else:
            manual |= names
    return {name: targets for name, targets in exact.items() if name not in manual}


def portable(text: str, workspace: str) -> str | None:
    """A code piece of a `how` with a path in the runner's checkout made relative to it (`.` for the checkout itself)
    and written with `/`; None for a path outside it, or one that climbs out with `..`."""
    if "\\" in text:
        # A native Windows path: only a standalone path, never a shell command containing backslashes.
        if not re.fullmatch(r"[A-Za-z0-9_.:\\/-]+", text):
            return None
        path = PureWindowsPath(text)
        if ".." in path.parts or (path.anchor and not path.is_absolute()):
            return None
        if path.is_absolute():
            try:
                path = path.relative_to(PureWindowsPath(workspace))
            except ValueError:
                return None
        return path.as_posix()
    if text.startswith("/"):
        # Made relative first: the checkout's own path may have a space (a self-hosted runner's folder), and the
        # caller checks what's left of the path.
        try:
            return PurePosixPath(text).relative_to(workspace).as_posix()
        except ValueError:
            return None
    return text


def prompt_how(fix: object) -> str | None:
    """An official upgrade's `how`, only when every file, folder, requirement and command in it has a safe shape; do
    not invite a prerelease or cutoff change."""
    if not isinstance(fix, dict) or fix.get("kind") != "upgrade" or fix.get("prerelease") or fix.get("exclude_newer"):
        return None
    how, parts = fix.get("how"), fix.get("how_parts")
    if (
        not isinstance(how, str)
        or not how
        or len(how) > MAX_MESSAGE
        or not isinstance(parts, list)
        or not all(isinstance(p, dict) and isinstance(p.get("text"), str) for p in parts)
        or "".join(p["text"] for p in parts) != how
        or any(unicodedata.category(ch).startswith("C") for ch in how)
    ):
        return None
    # Paths and requirements are untrusted. Keep the copyable prompt conservative rather than repeat a folder name
    # that reads as an instruction, shell syntax or a link, even though the HTML itself is escaped.
    workspace = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    normalised = []
    for piece in parts:
        text = piece["text"]
        if piece.get("code") is True:
            if not (PROMPT_COMMAND.fullmatch(text) or PROMPT_REQUIREMENT.fullmatch(text)):
                path = portable(text, workspace)
                if path is None or not PROMPT_WORD.fullmatch(path) or ".." in path or path.startswith(("/", "-")):
                    return None
                text = path
        normalised.append(text)
    how = "".join(normalised)
    if how.startswith("In .,"):
        how = "In the project folder," + how[len("In .,") :]
    return how.replace(", in ., run ", ", in the project folder, run ")


def prompt_lines(data: dict, lockfile: str, base: str, args: list[str]) -> list[str]:
    """A collapsed copyable prompt, from the same per-cell fixes as the table, for the upgrades `fix_commands` has an
    exact command or pin edit for."""
    check = verification(lockfile, base, args)
    if check is None:
        return []
    exact = exact_upgrades(data)
    hows: dict[str, list[str]] = {}
    remaining = False
    for pkg in data["worse"] + data["new"]:
        name = plain(pkg.get("name"), re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"))
        covered = exact.get(re.sub(r"[-_.]+", "-", name).lower(), set()) if name else set()
        upgrades = []
        for target, side in pkg["targets"].items():
            fix = side.get("fix")
            how = prompt_how(fix)
            version = plain(fix.get("version")) if isinstance(fix, dict) else None
            if not name or how is None or version is None or not plain(target, PLAIN_TARGET) or target not in covered:
                break
            upgrades.append((how, f"{name} on {target}", version))
        # A partial upgrade or several conflicting versions for one package are not a single safe landing.
        if len(upgrades) != len(pkg["targets"]) or len({version for _, _, version in upgrades}) != 1:
            remaining = True
            continue
        for how, label, _ in upgrades:
            if label not in hows.setdefault(how, []):
                hows[how].append(label)
    if not hows:
        return []
    lines = [
        f"Fix the new wheel gaps in {lockfile} without changing the Python version "
        "or the platforms this project ships to.",
        "",
        "1. Upgrade these packages to releases that have wheels for every target:",
    ]
    for how, labels in hows.items():
        lines += [f"   {', '.join(labels)}: {how}"]
    lines += [
        "2. Check the result. This should report no new gaps:",
        f"   {check}",
        "",
        "Don't pin a package back to an older release, change requires-python, add a package index, "
        "or vendor wheels to make a gap go away. If an upgrade won't lock, stop and report the conflict instead.",
    ]
    if remaining:
        lines.append(
            "Report any remaining gaps without an actionable official upgrade rather than working around them."
        )
    # As for the table, all text is inert. Only our fixed tags remain HTML, all on one line: a blank line would end
    # the HTML block, and GitHub would render the rest of the prompt as Markdown. &#10; is each line break.
    return [
        "",
        "<details><summary>Prompt for a coding agent</summary><pre>"
        + "&#10;".join(esc(line, MAX_COMMENT) for line in lines)
        + "</pre></details>",
    ]


def rows(data: dict, *, suggestions: bool = False, fixes: bool = False) -> list[str]:
    """One table row per package and target that got worse, then the new packages' gaps; with `fixes`, each row
    ends with its Fix cell."""
    out = []
    span = 4 if fixes else 3

    def fixed(side: dict) -> str:
        return f"<td>{fix_cell(side.get('fix'))}</td>" if fixes else ""

    for pkg in data["worse"]:
        old, new = versions(pkg.get("old_versions", [])), versions(pkg.get("new_versions", []))
        version = new if old == new else f"{old} → {new}"
        for target, side in pkg["targets"].items():
            out.append(
                f"<tr><td>{name_cell(pkg, target)}</td><td>{version}</td><td>{code(target)}</td>"
                f"<td>{cell(side, 'old_')} → {cell(side, 'new_')}</td>{fixed(side)}</tr>"
            )
        lines = pkg.get("suggestions") if suggestions else None
        if isinstance(lines, list):
            hint = "; ".join(line for line in lines if isinstance(line, str))
            if hint:
                out.append(f'<tr><td></td><td colspan="{span}">{code(hint, MAX_MESSAGE)}</td></tr>')
    for pkg in data["new"]:
        version = f"(new) {versions(pkg.get('versions', []))}"
        for target, side in pkg["targets"].items():
            out.append(
                f"<tr><td>{name_cell(pkg, target)}</td><td>{version}</td><td>{code(target)}</td>"
                f"<td>(new) → {cell(side)}</td>{fixed(side)}</tr>"
            )
    return out


def counts(n_worse: int, n_new: int, compared: bool = True, partial: bool = False) -> str:
    """As `wheelgap diff` words its last line: `compared` False when every target was left out, `partial` when some
    were."""
    if not compared:
        return "Nothing was compared."
    if not n_worse and not n_new:
        return "Nothing got worse on the compared targets." if partial else "Nothing got worse."
    parts = []
    if n_worse:
        parts.append(f"{n_worse} package{'s' * (n_worse != 1)} got worse")
    if n_new:
        parts.append(f"{n_new} new package{'s' * (n_new != 1)} {'has' if n_new == 1 else 'have'} gaps")
    return ", ".join(parts) + "."


def _valid(data: object) -> bool:
    """A `wheelgap diff --json` report: `worse` and `new` lists of packages with per-target dicts."""
    if not isinstance(data, dict) or not isinstance(data.get("worse"), list) or not isinstance(data.get("new"), list):
        return False
    for pkg in data["worse"] + data["new"]:
        if not isinstance(pkg, dict) or not isinstance(pkg.get("targets"), dict) or not pkg["targets"]:
            return False
        if not all(isinstance(side, dict) for side in pkg["targets"].values()):
            return False
        if not all(isinstance(pkg.get(k, []), list) for k in ("versions", "old_versions", "new_versions")):
            return False
    if not isinstance(data.get("unchecked", []), list) or not isinstance(data.get("not_compared", []), list):
        return False
    if not isinstance(data.get("not_counted", []), list) or not isinstance(data.get("blocked_targets", []), list):
        return False
    if not all(isinstance(e, dict) and isinstance(e.get("targets"), dict) for e in data.get("not_counted", [])):
        return False
    if not all(
        isinstance(e, dict)
        and isinstance(e.get("target"), str)
        and isinstance(e.get("blockers"), list)
        and e["blockers"]
        and all(isinstance(name, str) for name in e["blockers"])
        for e in data.get("blocked_targets", [])
    ):
        return False
    return all(
        isinstance(entry, dict)
        and isinstance(entry.get("target"), str)
        and isinstance(entry.get("reason"), str)
        and isinstance(entry.get("python", ""), str)
        and isinstance(entry.get("sides", []), list)
        for entry in data.get("not_compared", [])
    )


def dropped(entry: dict) -> bool:
    """A target only the new lockfile leaves out: the change dropped its Python (not a move to a new Python)."""
    return entry.get("sides") == ["new"] and not entry.get("moved")


def moved(entry: dict) -> bool:
    """A target on the Python the change moved to (#870), which the new lockfile's requires-python leaves out."""
    return entry.get("sides") == ["new"] and entry.get("moved") is True


def moved_pythons(data: dict) -> list[str]:
    """The Pythons the change moved to that the new lockfile leaves out, once each."""
    return list(dict.fromkeys(str(entry.get("python", "?")) for entry in data.get("not_compared", []) if moved(entry)))


def interpreter_text(data: dict) -> str:
    """The line saying the two sides ran on different Pythons or images (diff's `interpreter`, #870), or "". Its
    values come from the pull request's files, so each is escaped, and a malformed entry is left out."""
    info = data.get("interpreter")
    if not isinstance(info, dict):
        return ""
    sides = [info.get("old"), info.get("new")]
    if not all(isinstance(side, dict) for side in sides):
        return ""
    old, new = sides
    images = [side.get("image") for side in sides]
    if all(isinstance(image, str) and image for image in images) and images[0] != images[1]:
        what = f"from {code(images[0])} to {code(images[1])}"
    else:
        pythons = [side.get("pythons") for side in sides]
        if not all(isinstance(ps, list) and ps and all(isinstance(p, str) for p in ps) for ps in pythons):
            return ""
        what = " to ".join(f"Python {', '.join(code(p) for p in ps[:MAX_UNCHECKED])}" for ps in pythons)
        what = f"from {what}"
    where = {side.get("from") for side in sides if isinstance(side.get("from"), str)}
    said = f" (read from {' and '.join(sorted(esc(w) for w in where))})" if where else ""
    return (
        f"<p>This change moves {what}{said}, so each side is checked on its own Python: a package that has no wheel "
        "for the new one counts as worse.</p>"
    )


def dropped_pythons(data: dict) -> list[str]:
    """The Pythons the change dropped, once each, from the `python` of each dropped target."""
    return list(
        dict.fromkeys(str(entry.get("python", "?")) for entry in data.get("not_compared", []) if dropped(entry))
    )


def compared(data: dict) -> bool:
    """False only when the report says it left out every target it was given (`not_compared`)."""
    targets = data.get("targets")
    labels = [t.get("label") for t in targets if isinstance(t, dict)] if isinstance(targets, list) else []
    left_out = [entry.get("target") for entry in data.get("not_compared", [])]
    return not labels or any(label not in left_out for label in labels)


def not_compared_lines(data: dict) -> list[str]:
    """The targets `wheelgap diff` left out, grouped by its reason: a note, not a failure. The Pythons the change
    dropped come first, each said as the change's doing."""

    def names(targets: list[str]) -> str:
        shown = ", ".join(code(t) for t in targets[:MAX_UNCHECKED])
        return shown + (f" and {len(targets) - MAX_UNCHECKED} more" if len(targets) > MAX_UNCHECKED else "")

    drops: dict[tuple[str, str], list[str]] = {}
    other: dict[str, list[str]] = {}
    moves: dict[str, list[str]] = {}
    unpaired: list[str] = []
    for entry in data.get("not_compared", []):
        if dropped(entry):
            drops.setdefault((str(entry.get("python", "?")), entry["reason"]), []).append(entry["target"])
        elif moved(entry):
            moves.setdefault(entry["reason"], []).append(entry["target"])
        elif entry.get("unpaired") is True:
            unpaired.append(entry["target"])
        else:
            other.setdefault(entry["reason"], []).append(entry["target"])
    out = [
        f"<p><b>The new lockfile isn't made for the Python this change moves to.</b> {code(reason, MAX_MESSAGE)}, so "
        f"installing it there fails. Not compared: {names(targets)}.</p>"
        for reason, targets in moves.items()
    ]
    out += [
        f"<p><b>This change drops Python {esc(python)} support.</b> {code(reason, MAX_MESSAGE)}, so installing the "
        f"new lock there now fails. Not compared: {names(targets)}; the drop doesn't count as worse.</p>"
        for (python, reason), targets in drops.items()
    ]
    if unpaired:
        out.append(
            f"<p>Not compared: {names(unpaired)}. The base side has no target on that platform to compare with, so "
            "nothing there counts as worse.</p>"
        )
    for reason, targets in other.items():
        out.append(
            f"<p>Not compared: {names(targets)}. {code(reason, MAX_MESSAGE)}: a lock isn't made for a Python outside "
            "its requires-python, so nothing there counts as worse.</p>"
        )
    return out


def not_counted_lines(data: dict) -> list[str]:
    """Per target, the gaps `wheelgap diff` showed but didn't count (`not_counted`, #808): every install that needs
    them already needed a package with no wheel or sdist there (`blocked_targets`). The packages are named in a
    collapsed list."""

    def joined(names: list[str], word: str) -> str:
        return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} {word} {names[-1]}"

    out = []
    for entry in data.get("blocked_targets", []):
        listed = [pkg for pkg in data.get("not_counted", []) if entry["target"] in pkg["targets"]]
        blockers = [code(name) for name in entry["blockers"][:MAX_UNCHECKED]]
        if len(entry["blockers"]) > MAX_UNCHECKED:
            blockers.append(f"{len(entry['blockers']) - MAX_UNCHECKED} more")
        n = len(listed)
        names = ", ".join(code(pkg.get("name", "?")) for pkg in listed[:MAX_UNCHECKED])
        if n > MAX_UNCHECKED:
            names += f" and {n - MAX_UNCHECKED} more (<code>wheelgap diff</code> lists them all)"
        out += [
            f"<p>Not counted on {code(entry['target'])}: {n} package{'s' * (n != 1)} with gaps behind "
            f"{joined(blockers, 'and')}. Every install there that needs them already needed {joined(blockers, 'or')}, "
            "which has no wheel or sdist there in either lockfile, so it couldn't be installed before this change "
            "either.</p>",
            f"<details><summary>The {n} package{'s' * (n != 1)}</summary><p>{names}</p></details>",
        ]
    return out


def load(path: str, exit_code: int) -> tuple[dict | None, str]:
    """The diff's report when it and the exit code agree, else None and why not (escaped)."""
    diff = "<code>wheelgap diff</code>"
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None, f"{diff} exited {int(exit_code)} without a report; the log says why."
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        return None, f"{diff} couldn't compare them: {code(data['error'].get('message', '?'), MAX_MESSAGE)}"
    if not _valid(data):
        return None, f"{diff} exited {int(exit_code)} and printed something other than its report."
    if "running_python" in data:
        # Neither side named a Python, so the runner's own was checked: a pass would say nothing about where the
        # project runs, and a Python bump would go unseen (#870). Fixed text only; the version isn't quoted.
        return None, (
            "no Python to check: <code>args</code> has no <code>-p</code> or <code>--dockerfile</code>, and "
            "wheelgap found no Python it can read in a <code>.python-version</code> beside the lockfile or in "
            "<code>python</code> under <code>[tool.wheelgap]</code>, so only the runner's own Python would be "
            "checked. Add one of those (<code>-p 3.13</code> is the quickest)."
        )
    listed = bool(data["worse"] or data["new"])
    if exit_code not in (0, 1) or listed != (exit_code == 1):
        return None, f"{diff} exited {int(exit_code)}, which doesn't match its report, so neither is trusted."
    return data, ""


def report(
    data: dict | None,
    problem: str,
    lockfile: str,
    base: str,
    base_branch: bool = False,
    head: str = "",
    budget: int = MAX_COMMENT,
    *,
    suggestions: bool = False,
    comment: bool = False,
    gate_args: list[str] | None = None,
    verification_base: str | None = None,
    failing: bool = False,
) -> str:
    """The Markdown report, at most `budget` characters. `comment`: the pull request comment's wording, which only
    replaces an earlier comment when nothing got worse, so it says the gaps are resolved."""
    at = f" at {code(head)}" if head else ""
    if base_branch:
        with_ = f"the base branch ({code(base)})" if base else "the base branch"
    else:
        with_ = code(base)
    compared_with = f"Compared {code(lockfile)}{at} with {with_}."
    header = ["### wheelgap diff", ""]
    if data is None:
        return "\n".join([*header, f"<p>{compared_with} The check couldn't run: {problem}</p>", ""])
    listed = bool(data["worse"] or data["new"])
    # Gaps that are only not counted (#808) aren't a fix of what the comment reported: no "Resolved." for them.
    # Nor while lockdown's gate fails the change (`failing`, #922).
    resolved = "<b>Resolved.</b> " if comment and not listed and not data.get("not_counted") and not failing else ""
    said = counts(len(data["worse"]), len(data["new"]), compared(data), bool(data.get("not_compared")))
    header.append(f"<p>{resolved}{compared_with} {said}</p>")
    if moved_to := interpreter_text(data):
        header += ["", moved_to]
    if skipped := not_compared_lines(data):
        header += ["", *skipped]
    if excused := not_counted_lines(data):
        header += ["", *excused]
    footer = [""]
    unchecked = data.get("unchecked", [])
    if unchecked:
        names = ", ".join(code(n) for n in unchecked[:MAX_UNCHECKED])
        if len(unchecked) > MAX_UNCHECKED:
            names += f" and {len(unchecked) - MAX_UNCHECKED} more"
        footer = ["", f"<p>Couldn't check at the same version on either side: {names}</p>", ""]
    fixes = has_fixes(data)
    table = rows(data, fixes=fixes)
    if not table:
        return "\n".join(header + footer)
    fix_th = "<th>Fix</th>" if fixes else ""
    head_rows = ["", "<table>", f"<tr><th>Package</th><th>Version</th><th>Target</th><th>Status</th>{fix_th}</tr>"]
    more_row = f'<tr><td colspan="{5 if fixes else 4}">and {{}} more rows</td></tr>'
    # Room for the joins, the closing tag and the "more rows" line, whose count has at most 7 digits.
    size = sum(len(line) + 1 for line in header + head_rows + footer) + len("</table>") + len(more_row) + 10
    shown = []
    for row in table:
        if size + len(row) + 1 > budget:
            break
        shown.append(row)
        size += len(row) + 1
    after: list[str] = []
    if len(shown) < len(table):
        shown.append(more_row.format(len(table) - len(shown)))
    else:
        # Every comparison row fit: then how to fix them, then the optional release hints, each only if it fits.
        how = how_lines(data) if fixes else []
        if size + sum(len(line) + 1 for line in how) <= budget:
            after = how
            size += sum(len(line) + 1 for line in how)
        if suggestions:
            with_hints = rows(data, suggestions=True, fixes=fixes)
            extra = sum(len(row) + 1 for row in with_hints) - sum(len(row) + 1 for row in table)
            if size + extra <= budget:
                shown = with_hints
                size += extra
        if comment and gate_args is not None and after:
            prompt = prompt_lines(data, lockfile, verification_base or base, gate_args)
            if size + sum(len(line) + 1 for line in prompt) <= budget:
                footer += prompt
    return "\n".join(header + head_rows + shown + ["</table>"] + after + footer)


def marker(lockfile: str, kind: str = "compare") -> str:
    """The hidden marker that finds this lockfile's comment again: the path percent-encoded, `-` included, so
    it can't close the HTML comment. `kind` "lockdown" for lockdown: true without compare-to."""
    return (LOCKDOWN_MARKER if kind == "lockdown" else MARKER).format(quote(lockfile, safe="/._").replace("-", "%2D"))


def comments(text: str) -> list:
    """The comments in `gh api --paginate` output: one JSON array per page, one after the other."""
    found: list = []
    decoder = json.JSONDecoder()
    i = 0
    while True:
        while i < len(text) and text[i].isspace():
            i += 1
        if i == len(text):
            return found
        page, i = decoder.raw_decode(text, i)
        if not isinstance(page, list):
            raise ValueError("not a list of comments")
        found += page


def pick(listing: list, login: str, lockfile: str, kind: str = "compare") -> int | None:
    """The id of the first comment by `login` whose body starts with this lockfile's marker."""
    start = marker(lockfile, kind)
    for c in listing:
        if not isinstance(c, dict) or not isinstance(c.get("user"), dict) or not isinstance(c.get("id"), int):
            continue
        author = c["user"].get("login")
        body = c.get("body")
        if isinstance(author, str) and author.lower() == login.lower() and isinstance(body, str):
            if body.startswith(start):
                return c["id"]
    return None


# --github-annotations' words for each gap status (github.GAP_WORDS), plus skipped; worst first.
GAP_WORDS = {
    "missing": ("can't install", "can't install on"),
    "unknown": ("couldn't be checked", "couldn't be checked on"),
    "source": ("builds from source", "builds from source on"),
    "skipped": ("isn't checked", "isn't checked on"),
}
ANNOTATION_LIMIT = 10  # GitHub shows at most 10 error annotations per step
PLAIN = re.compile(r"[A-Za-z0-9._/+!-]{1,100}")  # a name or version safe to print as it is
PLAIN_TARGET = re.compile(r"[A-Za-z0-9._ -]{1,60}")  # a target label: linux-x86_64, 3.14t win-arm64


def escape_data(text: str) -> str:
    """As github.escape_data: workflow command data with `%`, CR and LF escaped."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    return escape_data(text).replace(":", "%3A").replace(",", "%2C")


def plain(text: object, pattern: re.Pattern = PLAIN) -> str | None:
    return text if isinstance(text, str) and pattern.fullmatch(text) else None


def annotation_file(lockfile: str) -> str | None:
    """The lockfile's path as GitHub wants it for an annotation (github.relative_path): relative to GITHUB_WORKSPACE,
    with forward slashes. None outside it."""
    base = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    try:
        return Path(lockfile).resolve().relative_to(Path(base).resolve()).as_posix()
    except (OSError, ValueError):
        return None


def annotation(pkg: dict, change: str, lockfile: str) -> str:
    """One `::error` for a package `wheelgap diff` counted: `change` is "worse" or "new". It goes on the line the
    report gives (`file`, relative to the lockfile's folder, and `line`), else names the lockfile without a line."""
    name = plain(pkg.get("name"))
    if change == "worse":
        old, new = pkg.get("old_versions", []), pkg.get("new_versions", [])
    else:
        old, new = [], pkg.get("versions", [])
    shown = [plain(v) for v in new]
    version = ", ".join(v for v in shown if v) if new and all(shown) else ""
    was = [plain(v) for v in old]
    if change == "worse" and old and all(was) and old != new and version:
        version = f"{', '.join(v for v in was if v)} -> {version}"
    what = f"{name} {version}".strip() if name else "A package"
    by_status: dict[str, list[str]] = {}
    for target, side in pkg["targets"].items():
        status = side.get("new_status" if change == "worse" else "status")
        by_status.setdefault(status if status in GAP_WORDS else "unknown", []).append(
            plain(target, PLAIN_TARGET) or "a target"
        )
    parts = "; ".join(f"{GAP_WORDS[s][1]} {', '.join(by_status[s])}" for s in GAP_WORDS if s in by_status)
    how = "got worse in this change: it now" if change == "worse" else "is new in this change and"
    message = f"{what} {how} {parts}."
    fixes = [side.get("fix") for side in pkg["targets"].values()]
    upgrades = {plain(f.get("version")) for f in fixes if isinstance(f, dict) and f.get("kind") == "upgrade"}
    if len(upgrades) == 1 and (to := upgrades.pop()) and all(isinstance(f, dict) for f in fixes):
        message += f" Upgrading to {to} fixes it: the job summary says how."
    else:
        message += " The job summary has the details."
    file, line = annotation_file(lockfile), None
    where, number = pkg.get("file"), pkg.get("line")
    if isinstance(where, str) and where and "\0" not in where and type(number) is int and number > 0:
        # A -r include can be anywhere, so it's annotated only inside the workspace, as the lockfile is.
        if (included := annotation_file(os.path.join(os.path.dirname(lockfile), where))) is not None:
            file, line = included, number
    props = [("file", file), ("line", line)]
    props.append(("title", f"{what}: {GAP_WORDS[next(s for s in GAP_WORDS if s in by_status)][0]}"))
    head = ",".join(f"{key}={escape_property(str(value))}" for key, value in props if value)
    return f"::error {head}::{escape_data(message)}"


def annotations(data: dict, lockfile: str) -> list[str]:
    """An `::error` on its lockfile line for each package that got worse or is new with gaps, at most
    ANNOTATION_LIMIT: past that, the last one says how many more there are."""
    entries = [(pkg, "worse") for pkg in data["worse"]] + [(pkg, "new") for pkg in data["new"]]
    shown = entries if len(entries) <= ANNOTATION_LIMIT else entries[: ANNOTATION_LIMIT - 1]
    out = [annotation(pkg, change, lockfile) for pkg, change in shown]
    if more := len(entries) - len(shown):
        what = f"{more} more packages got worse or are new with gaps"
        title = escape_property(f"wheelgap: {what}")
        out.append(f"::error title={title}::{escape_data(what)}; the job summary lists them all.")
    return out


_LEADING = re.compile(r"^(?:\s|\ufeff|\x1b\[[0-9;]*m)*")


def defuse(line: str) -> str:
    """`line` with nothing the Actions runner reads as a workflow command: it acts on a line whose first
    non-whitespace text is `::` and on `##[` anywhere (actions/runner's ActionCommand.TryParseV2 and TryParse).
    Colour codes and a byte order mark are skipped too, to be safe."""
    line = line.replace("##[", "#\\#[")
    start = _LEADING.match(line).end()  # type: ignore[union-attr]
    if line.startswith("::", start):
        line = line[: start + 1] + "\\" + line[start + 1 :]
    return line


def safe_log(text: str) -> str:
    # The runner splits lines at LF, CR and CRLF.
    return "\n".join(defuse(line) for line in re.split(r"\r\n|\r|\n", text))


# lockdown: true (#922): the plan while a project has no build settings, then the gate.
LOCKDOWN_ROWS = 100  # rows of a lockdown table; past that, a count
CHECK = "<code>wheelgap --fail-on missing</code>"


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _labels(labels: list[str]) -> str:
    shown = ", ".join(code(t) for t in labels[:MAX_UNCHECKED])
    return shown + (f" and {len(labels) - MAX_UNCHECKED} more" if len(labels) > MAX_UNCHECKED else "")


def _key(name: object) -> str:
    return re.sub(r"[-_.]+", "-", str(name)).lower()


def _read_json(path: str | None) -> object:
    if path is None:
        raise ValueError("no file")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _valid_gate(gate: dict) -> bool:
    """The check's `lockdown_gate` for an input with build settings, as lockdown.gate writes it."""
    settings = gate.get("settings")
    if not isinstance(settings, dict) or settings.get("installer") not in ("uv", "pip"):
        return False
    if not isinstance(settings.get("no_build"), bool) or not isinstance(settings.get("file"), (str, type(None))):
        return False
    if not isinstance(settings.get("table"), (str, type(None))):
        return False
    blocked, missing, allow = gate.get("blocked"), gate.get("missing"), gate.get("allow")
    if not isinstance(blocked, list) or not isinstance(missing, list) or not _strings(gate.get("unknown")):
        return False
    if allow is not None and not _strings(allow):
        return False
    for b in blocked:
        if not (
            isinstance(b, dict)
            and isinstance(b.get("name"), str)
            and _strings(b.get("builds_on"))
            and b["builds_on"]
            and _strings(b.get("wheel_on"))
            and isinstance(b.get("allowed_exactly"), bool)
            and isinstance(b.get("fix"), (dict, type(None)))
        ):
            return False
    return all(
        isinstance(m, dict) and isinstance(m.get("name"), str) and _strings(m.get("on")) and m["on"] for m in missing
    )


def load_gate(path: str | None, exit_code: int) -> tuple[dict | None, str]:
    """The check's `lockdown_gate` (`mode` "plan" while the input has no build settings, else "gate") when it and the
    exit code agree, else None and why not (escaped)."""
    try:
        data = _read_json(path)
    except (OSError, ValueError):
        return None, f"{CHECK} exited {int(exit_code)} without a report; the log says why."
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        return None, f"{CHECK} couldn't check it: {code(data['error'].get('message', '?'), MAX_MESSAGE)}"
    gate = data.get("lockdown_gate") if isinstance(data, dict) else None
    if not isinstance(gate, dict):
        return None, f"{CHECK} exited {int(exit_code)} and printed something other than its report."
    if isinstance(gate.get("refused"), str):
        return None, f"<code>lockdown</code> can&#39;t plan for this input: {code(gate['refused'], MAX_MESSAGE)}"
    if "settings" in gate and gate["settings"] is None:
        # No build settings yet: the plan decides nothing, so the check's own result doesn't matter here.
        if exit_code not in (0, 1):
            return None, f"{CHECK} exited {int(exit_code)}, which doesn't match its report, so neither is trusted."
        return {"mode": "plan"}, ""
    if not _valid_gate(gate):
        return None, f"{CHECK} exited {int(exit_code)} and printed something other than its report."
    listed = bool(gate["blocked"] or gate["missing"] or gate["unknown"])
    if exit_code not in (0, 1) or listed != (exit_code == 1):
        return None, f"{CHECK} exited {int(exit_code)}, which doesn't match its report, so neither is trusted."
    return {**gate, "mode": "gate"}, ""


def _valid_plan(plan: object) -> bool:
    """`wheelgap lockdown --json`'s `lockdown` (lockdown.to_json)."""
    if not isinstance(plan, dict) or plan.get("installer") not in ("uv", "pip"):
        return False
    if not isinstance(plan.get("settings"), str) or not isinstance(plan.get("file"), str):
        return False
    if not isinstance(plan.get("table"), (str, type(None))) or not isinstance(plan.get("uncovered"), (str, type(None))):
        return False
    if not all(isinstance(plan.get(k), bool) for k in ("complete", "shared", "narrowed")):
        return False
    if not all(_strings(plan.get(k)) for k in ("targets", "unknown")):
        return False
    for b in (plan.get("allowed"), plan.get("split")):
        if not isinstance(b, list) or not all(isinstance(e, dict) and isinstance(e.get("name"), str) for e in b):
            return False
    for e in plan["allowed"] + plan["split"]:
        if not isinstance(e.get("source"), str) and not _strings(e.get("builds_on")):
            return False
    for e in plan["split"]:
        if not _strings(e.get("wheel_on")) or not isinstance(e.get("fix"), (dict, type(None))):
            return False
    missing, direct = plan.get("missing"), plan.get("direct")
    if not isinstance(missing, list) or not all(isinstance(m, dict) and _strings(m.get("on")) for m in missing):
        return False
    return isinstance(direct, list) and all(isinstance(d, dict) for d in direct)


def load_plan(path: str | None, exit_code: int) -> tuple[dict | None, str]:
    """`wheelgap lockdown --json`'s plan when it and the exit code agree (0 for a complete plan, 1 for an incomplete
    one), else None and why not (escaped)."""
    lockdown = "<code>wheelgap lockdown</code>"
    try:
        data = _read_json(path)
    except (OSError, ValueError):
        return None, f"{lockdown} exited {int(exit_code)} without a plan; the log says why."
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        return None, f"{lockdown} couldn't plan: {code(data['error'].get('message', '?'), MAX_MESSAGE)}"
    plan = data.get("lockdown") if isinstance(data, dict) else None
    if not _valid_plan(plan):
        return None, f"{lockdown} exited {int(exit_code)} and printed something other than its plan."
    assert isinstance(plan, dict)
    if exit_code not in (0, 1) or plan["complete"] != (exit_code == 0):
        return None, f"{lockdown} exited {int(exit_code)}, which doesn't match its plan, so neither is trusted."
    return plan, ""


def _pre(lines: list[str]) -> str:
    """Lines to copy, inert, in one <pre> on one line (a blank line would end the HTML block)."""
    return "<pre>" + "&#10;".join(esc(line, MAX_MESSAGE) for line in lines) + "</pre>"


def _ways(fixes: object) -> str:
    """A package's way out on the targets where it needs a build, from --fix's cells, in --fix's words."""
    if not isinstance(fixes, dict):
        return "no way out was looked up (<code>fix: false</code>)"
    by_way: dict[str, list[str]] = {}
    for target, cell in fixes.items():
        if shown := fix_cell(cell):
            by_way.setdefault(shown, []).append(str(target))
    if not by_way:
        return "no fix known"
    if len(by_way) == 1:
        return next(iter(by_way))
    return "; ".join(f"{way} on {_labels(on)}" for way, on in by_way.items())


def _rows_capped(rows: list[str], span: int) -> list[str]:
    if len(rows) <= LOCKDOWN_ROWS:
        return rows
    more = len(rows) - LOCKDOWN_ROWS + 1
    return [*rows[: LOCKDOWN_ROWS - 1], f'<tr><td colspan="{span}">and {more} more rows</td></tr>']


def plan_lines(plan: dict) -> list[str]:
    """The lockdown plan, as `wheelgap lockdown` prints it (lockdown.text_lines), from its --json."""
    targets = plan["targets"]
    count = "1 target" if len(targets) == 1 else f"{len(targets)} targets"
    builds = plan["allowed"] + plan["split"]
    out = []
    if builds:
        n = len(builds)
        what = "1 package builds" if n == 1 else f"{n} packages build"
        out += [
            f"<p>{what} from source when installed, running {'its' if n == 1 else 'their'} own build code:</p>",
            "<table>",
            "<tr><th>Package</th><th>Version</th><th>Builds</th><th>Lockdown</th></tr>",
        ]
        rows = []
        for b in builds:
            name, version = code(b["name"]), code(b["version"]) if isinstance(b.get("version"), str) else "?"
            if isinstance(b.get("source"), str):
                where = f"from its {code(b['source'])} source"
            elif len(b["builds_on"]) == len(targets):
                where = "on every target"
            else:
                where = f"on {_labels(b['builds_on'])}"
            if b not in plan["split"]:
                verdict = "allowed below"
            elif isinstance(b.get("source"), str):
                verdict = (
                    f"the index&#39;s {name} has wheels, and uv&#39;s settings go by name, so none lets only this "
                    "one build"
                )
            else:
                way = "a way out needs PyPI" if b.get("fix") is None else _ways(b["fix"])
                verdict = f"a wheel on {_labels(b['wheel_on'])}: {way}"
            rows.append(f"<tr><td>{name}</td><td>{version}</td><td>{where}</td><td>{verdict}</td></tr>")
        out += [*_rows_capped(rows, 4), "</table>"]
    else:
        out.append(f"<p>No package builds from source on the {count} checked.</p>")
    file, table = code(plan["file"]), plan["table"]
    if plan["installer"] == "uv" and table:
        where = f"add these keys to the {code(table)} table in {file} (start the table if there isn&#39;t one)"
    elif plan["installer"] == "uv":
        where = f"add these keys to {file}"
    else:
        where = f"add these lines to {file}, in this order"
    out += [f"<p>To stop every other package from building, {where}:</p>", _pre(plan["settings"].splitlines())]
    notes = []
    if plan["shared"]:
        notes.append(
            f"uv reads this project&#39;s settings from {file}, a parent folder&#39;s file, so they apply to every "
            "project under that folder."
        )
    if index := [b["name"] for b in plan["split"] if not isinstance(b.get("source"), str)]:
        notes.append(
            f"<b>Not complete:</b> {', '.join(code(n) for n in index[:MAX_UNCHECKED])} "
            f"{'has' if len(index) == 1 else 'have'} a wheel on some targets and "
            f"{'builds' if len(index) == 1 else 'build'} on others. Listing "
            f"{'it' if len(index) == 1 else 'them'} would make {'it' if len(index) == 1 else 'them'} build everywhere, "
            "so the settings refuse those builds until there&#39;s a wheel (the way out is above)."
        )
    if trees := [b["name"] for b in plan["split"] if isinstance(b.get("source"), str)]:
        notes.append(f"<b>Not complete:</b> the settings can&#39;t let {', '.join(code(n) for n in trees)} build.")
    if plan["unknown"]:
        notes.append(
            f"<b>Not complete:</b> couldn&#39;t look up {', '.join(code(n) for n in plan['unknown'][:MAX_UNCHECKED])}, "
            "so wheelgap can&#39;t say whether they build."
        )
    if plan["uncovered"]:
        notes.append(f"<b>Not complete:</b> {code(plan['uncovered'], MAX_MESSAGE)}.")
    if plan["missing"]:
        names = ", ".join(f"{code(m.get('name'))} ({_labels(m['on'])})" for m in plan["missing"][:MAX_UNCHECKED])
        notes.append(f"No wheel and no sdist, so these fail to install with or without the settings: {names}.")
    if plan["direct"]:
        names = ", ".join(code(d.get("name")) for d in plan["direct"][:MAX_UNCHECKED])
        notes.append(
            f"pip still builds a requirement given by path, URL or -e, whatever --only-binary says, and what it "
            f"installs in turn isn&#39;t checked here: {names}."
        )
    if plan["narrowed"]:
        notes.append("These cover the extras and groups this run checked.")
    notes.append(
        f"These hold for the {count} checked ({_labels(targets)}). Once they&#39;re in, <code>lockdown: true</code> "
        "runs the gate instead: a package that needs a build they don&#39;t allow fails the check."
    )
    out += [f"<p>{note}</p>" for note in notes]
    return out


def gate_lines(gate: dict, only: set[str] | None = None) -> list[str]:
    """The gate's findings: each package the settings refuse to build, its way out, and the lines that would allow
    the ones that can be allowed exactly. `only`: just these packages (normalised names)."""
    settings = gate["settings"]
    file = code(settings["file"]) if isinstance(settings["file"], str) else "the project&#39;s settings"
    pip = settings["installer"] == "pip"
    if settings["no_build"]:
        what = f"{'<code>--only-binary :all:</code>' if pip else '<code>no-build = true</code>'} in {file}"
    else:
        what = f"build settings in {file}"

    def wanted(entry: dict) -> bool:
        return only is None or _key(entry["name"]) in only

    blocked = [b for b in gate["blocked"] if wanted(b)]
    missing = [m for m in gate["missing"] if wanted(m)]
    unknown = [u for u in gate["unknown"] if only is None or _key(u) in only]
    if not blocked and not missing and not unknown:
        return [f"<p>Builds are off ({what}), and every package installs as they allow.</p>"]
    out = []
    if blocked:
        n = len(blocked)
        out += [
            f"<p>Builds are off ({what}). {n} package{'s' * (n != 1)} need{'s' * (n == 1)} a build they refuse:</p>",
            "<table>",
            "<tr><th>Package</th><th>Version</th><th>Needs a build on</th><th>Way out</th></tr>",
        ]
        rows = []
        for b in blocked:
            version = code(b["version"]) if isinstance(b.get("version"), str) else "?"
            if b["allowed_exactly"]:
                way = "allow it with the line below"
            elif b["wheel_on"]:
                way = (
                    f"it has a wheel on {_labels(b['wheel_on'])}, so allowing it would make it build there too: "
                    f"{_ways(b.get('fix'))}"
                )
            elif b.get("named") is True:
                way = "<code>no-build-package</code> names it"
            else:
                blanket = "<code>--only-binary :all:</code>" if pip else "<code>no-build = true</code>"
                way = f"the settings refuse it, and wheelgap suggests a line only for {blanket}"
            rows.append(
                f"<tr><td>{code(b['name'])}</td><td>{version}</td><td>{_labels(b['builds_on'])}</td><td>{way}</td></tr>"
            )
        out += [*_rows_capped(rows, 4), "</table>"]
    exact = [code(b["name"]) for b in blocked if b["allowed_exactly"]]
    if exact and gate.get("allow"):
        names = ", ".join(exact[:MAX_UNCHECKED]) + (
            f" and {len(exact) - MAX_UNCHECKED} more" if len(exact) > MAX_UNCHECKED else ""
        )
        if pip:
            where = f"add these lines to {file}, after <code>--only-binary :all:</code>"
        else:
            table = settings["table"]
            within = f"the {code(table)} table of " if table else ""
            where = f"set this in {within}{file}, which keeps the names already there"
        out += [
            f"<p>To allow {names}, {where}:</p>",
            _pre(gate["allow"]),
            "<p>A package listed there always builds from source, and never gets a wheel.</p>",
        ]
    if missing:
        names = ", ".join(f"{code(m['name'])} ({_labels(m['on'])})" for m in missing[:MAX_UNCHECKED])
        more = f" and {len(missing) - MAX_UNCHECKED} more" if len(missing) > MAX_UNCHECKED else ""
        out.append(
            f"<p>No wheel and no sdist, so these can&#39;t install with or without the settings: {names}{more}.</p>"
        )
    if unknown:
        names = ", ".join(code(u) for u in unknown[:MAX_UNCHECKED])
        out.append(f"<p>Couldn&#39;t be checked, so they fail too: {names}. The log says why.</p>")
    return out


def lockdown_annotations(gate: dict, lockfile: str, skip: frozenset[str] | set[str] = frozenset()) -> list[str]:
    """An `::error` for each package the gate fails, past those in `skip`: fixed text, with a name and targets only
    when they're plain package text."""
    file = annotation_file(lockfile)
    entries = [(b, "needs a build the settings refuse on", b["builds_on"]) for b in gate["blocked"]]
    entries += [(m, "has no wheel and no sdist on", m["on"]) for m in gate["missing"]]
    entries = [e for e in entries if _key(e[0]["name"]) not in skip]
    shown = entries if len(entries) <= ANNOTATION_LIMIT else entries[: ANNOTATION_LIMIT - 1]
    out = []
    for entry, what, on in shown:
        name = plain(entry["name"]) or "A package"
        where = ", ".join(plain(t, PLAIN_TARGET) or "a target" for t in on)
        message = f"{name} {what} {where}. The job summary says what to do."
        props = ",".join(
            f"{k}={escape_property(v)}" for k, v in (("file", file), ("title", f"{name}: blocked by lockdown")) if v
        )
        out.append(f"::error {props}::{escape_data(message)}")
    if more := len(entries) - len(shown):
        out.append(
            f"::error title=wheelgap lockdown::{more} more packages fail the lockdown gate; "
            "the job summary lists them all."
        )
    return out


def lockdown_report(gate: dict | None, plan: dict | None, problem: str, lockfile: str, head: str = "") -> str:
    """lockdown: true without compare-to: the plan, or the gate's findings, or why neither could run."""
    at = f" at {code(head)}" if head else ""
    checked = f"Checked {code(lockfile)}{at}."
    header = ["### wheelgap lockdown", ""]
    if gate is None:
        return "\n".join([*header, f"<p>{checked} The check couldn&#39;t run: {problem}</p>", ""])
    if gate["mode"] == "plan":
        assert plan is not None
        intro = (
            f"<p>{checked} It has no build settings yet, so nothing fails: this is the plan for turning builds off.</p>"
        )
        return "\n".join([*header, intro, *plan_lines(plan), ""])
    return "\n".join([*header, f"<p>{checked}</p>", *gate_lines(gate), ""])


def settings_changed(data: dict) -> bool:
    """Whether the change edits the build settings, from diff's `build_settings` (each side's own). Anything but two
    equal, readable sides counts as a change, so the gate is never skipped on a guess."""
    sides = data.get("build_settings")
    if not isinstance(sides, dict):
        return True
    old, new = sides.get("old"), sides.get("new")
    return not (isinstance(old, dict) and old == new)


def compare_lockdown_lines(data: dict, gate: dict, plan: dict | None) -> list[str]:
    """With compare-to: the lockdown section after the comparison."""
    out = ["", "#### Lockdown", ""]
    if gate["mode"] == "plan":
        out.append(
            "<p>This lockfile&#39;s project has no build settings yet, so the plan doesn&#39;t fail anything:</p>"
        )
        assert plan is not None
        return out + plan_lines(plan)
    if settings_changed(data):
        out.append(
            "<p><b>This change edits the build settings</b>, so every build the lockfile needs is checked against the "
            "new ones, not only what the change adds.</p>"
        )
        return out + gate_lines(gate)
    out.append(
        "<p>The build settings are the same as on the base, so only what this change adds or makes worse fails "
        "(above).</p>"
    )
    counted = {_key(pkg.get("name")) for pkg in data["worse"] + data["new"]}
    return out + (gate_lines(gate, counted) if counted else [])


def _lockdown_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--lockdown-gate", help="what `wheelgap --fail-on missing --json` printed, for lockdown: true")
    parser.add_argument("--lockdown-gate-exit-code", type=int, default=2, help="that check's exit code")
    parser.add_argument("--lockdown-plan", help="what `wheelgap lockdown --json` printed, when the gate says plan")
    parser.add_argument("--lockdown-plan-exit-code", type=int, default=2, help="lockdown's exit code")
    parser.add_argument("--post-flag", help="create this file when the comment should be posted even on a pass")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("report", help="write the report; exit 0, 1 or 2 as the step should")
    r.add_argument("--diff-json", help="what `wheelgap diff --json` printed")
    r.add_argument("--exit-code", type=int, default=2, help="wheelgap diff's exit code")
    r.add_argument("--problem", help="diff didn't run: report this reason instead")
    r.add_argument("--lockfile", required=True)
    r.add_argument("--base", default="", help="the git ref or commit the lockfile was compared with")
    r.add_argument("--base-branch", action="store_true", help="--base is the pull request's base commit")
    r.add_argument("--head", default="", help="the commit checked, shown in the report")
    r.add_argument("--markdown", required=True, help="write the report here")
    r.add_argument("--payload", help="also write the comment API's JSON body here")
    r.add_argument("--comment-markdown", help="also write the comment's body here, as Markdown")
    r.add_argument("--verification-base", help="the full ref the gate compared against")
    _lockdown_arguments(r)
    r.add_argument("--gate-args", nargs=argparse.REMAINDER, help="the gate's diff arguments, last on the command line")
    d = sub.add_parser("lockdown", help="lockdown: true without compare-to: write the report; exit 0, 1 or 2")
    d.add_argument("--problem", help="the check didn't run: report this reason instead")
    d.add_argument("--lockfile", required=True)
    d.add_argument("--head", default="", help="the commit checked, shown in the report")
    d.add_argument("--markdown", required=True, help="write the report here")
    d.add_argument("--payload", help="also write the comment API's JSON body here")
    d.add_argument("--comment-markdown", help="also write the comment's body here, as Markdown")
    _lockdown_arguments(d)
    m = sub.add_parser("lockdown-mode", help="print plan or gate, from the check's lockdown_gate")
    m.add_argument("path")
    m.add_argument("--exit-code", type=int, default=2, help="the check's exit code")
    k = sub.add_parser("pick", help="print the id of this lockfile's comment, if there is one")
    k.add_argument("--comments", required=True, help="what `gh api --paginate` printed")
    k.add_argument("--login", required=True, help="the token's identity: only its comments are edited")
    k.add_argument("--lockfile", required=True)
    k.add_argument("--kind", choices=("compare", "lockdown"), default="compare", help="whose comment: its marker")
    g = sub.add_parser("log", help="print a file with workflow commands defused")
    g.add_argument("path")
    args = p.parse_args(argv)
    try:
        return run(args)
    except Exception as e:  # never a traceback in the log: it could quote the pull request's text
        print(f"wheelgap: the compare-to helper failed ({type(e).__name__})", file=sys.stderr)
        return 3


def _write(args: argparse.Namespace, text: str, body: str, kind: str) -> None:
    with open(args.markdown, "w", encoding="utf-8") as f:
        f.write(text)
    body = f"{marker(args.lockfile, kind)}\n{body}"
    if args.payload:
        with open(args.payload, "w", encoding="utf-8") as f:
            json.dump({"body": body}, f)
    if args.comment_markdown:
        with open(args.comment_markdown, "w", encoding="utf-8") as f:
            f.write(body)


def _lockdown_inputs(args: argparse.Namespace) -> tuple[dict | None, dict | None, str]:
    """The gate's findings and, when it says plan, the plan; or None and why not."""
    gate, problem = load_gate(args.lockdown_gate, args.lockdown_gate_exit_code)
    plan = None
    if gate is not None and gate["mode"] == "plan":
        plan, problem = load_plan(args.lockdown_plan, args.lockdown_plan_exit_code)
        if plan is None:
            gate = None
    return gate, plan, problem


def _post(args: argparse.Namespace) -> None:
    """The plan goes in the comment even though it never fails (lockdown: true with comment: true, #922)."""
    if args.post_flag:
        Path(args.post_flag).touch()


def run_lockdown(args: argparse.Namespace) -> int:
    head = args.head if SHA.match(args.head) else ""
    if args.problem is not None:
        gate, plan, problem = None, None, esc(args.problem, MAX_MESSAGE)
    else:
        gate, plan, problem = _lockdown_inputs(args)
    text = lockdown_report(gate, plan, problem, args.lockfile, head[:7])
    budget = MAX_COMMENT - len(marker(args.lockfile, "lockdown")) - 1
    if len(text) > budget:  # past LOCKDOWN_ROWS and the name caps, only a pathological report: say so, never cut it
        text = lockdown_report(None, None, "the report is too long for a comment; the log has the check.", "", "")
    _write(args, text, text, "lockdown")
    if gate is None:
        print("wheelgap: lockdown couldn't check the lockfile; the job summary and the log above say why.")
        return 2
    if gate["mode"] == "plan":
        _post(args)
        print("wheelgap: lockdown: no build settings yet, so nothing fails. The job summary has the plan.")
        return 0
    n = len(gate["blocked"]) + len(gate["missing"]) + len(gate["unknown"])
    if not n:
        print("wheelgap: lockdown: every package installs as the build settings allow.")
        return 0
    print(f"wheelgap: lockdown: {n} package{'s' * (n != 1)} fail the gate. The job summary has the details.")
    for line in lockdown_annotations(gate, args.lockfile):
        print(line)
    return 1


def run(args: argparse.Namespace) -> int:
    if args.command == "log":
        # UTF-8 whatever the runner's code page (cp1252 on Windows), so no message is lost to an encoding error.
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        with open(args.path, encoding="utf-8", errors="replace", newline="") as f:
            text = f.read()
        if text:
            print(safe_log(text.removesuffix("\n").removesuffix("\r")))
        return 0
    if args.command == "pick":
        with open(args.comments, encoding="utf-8") as f:
            found = pick(comments(f.read()), args.login, args.lockfile, args.kind)
        if found is not None:
            print(found)
        return 0
    if args.command == "lockdown-mode":
        # Nothing printed for anything else: `lockdown` or `report` then says why.
        gate, _ = load_gate(args.path, args.exit_code)
        if gate is not None:
            print(gate["mode"])
        return 0
    if args.command == "lockdown":
        return run_lockdown(args)

    head = args.head if SHA.match(args.head) else ""
    if args.problem is not None or args.diff_json is None:
        data, problem = None, esc(args.problem or "no report", MAX_MESSAGE)
    else:
        data, problem = load(args.diff_json, args.exit_code)
    gate = plan = None
    if data is not None and args.lockdown_gate is not None:
        gate, plan, problem = _lockdown_inputs(args)
        if gate is None:
            data = None
    section = compare_lockdown_lines(data, gate, plan) if data is not None and gate is not None else []
    changed = data is not None and gate is not None and gate["mode"] == "gate" and settings_changed(data)
    gate_fails = changed and bool(gate and (gate["blocked"] or gate["missing"] or gate["unknown"]))
    tail = "\n".join(section)
    budget = MAX_COMMENT - len(marker(args.lockfile)) - 1 - len(tail) - 1
    text = report(data, problem, args.lockfile, args.base, args.base_branch, head[:7], budget)
    body = report(
        data,
        problem,
        args.lockfile,
        args.base,
        args.base_branch,
        head[:7],
        budget,
        suggestions=True,
        comment=True,
        gate_args=args.gate_args,
        verification_base=args.verification_base,
        failing=gate_fails,
    )
    if tail:
        text, body = f"{text}\n{tail}\n", f"{body}\n{tail}\n"
    _write(args, text, body, "compare")
    # Counts, then the annotations: names and versions in the log could be read as workflow commands, so they're
    # only printed as plain package text, inside an annotation's escaped data.
    if data is None:
        print("wheelgap: couldn't compare the lockfiles; the job summary and the log above say why.")
        return 2
    left_out = len(data.get("not_compared", []))
    skipped = f" {left_out} target{'s' * (left_out != 1)} not compared." if left_out else ""
    said = counts(len(data["worse"]), len(data["new"]), compared(data), left_out > 0)
    print(f"wheelgap: {said}{skipped} The job summary has the details.")
    for line in annotations(data, args.lockfile):
        print(line)
    for python in moved_pythons(data):
        # As for a dropped Python: fixed text and a checked version only.
        what = f"Python {python}" if PYTHON.fullmatch(python) else "a new target Python"
        print(
            f"::warning::wheelgap: This change moves to {what}, which the new lockfile isn't made for, so installing "
            "it there fails. The job summary has the details."
        )
    for python in dropped_pythons(data):
        # A workflow command on purpose, so it can't be missed: fixed text and a version checked to be one, never
        # the reason (it quotes the pull request's lockfile).
        what = f"Python {python}" if PYTHON.fullmatch(python) else "a target Python"
        print(
            f"::warning::wheelgap: This change drops {what} support: the new lockfile's requires-python leaves it "
            "out. The job summary has the details."
        )
    if gate is not None and gate["mode"] == "plan":
        _post(args)
    if gate_fails:
        assert gate is not None
        print("wheelgap: lockdown: this change edits the build settings, and some builds fail them.")
        counted = {_key(pkg.get("name")) for pkg in data["worse"] + data["new"]}
        for line in lockdown_annotations(gate, args.lockfile, counted):
            print(line)
    return 1 if data["worse"] or data["new"] or gate_fails else 0


if __name__ == "__main__":
    sys.exit(main())
