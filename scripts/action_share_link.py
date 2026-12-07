"""The checker link the Action puts at the end of a public repository's job summary.

The rules are in src/wheelgap/share.py, which `wheelgap --share` also uses. This helper adds the Action's own gate: the
`share` input "true", a public github.com repository (the step passes `github.*` values through env), and no --dist.
It loads share.py by path, since the runner's Python (3.9+) can't import the package.

`--check ARGS...` exits 0 when the inputs and args allow a link, so the step can skip the `--json` run otherwise.
`ARGS...` with that run's JSON on stdin prints the link, or nothing.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

_SHARE = Path(__file__).resolve().parent.parent / "src" / "wheelgap" / "share.py"
_spec = importlib.util.spec_from_file_location("wheelgap_share", _SHARE)
share = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(share)


def enabled(environ) -> bool:
    """A public github.com repository with share on (the step passes `github.*` values through env)."""
    return (
        environ.get("WHEELGAP_SHARE", "") == "true"
        and environ.get("WHEELGAP_REPO_PRIVATE", "") == "false"
        and environ.get("WHEELGAP_SERVER_URL", "") == share.SERVER
        and share.REPO.fullmatch(environ.get("WHEELGAP_REPO", "")) is not None
        and not environ.get("WHEELGAP_DIST", "")
    )


def allowed(argv, environ) -> bool:
    return enabled(environ) and share.args_allowed(argv)


def share_url(argv, report: dict, environ) -> str | None:
    """The checker URL for this run, or None when the page can't rerun exactly this check."""
    if not allowed(argv, environ):
        return None
    return share.share_url(argv, report, environ["WHEELGAP_REPO"])


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--check"]:
        return 0 if allowed(argv[1:], os.environ) else 1
    try:
        report = json.load(sys.stdin)
    except ValueError:
        return 0
    url = share_url(argv, report, os.environ) if isinstance(report, dict) else None
    if url:
        print(url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
