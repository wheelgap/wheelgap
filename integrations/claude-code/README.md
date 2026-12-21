# wheelgap for Claude Code

This plugin adds the `check-wheels` skill. It teaches Claude to find the Python dependencies that have no prebuilt
wheel for the platforms a project ships to (Linux ARM64, Alpine/musl, Windows on ARM, macOS, free-threaded Python,
Pyodide, iOS and Android), and to suggest the release or gap wheel that fixes each one. Claude uses it when a build
fails with "Failed building wheel for", when you move to ARM, Alpine or a new Python, or when you ask whether your
dependencies will install somewhere.

The plugin also warns before straightforward dependency installs when a package lacks wheels on the project's
configured or discoverable targets. This advisory Bash hook needs Python 3.11 or later as `python3` and uv,
shares a 20-second limit for target discovery and the wheel check, and never blocks the install.

The separate post-change hook compares tracked lockfiles and pinned requirements with HEAD after Bash calls and dependency edits, with a shared
20-second budget and non-blocking gap advice. It skips ambiguous/private inputs; set `WHEELGAP_POST_TOOL_USE=0`
to opt out. See [agent documentation](https://wheelgap.github.io/wheelgap/agents/) for scope and limitations.

## What it runs and fetches

- It runs `uvx wheelgap@latest` (the [wheelgap](https://pypi.org/project/wheelgap/) package from PyPI, MIT licensed),
  which needs [uv](https://docs.astral.sh/uv/); uv fetches the latest wheelgap from PyPI.
- wheelgap reads your lockfile, requirements file, `pyproject.toml`, Dockerfile or install log on your machine. It never
  uploads your files: what leaves your machine is package names and versions, as lookups. `--offline` makes none.
- A lockfile that records its files (`uv.lock`, `pylock.toml`, `poetry.lock`, `pdm.lock`) is read offline, except
  that the packages it says came from PyPI are looked up on PyPI when you check a Python outside its
  `requires-python`, and with `--online`, `--suggest`, `--fix` or `--build-info` (which also downloads sdists from
  PyPI). Other inputs look package names up on PyPI's JSON API, or on the index you set with `--index-url` or
  `WHEELGAP_INDEX_URL`.
- With `--fix`, it also reads the gap wheel list from wheelgap.github.io, in one request that names no package.
- Package names go somewhere other than PyPI or your index only with `--notes` (or `notes = true` in
  `[tool.wheelgap]`), to wheelgap.github.io for the tracker's notes; `--conda-forge`, to anaconda.org; or
  `--piwheels`, to piwheels.org. The skill may also have Claude read one package's page from the coverage tracker on
  wheelgap.github.io.
- A `pyodide-lock` given as an https URL is downloaded from that URL.

It keeps a local lookup cache (`--clear-cache` empties it) and the post-change hook's per-session fingerprints
and reported gap identities in `~/.cache/wheelgap/post-tool-use/`. No lockfile contents are stored by the hook.
Docs: https://wheelgap.github.io/wheelgap/
