"""Check that the PyPI mirrors --dockerfile-inputs reads as PyPI still serve PyPI's simple pages unchanged (#690).

    uv run python scripts/check_pypi_mirrors.py                    # every mirror in PYPI_MIRRORS
    uv run python scripts/check_pypi_mirrors.py urllib3 pydantic   # other projects than the default ones
    uv run python scripts/check_pypi_mirrors.py --host repo.huaweicloud.com --path /repository/pypi/simple

For each mirror and project, this fetches the mirror's simple page and PyPI's (https://pypi.org/simple/NAME/) and
compares every file PyPI lists:

- **missing**: the mirror doesn't list it. A few of the newest files is lag; many, or old ones, is a partial mirror.
- **hash**: the sha256 in the link's fragment differs, or the mirror gives none.
- **requires-python**: the `data-requires-python` attribute differs (pip skips a release whose range excludes the
  Python, and a mirror without it makes pip pick a release that won't install).
- **yanked**: the `data-yanked` attribute is there on one page and not on the other (pip skips a yanked release
  unless a pin names it exactly, so a mirror that drops the mark makes pip pick it: on repo.huaweicloud.com, pip
  picks the yanked urllib3 2.0.1 for `urllib3<2.0.2` on 2026-12-07, where PyPI gives 1.26.20).

A mirror passes when nothing but a little lag is found. The default projects are wheelgap (small and new, so a
partial mirror lacks it), urllib3 and pydantic (several yanked releases each) and numpy (many files, with
requires-python ranges). A dev script, so it downloads with urllib rather than wheelgap's pypi.fetch_json, and it
never runs in CI.
"""

from __future__ import annotations

import argparse
import sys
import urllib.request
from html.parser import HTMLParser

from wheelgap.dockerfile import PYPI_MIRRORS

DEFAULT_PROJECTS = ("wheelgap", "urllib3", "pydantic", "numpy")
LAG = 20  # files PyPI lists that a mirror may still be syncing


class _Links(HTMLParser):
    """Each file link of a simple page: filename -> (sha256 or None, data-requires-python, has data-yanked)."""

    def __init__(self) -> None:
        super().__init__()
        self.files: dict[str, tuple[str | None, str | None, bool]] = {}
        self._attrs: dict[str, str | None] | None = None
        self._text = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._attrs, self._text = dict(attrs), ""

    def handle_data(self, data: str) -> None:
        if self._attrs is not None:
            self._text += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._attrs is not None:
            href = self._attrs.get("href") or ""
            sha = href.partition("#sha256=")[2] or None
            name = self._text.strip() or href.split("#")[0].rsplit("/", 1)[-1]
            self.files[name] = (sha, self._attrs.get("data-requires-python"), "data-yanked" in self._attrs)
            self._attrs = None


def _page(url: str) -> dict[str, tuple[str | None, str | None, bool]]:
    request = urllib.request.Request(url, headers={"Accept": "text/html", "User-Agent": "wheelgap-mirror-check"})
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 (fixed https URLs)
        links = _Links()
        links.feed(response.read().decode("utf-8"))
    return links.files


def check(base: str, project: str, pypi: dict[str, tuple[str | None, str | None, bool]]) -> list[str]:
    mirror = _page(f"{base}/{project}/")
    problems: list[str] = []
    missing = [name for name in pypi if name not in mirror]
    if len(missing) > LAG:
        problems.append(f"{project}: {len(missing)} of PyPI's {len(pypi)} files missing, e.g. {missing[0]}")
    for name, (sha, requires, yanked) in pypi.items():
        if name not in mirror:
            continue
        m_sha, m_requires, m_yanked = mirror[name]
        if m_sha != sha:
            problems.append(f"{project}: {name}: sha256 {m_sha} where PyPI has {sha}")
        if m_requires != requires:
            problems.append(f"{project}: {name}: data-requires-python {m_requires!r} where PyPI has {requires!r}")
        if m_yanked != yanked:
            problems.append(
                f"{project}: {name}: data-yanked {'set' if m_yanked else 'missing'} where PyPI has it "
                f"{'set' if yanked else 'missing'}"
            )
    if missing and len(missing) <= LAG:
        print(f"    {project}: {len(missing)} file(s) not synced yet (lag), e.g. {missing[0]}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("projects", nargs="*", default=list(DEFAULT_PROJECTS))
    parser.add_argument("--host", help="check this host instead of the listed mirrors (with --path)")
    parser.add_argument("--path", default="/simple", help="the simple index path on --host")
    args = parser.parse_args(argv)
    mirrors = {args.host: args.path} if args.host else PYPI_MIRRORS
    pypi = {project: _page(f"https://pypi.org/simple/{project}/") for project in args.projects}
    failed = False
    for host, path in mirrors.items():
        base = f"https://{host}{path}"
        print(f"{base}")
        problems = [problem for project in args.projects for problem in check(base, project, pypi[project])]
        for problem in problems[:20]:
            print(f"    {problem}")
        if len(problems) > 20:
            print(f"    … and {len(problems) - 20} more")
        print("    ok" if not problems else f"    FAILED: {len(problems)} difference(s)")
        failed = failed or bool(problems)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
