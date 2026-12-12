"""--fix: for a gap with no fix, where the wheel stands upstream (#1030).

The coverage tracker publishes one feed (pypi.UPSTREAM_STATUS_URL) with, for each package that has a gap, the state of
the wheel upstream per target: nobody has asked, an open issue asks, an open pull request adds it, the change is merged
but not released, or it is released. It is read in one request that names no package, and only says something about a
package that is positively PyPI's (the caller checks, as for gap wheels).

Everything in the feed is untrusted. A package entry that isn't exactly the expected shape is dropped whole (parse),
and so is a target's state wheelgap doesn't know. A feed that can't be fetched, has another schema, or doesn't have
the package or the target says nothing: wheelgap never guesses a state, and never fails a check because of the feed.
It never changes a status, the summary or the exit code.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

from packaging.utils import canonicalize_name

from . import cache, pypi
from .targets import Target

SCHEMA = 1
NONE, REQUESTED, PR_OPEN, MERGED, RELEASED = "none", "requested", "pr-open", "merged-unreleased", "released"
STATES = (NONE, REQUESTED, PR_OPEN, MERGED, RELEASED)
# PEP 508 names, as sources.py reads them.
_NAME = re.compile(r"[A-Z0-9]|[A-Z0-9][A-Z0-9._-]*[A-Z0-9]", re.IGNORECASE | re.ASCII)
# A link goes onto the terminal and into Markdown: https only, and nothing that could end a line, a code span or a
# link, or start a workflow command.
_URL = re.compile(
    r"https://[A-Za-z0-9.-]+(?::[0-9]+)?(?:/[A-Za-z0-9._~%!$&'*+,;=:@/-]*)?(?:[?#][A-Za-z0-9._~%!$&'*+,;=:@/?-]*)?",
    re.ASCII,
)
_URL_MAX = 300
# A target key: a Python ("3.15", "3.14t") or a full label ("3.14 win-arm64"), as the tracker's blockers.json has them.
_TARGET = re.compile(r"[0-9]+\.[0-9]+t?(?: [a-z0-9][a-z0-9_.-]*)?", re.ASCII)
_MAX_RELEASE_DAYS = 3650


@dataclass(frozen=True)
class State:
    """Where one package's wheel for one target stands upstream."""

    state: str  # one of STATES
    url: str | None = None  # the issue or pull request the state was read from
    date: dt.date | None = None  # MERGED: when it was merged; PR_OPEN: its last activity
    where_to_ask: str | None = None  # NONE: the project's issue tracker
    last_release: dt.date | None = None  # the package's newest release
    median_release_days: int | None = None  # the median gap between its last releases; None: too few to say


def _url(value: object) -> str | None:
    if isinstance(value, str) and len(value) <= _URL_MAX and _URL.fullmatch(value):
        return value
    return None


def _date(value: object) -> dt.date | None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value, re.ASCII):
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        return None


def _optional(entry: dict, key: str, read) -> tuple[bool, object]:
    """(whether the field is usable, its value): absent or null is fine and gives None; present but wrong isn't."""
    raw = entry.get(key)
    if raw is None:
        return True, None
    value = read(raw)
    return value is not None, value


def _days(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= _MAX_RELEASE_DAYS:
        return None
    return value


def _entry(e: object) -> dict[str, State] | None:
    """One package's states by target key, or None if any field isn't exactly what's expected. A target whose state
    wheelgap doesn't know is left out, so a newer feed's new state says nothing instead of something wrong."""
    if not isinstance(e, dict) or not isinstance(e.get("targets"), dict):
        return None
    ok_release, last_release = _optional(e, "last_release", _date)
    ok_days, days = _optional(e, "median_release_days", _days)
    if not (ok_release and ok_days):
        return None
    out: dict[str, State] = {}
    for key, raw in e["targets"].items():
        if not (isinstance(key, str) and _TARGET.fullmatch(key)) or not isinstance(raw, dict):
            return None
        state = raw.get("state")
        if not isinstance(state, str):
            return None
        if state not in STATES:
            continue
        ok_url, url = _optional(raw, "url", _url)
        ok_date, when = _optional(raw, "date", _date)
        ok_ask, ask = _optional(raw, "where_to_ask", _url)
        if not (ok_url and ok_date and ok_ask):
            return None
        if state in (REQUESTED, PR_OPEN, MERGED) and url is None:
            return None  # the feed's own rule: each of these states can be traced to a link
        out[key] = State(state, url, when, ask, last_release, days)  # type: ignore[arg-type]
    return out


def parse(data: object) -> dict[str, dict[str, State]] | None:
    """The feed's usable packages, by canonical name, or None if the document itself isn't the expected shape (or
    schema)."""
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("packages"), dict):
        return None
    out: dict[str, dict[str, State]] = {}
    for name, raw in data["packages"].items():
        if not (isinstance(name, str) and _NAME.fullmatch(name)):
            continue
        entry = _entry(raw)
        if entry:
            out[canonicalize_name(name)] = entry
    return out


