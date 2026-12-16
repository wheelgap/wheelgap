# AI coding agents

There are four ways to give a coding agent wheelgap: a few lines in your project's
[`AGENTS.md`](#for-your-projects-agentsmd), the `check-wheels` skill, a Cursor rule, or the
[MCP server](mcp.md). GitHub's Copilot coding agent needs one extra workflow, covered in
[its own section](#github-copilot-coding-agent). For an agent or script that runs the command line itself, the
[agent recipe](recipes.md#using-wheelgap-from-an-agent-or-script) covers the exit codes and reading `--json`.

## For your project's AGENTS.md

Most coding agents (Codex, GitHub Copilot's coding agent, Cursor, Jules, Amp, and Claude Code through a
`CLAUDE.md` that points to it) read an `AGENTS.md` in the project they work on. Paste this block into yours:
it reaches all of them, with nothing to install but [uv](https://docs.astral.sh/uv/).

```markdown
## Python dependencies: check wheels with wheelgap

When you add or upgrade a dependency, change the Python version, or change a Dockerfile's base image:

- Run `uvx wheelgap@latest --json` before the change and again after it (once the lockfile is updated), and
  compare. It takes the Python and platforms from `[tool.wheelgap]` in `pyproject.toml`; if there is no such
  table, ask which Python and platforms to check rather than running without them.
- When the Python version changes, update `python` in `[tool.wheelgap]` and run again without `-p`: a `-p`
  replaces every Python in the table rather than adding one.
- For a Docker image, run `uvx wheelgap@latest --dockerfile PATH/TO/Dockerfile --dockerfile-inputs --json`, so it
  checks what the image installs. If the image is built from another folder than the Dockerfile's (as in
  `docker build -f docker/Dockerfile .`), add `--dockerfile-context` with that folder. If it can't read the
  image, pass `-p` and `-t` too. With `summary.complete: false`, say the answer may miss what a `RUN` line
  installs.
- Don't trust the exit code alone (0 nothing fails the project's settings, 1 something does, 2 bad input): read
  `summary.with_gaps`, which counts every gap, and each package's `results`. `unknown` means it couldn't be
  checked: never report it as fine. Pass on any `wheelgap: note:` lines from stderr: they say what the answer
  doesn't cover.
- With gaps, run again with `--fix --json` and prefer the official upgrade it names (`kind: upgrade`). Ask
  before applying one that is a pre-release (`prerelease: true`) or needs uv's exclude-newer moved
  (`exclude_newer` is set).
  `gap_wheel` fixes are unofficial builds: ask before adding their index.
- When a `pip install` or `uv sync` fails building a package ("Failed building wheel for NAME", "Failed to build
  `NAME==VERSION`"), don't guess at compilers or system packages first. Save the output and run
  `uvx wheelgap@latest --from-log install.log -p PYTHON -t PLATFORM --json` with the Python and platform the
  install ran on (`linux-x86_64`, `linux-aarch64`, `musl-x86_64` or `musl-aarch64` for Alpine, `macos-arm64`,
  `macos-x86_64`, `win-amd64`, `win-arm64`): it names the packages that failed, why no wheel fit, and the release that has one. Prefer that
  release over installing build tools.
```

The block takes the targets from the project's [`[tool.wheelgap]`](configuration.md) table, so the agent
never has to guess `-p` and `-t`. Set it to what you ship, for example:

```toml
[tool.wheelgap]
python = ["3.13"]
targets = ["linux-x86_64", "linux-aarch64"]
```

No table yet? `uvx wheelgap@latest --suggest-targets` reads your CI and Dockerfiles and suggests one. Without
the table, change the block's command to pass `-p` and `-t` itself, as in
`uvx wheelgap@latest -p 3.13 -t linux-x86_64,linux-aarch64 --json`.

## No shell? Read the data API

Fetch `https://wheelgap.github.io/tracker/data/packages/NAME.json` for a public PyPI package. Lowercase `NAME` and replace each run of `-`, `_` or `.` with a single `-`. For example, open [the NumPy record](https://wheelgap.github.io/tracker/data/packages/numpy.json).

`version` is the release scanned and `generated` is the scan time. `results` maps each Python/platform label to its status, such as `"3.13 linux-aarch64": "wheel"`: `wheel`, `source` (builds from source on install), `missing` (can't install), `unknown` (the lookup failed) or `bundled` (Pyodide only: Pyodide ships its own build; `bundled[label].bundled_version` is its version and `vs_latest` compares it with `version` as `same`, `older` or `different`, all `null` if unknown). `results` covers the package's own files only: `install` (top 500 packages only) covers eight 3.14 and 3.14t labels, giving each one's `status` for the whole dependency tree (or `not_checked`), with the `blockers`, so a `wheel` in `results` can still mean a dependency builds from source. Results assume glibc 2.36, musl 1.2 and macOS 14.0. On another system, older or newer, a result can differ (a `source` on macOS 15 may be a wheel there), so run the CLI with `--glibc`, `--musl` or `--macos`. Read `error` if the lookup failed. `notes` lists workarounds, `changes` lists recent status changes, and `drops` lists releases that lost a wheel.

The tracker refreshes with the nightly scan and covers the latest release of each of the top 5,000 PyPI packages: a 404 means the package isn't among them or the name isn't normalized, and a missing label (Python 3.12, say) means that target isn't scanned. Neither means there's no wheel. Use the CLI or MCP for exact pins, dependency trees (`--deps`) and lockfile checks. See the [tracker Data API](https://wheelgap.github.io/tracker/api/) for the schema.

## The check-wheels skill

wheelgap ships a **`check-wheels` skill** that teaches coding agents to run it, read its JSON and suggest fixes. It
follows the open [Agent Skills](https://agentskills.io/) format.

**Claude Code** (install from the wheelgap repository as a plugin):

```text
/plugin marketplace add wheelgap/wheelgap
/plugin install wheelgap@wheelgap
```

On Claude Code 2.1.275 or later, `/plugin install wheelgap --marketplace wheelgap/wheelgap` does both in one step.

### Other coding agents

Codex, Cursor, GitHub Copilot and the other agents the [skills CLI](https://www.skills.sh/docs) supports install the
same skill with:

```bash
npx skills add wheelgap/wheelgap
```

It lists `check-wheels`, the one skill in the repository, and installs it for the agents you pick. The skill stays in
the Claude Code plugin's folder: the CLI finds it through the repository's
[`.claude-plugin/marketplace.json`](https://github.com/wheelgap/wheelgap/blob/main/.claude-plugin/marketplace.json),
so there is one copy. The skill needs only a shell that can run `uvx wheelgap@latest`, so [uv](https://docs.astral.sh/uv/)
must be installed. Without uv, the skill tells the agent to ask you first and offers `pipx run wheelgap` instead.

To install by hand, copy
[`integrations/claude-code/skills/check-wheels/`](https://github.com/wheelgap/wheelgap/tree/main/integrations/claude-code/skills/check-wheels)
into your project's `.agents/skills/` folder.

## Check before installing a dependency

The Claude Code plugin also has a non-blocking `PreToolUse` hook for simple `uv add`, `uv pip install`,
`pip install`, `poetry add` and `pdm add` commands. It needs Python 3.11 or later as `python3` on PATH
and uv (with an older Python it says the check was skipped). Only literal package names and exact
`NAME==VERSION` pins are checked. For `uv add` the hook reads past `--dev`, `--group GROUP` and
`--optional EXTRA` (including the equals forms for flags with values). For `pip install` and
`uv pip install` it reads past `-U` / `--upgrade` and `-q` / `--quiet`.
A leading `cd backend &&` checks from that directory when it resolves inside the project;
absolute paths, parent traversal, shell expansions and other compound commands are skipped.
Other options (including alternate indexes, requirements files and binary-selection flags), URLs
and names that are also files or folders in the project are skipped. It uses the project's `[tool.wheelgap]` Python and targets,
or reads them with `--suggest-targets` when missing; it never guesses missing targets.

The hook runs `uvx wheelgap@latest` with `--deps --explain --suggest --json`, keeping the normal cache.
Package names and versions are looked up on PyPI; known alternate indexes and offline settings are skipped.
For a package with a gap it adds advisory context such as:

```text
pydantic_core 2.27.0: no wheel for Python 3.14 on linux-x86_64; 2.35.0 has one
```

A dependency of the package being installed gets the name of what brings it in, and no release of its own, since
that package may pin it (pydantic pins pydantic-core exactly): `pydantic_core (needed by pydantic) 2.27.0: no wheel
for Python 3.14 on linux-x86_64` for `uv add pydantic==2.10.0`. Names are spelt as PyPI spells them.

Clean checks are silent. Target discovery and the dependency check share a 20-second limit. On timeout the
hook reports only that it did not finish, never that the dependencies are compatible. The install still
runs through Claude Code's normal permission checks: the hook never changes the command or blocks it.

## Check after changing dependencies

The plugin's non-blocking `PostToolUse` hook runs after every Bash call and after Edit or Write of a lockfile,
requirements file or project configuration (`pyproject.toml`, `uv.toml`, `.python-version`, the root Dockerfile and
others). It compares tracked lockfiles and pinned requirements with the committed input at HEAD, read into a
temporary directory, not necessarily the previous tool call, so its first run in a session also reports
uncommitted changes made before the session. A configuration change re-checks every tracked input. Each run
starts with a few quick `git` calls; wheelgap itself runs (and looks packages up) only when an input or the
configuration differs from HEAD, and at most once per state of the files: a check that can't finish says so once,
and after a timeout it's tried once more.
Explicit project targets or `--suggest-targets` are used; old/new Python or Docker image comparisons are
preserved when applicable. A changed `.python-version` replaces the Pythons found in CI and Dockerfiles for the
comparison; an unchanged one doesn't. New or worsened gaps are reported with official upgrade advice when
available; for a package that another one brings in, it names that package instead, since the upgrade can need
that package's too.
Unchanged input fingerprints and reported gap cells are cached per project/session in
`~/.cache/wheelgap/post-tool-use/` and deleted after 30 days unused; no project files are changed by the hook.

Both hooks share the same configuration and private-index refusals, `uvx --no-config wheelgap@latest`
runner and 20-second time budget. Timeouts and incomplete checks use the same advisory messages.
The post-change hook skips new/untracked files, missing Git/HEAD, nested projects, ambiguous sources,
unsupported input formats, requirements with includes, alternate indexes or non-exact pins, and any input when
the root Dockerfile installs from or configures another index (PyTorch's `--extra-index-url` included). It's also
skipped silently with more than 32 tracked inputs, an input over 4 MB or behind a symlink, no `git`, or a
`python3` older than 3.11.
Supported inputs are root uv.lock, pylock.toml (including named pylocks), poetry.lock, pdm.lock, Pipfile.lock
and pinned requirements files at the root or in requirements/. No guessed targets, no automatic fixes.
Set `WHEELGAP_POST_TOOL_USE=0` (or `false`, `no`, `off`) in the hook environment to opt out. The pre-install hook is unaffected.

## A Cursor rule

For a Cursor project rule instead, copy
[`integrations/cursor/wheelgap.mdc`](https://github.com/wheelgap/wheelgap/blob/main/integrations/cursor/wheelgap.mdc)
to `.cursor/rules/`.

## GitHub Copilot coding agent

GitHub's Copilot coding agent works in a GitHub Actions environment of its own, so it needs the
two repository pieces below: a workflow that installs [uv](https://docs.astral.sh/uv/) (without
it, `uvx` is not on the agent's `PATH` and every wheelgap call fails), and the instructions that
tell it when to call wheelgap at all. Copilot reads an `AGENTS.md` at the repository root since
August 2025, alongside the older `.github/copilot-instructions.md`, so the
[block above](#for-your-projects-agentsmd) reaches it as-is — no Copilot-specific file needed.

**Setup steps.** `.github/workflows/copilot-setup-steps.yml` installs uv, which makes
`uvx wheelgap@latest` work in the agent's environment. The job **must** be called
`copilot-setup-steps` (anything else is ignored), the file must be on your default branch, and
the run is capped at 59 minutes:

```yaml
name: Copilot setup steps

on:
  workflow_dispatch:
  push:
    paths: [.github/workflows/copilot-setup-steps.yml]
  pull_request:
    paths: [.github/workflows/copilot-setup-steps.yml]

jobs:
  copilot-setup-steps:
    runs-on: ubuntu-latest
    permissions:
      contents: read
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v7
        with:
          persist-credentials: false
      - uses: astral-sh/setup-uv@v10.4.2  # setup-uv has no major-only tag past v7
```

Only `steps`, `permissions`, `runs-on`, `services`, `snapshot` and `timeout-minutes` are honored
— triggers other than `workflow_dispatch` are for validating your own changes to the file. If a
step fails, the agent starts with whatever installed up to that point, so keep the setup minimal:
installing uv alone is enough for `uvx wheelgap@latest`. The agent's firewall still applies when it runs:
wheelgap reads PyPI (`pypi.org` and `files.pythonhosted.org`), which GitHub's recommended allowlist
includes, so if you replace that list with your own, add both.

**Instructions.** With an `AGENTS.md` at the root (Copilot reads it since August 2025, the same
file Codex, Cursor, Jules, Amp and Claude Code read), paste the
[block above](#for-your-projects-agentsmd) into it. For a repository that prefers GitHub's own
format, `.github/copilot-instructions.md` holds the same block — both are read, so pick one and
keep one.

**The MCP server.** Agents without a shell, or those you would rather not give one, can call
wheelgap as a tool. In the repository's **Settings > Copilot > MCP servers**, paste:

```json
{
  "mcpServers": {
    "wheelgap": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "wheelgap", "wheelgap-mcp"],
      "tools": ["*"]
    }
  }
}
```

`tools` is required by the settings — `["*"]` enables all ten tools; the server is read-only
(`check_project`, `check_package`, `check_lockfile`, `lockdown`, `check_dockerfile`, `check_dist`,
`diff_lockfiles`, `explain_install_failure`, `suggest_targets`, `list_targets`; the full list is
in [the MCP guide](mcp.md#tools)), so there is nothing to allowlist around. The server needs uv
too, so keep the setup-steps workflow above even when the agent only uses MCP. GitHub's docs
suggest verifying the startup by assigning the agent a test issue and checking the session's
"Start MCP Servers" step: a successful start lists the tools.

## The MCP server

`wheelgap-mcp` lets any agent that speaks the [Model Context Protocol](https://modelcontextprotocol.io/) call
wheelgap as a tool, with no shell access needed:

```bash
claude mcp add wheelgap -- uvx --from wheelgap wheelgap-mcp
```

[MCP server](mcp.md) has its tools and the setup for Claude Code, Cursor, VS Code, Codex, Claude Desktop, Goose, Gemini CLI, Zed, Windsurf, Cline, JetBrains AI Assistant and Junie, and Amp.
For Gemini CLI, from wheelgap 0.20.0, `gemini extensions install https://github.com/wheelgap/wheelgap` adds the server and when-to-use guidance in one step (until then, the [MCP guide](mcp.md#gemini-cli) has the `settings.json` snippet).

## Prevent source builds

When asked to stop dependencies from running build code at install time, run
`wheelgap lockdown uv.lock -p 3.13 -t linux-x86_64` with the project's deployment Python and platforms.
If it exits 1, don't apply the settings: tell the user which packages leave the plan incomplete and why,
with `--fix`'s way out. On exit 0, put the settings in the file named in the output. If that file is in a
parent folder, tell the user first: the settings then apply to every project under it.

When adding a dependency to a project that already sets `no-build = true`, check the updated lock with
`wheelgap uv.lock -p 3.13 -t linux-x86_64 --fail-on missing` for the same targets.
A git, path (other than a workspace member) or sdist-URL dependency isn't checked: uv refuses to build it
unless `no-binary-package` names it.
[Lockdown](cli.md#lockdown) explains exceptions for packages that still need source builds.
Over MCP, the `lockdown` tool returns the same plan as `wheelgap lockdown PATH --json`, for agents without a shell;
apply its `settings` only when `complete` is true.

## Contributing with an agent

Contributing to wheelgap with an agent? See
[AGENTS.md](https://github.com/wheelgap/wheelgap/blob/main/AGENTS.md).
