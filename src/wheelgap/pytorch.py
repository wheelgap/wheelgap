"""#958: the names each PyTorch index serves, read once per index.

--dockerfile-inputs marks a line that installs with a PyTorch index option `unknown`, because pip may take any
package on the line from either index. But with `--extra-index-url`, pip and uv only take a package from the PyTorch
index if that index serves the name at all, and the index's root listing says which names it serves (a small HTML
page of anchors, one per project). With that listing, a name the index doesn't serve is checked on PyPI as usual, and
only the names it does serve stay `unknown`. With `--index-url` there is no PyPI to fall back on, so nothing is
narrowed (dockerfile.py passes no URL for such a line).

The listing only ever narrows the unknowns; it never marks anything fine. One request is sent per index URL, to
the host the Dockerfile itself names (pypi.fetch_pytorch_listing), cached on disk like the gap wheel list; a listing
that can't be read leaves every name on the line `unknown`, exactly as before. --offline skips the request the same
way.
"""

from __future__ import annotations

import re

from packaging.utils import canonicalize_name

from . import cache, pypi

# The whole request, connection to last byte: the listing is a few kilobytes.
LISTING_DEADLINE = 20.0

# `<a href="torch/">torch</a>`: one project the index serves, its href the name as the anchor text writes it.
_ANCHOR = re.compile(
    r'<a\s+href="([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)/"\s*>\s*([^<]*?)\s*</a\s*>', re.IGNORECASE | re.ASCII
)
_ANY_ANCHOR = re.compile(r"<a[\s>]", re.IGNORECASE)


def _parse(html: str) -> frozenset[str] | None:
    """The canonical names the listing serves, or None when the page isn't a listing: no anchor at all, or any anchor
    that isn't one project's `<a href="NAME/">NAME</a>` (a page of something else, which says nothing about what pip
    would find)."""
    found = list(_ANCHOR.finditer(html))
    if not found or len(found) != len(_ANY_ANCHOR.findall(html)):
        return None
    if any(m.group(1) != m.group(2) for m in found):
        return None
    return frozenset(canonicalize_name(m.group(1)) for m in found)


def listing(
    index: str, *, read_cache: bool = True, write_cache: bool = True, offline: bool = False
) -> frozenset[str] | None:
    """The canonical names the PyTorch index at `index` serves, or None: the listing couldn't be read, or --offline
    asked for no request. The disk cache answers repeats within a day unless `read_cache` is False (--online,
    --no-cache); a listing is saved only once _parse accepts it. Nothing raises."""
    if offline:
        return None
    if read_cache and (cached := cache.load_pytorch_names(index)) is not None:
        return cached
    try:
        html = pypi.fetch_pytorch_listing(index, deadline=pypi._clock() + LISTING_DEADLINE)
    except Exception:  # unreachable, refused, too large, cut off by the deadline: no answer, no error
        return None
    names = _parse(html)
    if names is not None and write_cache:
        cache.save_pytorch_names(index, sorted(names))
    return names