def look_up(feed: dict[str, dict[str, State]], key: str, target: Target) -> State | None:
    """The package's state for the target: the exact target first ("3.14 win-arm64"), else its Python ("3.14"), since
    most upstream states are per Python but Windows on ARM and musl gaps often aren't. None: the feed doesn't say."""
    entry = feed.get(key)
    if entry is None:
        return None
    return entry.get(target.label(True)) or entry.get(target.python)


def load(*, read_cache: bool = True, write_cache: bool = True) -> dict[str, dict[str, State]] | None:
    """The feed, from the cache (cache.UPSTREAM_STATUS_MAX_AGE) or fetched from pypi.UPSTREAM_STATUS_URL, or None: it
    couldn't be fetched or read. A feed parse() accepts is kept in the cache if write_cache is True. A fetch that
    fails is remembered for cache.UPSTREAM_STATUS_RETRY_AGE (if write_cache is True), and while read_cache is True
    the feed isn't asked for again in that time (#1055): it only adds a hint line, so it mustn't slow every run."""
    if read_cache:
        cached = cache.load_upstream_status(pypi.UPSTREAM_STATUS_URL)
        if cached is not None and (feed := parse(cached)) is not None:
            return feed
        if cache.upstream_status_failed_recently(pypi.UPSTREAM_STATUS_URL):
            return None
    try:
        data = pypi.fetch_upstream_status()
    except Exception:  # unreachable, a timeout, an HTTP error, a body that isn't JSON or is too big...
        if write_cache:
            cache.save_upstream_status_failure(pypi.UPSTREAM_STATUS_URL)
        return None
    feed = parse(data)
    if feed is not None and write_cache:
        cache.save_upstream_status(pypi.UPSTREAM_STATUS_URL, data)
    return feed


def _day(d: dt.date) -> str:
    return f"{d.day} {d.strftime('%b')} {d.year}"


def text(name: str, state: State) -> str | None:
    """What --fix says about a gap with no fix, or None where there is nothing to add (released: the next check picks
    the wheel up itself). `name` is the package's name as the report shows it."""
    if state.state == RELEASED:
        return None
    if state.state == NONE:
        said = "no issue or pull request asks for this wheel yet"
        return said + (f": ask at {state.where_to_ask}" if state.where_to_ask else "")
    if state.state == REQUESTED:
        return f"an open issue asks for this wheel: {state.url}"
    if state.state == PR_OPEN:
        active = f", last active on {_day(state.date)}" if state.date else ""
        return f"an open pull request adds this wheel{active}: {state.url}"
    merged = f" on {_day(state.date)}" if state.date else ""
    said = f"a change that adds this wheel was merged{merged} but isn't released yet: {state.url}"
    if state.median_release_days is not None:
        said += f"; {name} usually releases every ~{state.median_release_days} days"
        if state.last_release:
            said += f" (last on {_day(state.last_release)})"
    return said


def to_json(name: str, state: State) -> dict[str, object]:
    """--json --fix (and the MCP): a no-fix cell's `upstream`. `text` is the line the report prints, or None where it
    prints none (released), so the Action's watch issue says the same without building it again."""
    return {
        "state": state.state,
        "text": text(name, state),
        "url": state.url,
        "date": None if state.date is None else state.date.isoformat(),
        "where_to_ask": state.where_to_ask,
        "last_release": None if state.last_release is None else state.last_release.isoformat(),
        "median_release_days": state.median_release_days,
    }
