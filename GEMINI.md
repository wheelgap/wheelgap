# Check wheels with wheelgap

This is the context file for the wheelgap Gemini CLI extension. Contributing to
wheelgap itself? Read [AGENTS.md](AGENTS.md) instead.

wheelgap tells you, per package and target Python and platform, whether pip or uv
installs a prebuilt **wheel**, builds from **source** (slow, needs a compiler) or
finds nothing (**missing**). The extension starts its MCP server with
`uvx --from wheelgap wheelgap-mcp`, so only [uv](https://docs.astral.sh/uv/) has to be installed.

## When to use it

- An install or Docker build failed compiling a Python package: "Failed building wheel for",
  "Microsoft Visual C++ 14.0 or greater is required", "command 'gcc' failed", "No matching distribution found".
- The user is moving to Linux ARM64, Alpine, Windows on ARM, a new Python version or a free-threaded build.
- Before adding or upgrading a dependency, changing the Python version or a Dockerfile's base image.
- The user asks "will our dependencies install on X?"

## How to use it

- If the server exposes `check_project`, call it first for a project folder and read `targets_from`. A null `ok`
  is no verdict: ask the user for the deployment Python and platforms, then call `check_lockfile` with `python`
  and `targets`. If `check_project` isn't listed, uvx is reusing an older copy of wheelgap: tell the user to run
  `uvx --refresh --from wheelgap wheelgap-mcp --version` once, and use `check_lockfile` meanwhile.
- For a Dockerfile, call `check_dockerfile`; for a failed install log, `explain_install_failure` with the
  `python` and `targets` of the machine it ran on; for one package, `check_package`.
- Pass paths as absolute paths, since the server's working directory may not be the project.
- With gaps, read each gap's `fix`: `check_project` returns it already, and `check_lockfile` and
  `check_dockerfile` return it when called again with `fix: true` (the other tools don't take `fix`).
  Lead with the official upgrade it names. Entries in `gap_wheels` are
  unofficial builds from PyPI sdists: say so and ask before installing from that index or adding it to project files.
- `unknown` means a lookup failed, never that the package is fine, and `skipped` packages weren't checked.

Without the MCP tools, run the command line: `uvx wheelgap@latest -p 3.13 -t linux-aarch64 --json`
(always pass the project's Python and platforms), `--fix` for each gap's way out, `--from-log install.log`
for a failed install and `--suggest-targets` to read the targets from CI files and Dockerfiles.
Full reference: [docs/mcp.md](https://github.com/wheelgap/wheelgap/blob/main/docs/mcp.md) and
[docs/cli.md](https://github.com/wheelgap/wheelgap/blob/main/docs/cli.md).
