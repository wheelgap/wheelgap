# Coding agents fixing wheel breaks

The first case is the ARM64 Alpine build of [axsddlr/vlrggapi#232](https://github.com/axsddlr/vlrggapi/pull/232). It asks whether access to wheelgap's MCP server changes a coding agent's ability to repair a dependency install after a Python upgrade. The unit of observation is one fresh agent session. Three pairs use the same starting files and prompt.

The [Alpine rerun after #1001](cases/vlrggapi-232/post-638.md) records all six attempts. One treatment patch installed on Alpine. It passed the application tests after two upstream import changes were added outside the timed trial.

The [md2pdf Debian amd64 case](cases/md2pdf-213/README.md) is a separate, unscored experiment. Its 3.15 upgrade was closed without merging. All six sessions use its 27 original tests.

## Prepare the six runs

Use Python 3.12+, Git 2.38+ and a directory outside both repositories. The failing starting point is the merge commit GitHub made for the pull request (`3c85851454e1`), and GitHub has since dropped it. `case.json` pins its tree instead (`start_tree`), which `bench.py prepare` exports. Rebuild that tree from the two commits GitHub keeps, the base branch and the pull request's head. `merge-tree` must print `0200ae264de54a80aa6e4d36401fbbab2a687635`.

```sh
git init /tmp/vlrggapi-source
git -C /tmp/vlrggapi-source fetch https://github.com/axsddlr/vlrggapi.git 61a77c8098cfe63e2cb57c14e0152e00b4df4021 refs/pull/232/head
git -C /tmp/vlrggapi-source merge-tree --write-tree 61a77c8098cfe63e2cb57c14e0152e00b4df4021 ea2ccb5d588dd464c9126686661d4108aa0b8646
python scripts/agent-bench/bench.py prepare /tmp/vlrggapi-source /tmp/vlrggapi-runs
python scripts/agent-bench/bench.py report /tmp/vlrggapi-runs
```

Use a new sandbox for each row. Within a pair, run the arms in printed order. Give the agent only that row's `workspace/` at the same path and its `prompt.txt`. Keep the case manifest, Git history, other runs and result files outside its view. Start with empty caches, no credentials and the same public package-index access. Match the agent, model revision, decoding settings, other tools and seed within each pair. The treatment adds the stdio server from the wheelgap revision under test (`wheelgap-mcp`). Record the revision and the tools actually called. Keep model access and billing at the controller.

Set the same hard limits on both arms before starting, **900 seconds and USD 0.30 per run**. Stop on either limit and retain the incomplete patch. A turn is one model response, including one that calls several tools. Measure wall time from agent launch to exit or cutoff, excluding sandbox and model startup. Record provider charges separately from any unpriced compute. Capture the ordered actions, errors, checks and final patch for every run. Do not retry an unsuccessful arm or substitute another agent midway through a pair.

## Run with OpenCode and a local model

The included adapter runs OpenCode 1.19.6 inside an already isolated Linux sandbox. Start a fresh llama.cpp b7012 server on its loopback interface at port 19357 for each run. Load the official Qwen2.5-Coder-3B-Instruct Q4_K_M weights (revision `f74adce6aa16316c625447af059dbebe4983757c`, file SHA256 `724fb256bec1ff062b2f65e4569e871ad2e95ab2a3989723d1769c54294730b7`). Use the model alias `wheel-bench`, Jinja tool templates, 16,384 tokens of context and three CPU threads. The three pairs can run concurrently in separate three-CPU allocations. Run the two arms within each allocation sequentially. Use the same seed for both arms of a pair, in pair order 173, 271 and 419.

Give the sandbox uv 0.11.7, the coding agent, a fresh home and the source workspace. Restrict its network access to the local inference endpoint and the public PyPI index and file hosts. OpenCode loads its model provider, the npm package `@ai-sdk/openai-compatible`, at startup, and with the network limited to PyPI it can't download it. Install it in the sandbox image beforehand at a pinned version, and record that version with the run. The adapter passes the agent only `PATH`, `HOME`, `TMPDIR`, the locale, `TERM` and its own OpenCode settings, so nothing else from the controller's environment reaches it. Install the tested `wheelgap-mcp` executable only for the treatment. From outside the sandbox, capture the adapter's JSON event stream, its exit code and wall time. Invoke this command inside it, substituting `wheelgap` for `control` in the treatment:

```sh
python /tools/run_opencode.py control /input/prompt.txt /project
```

OpenCode can read and edit the project and run uv to refresh the lock. The treatment adds the `check_lockfile` and `check_package` MCP tools. Both arms use a temperature of 0.25, a 768-token output limit per response and at most 12 steps. The adapter exits with 124 at the wall-time limit. This setup uses local inference with zero model API charges. Record other compute costs separately when measured.

## Score a stopped run

```sh
python scripts/agent-bench/bench.py verify /tmp/vlrggapi-runs/1-control/workspace
```

Use a disposable Docker BuildKit builder that can execute Linux ARM64. The verifier pins the Python 3.15.0 Alpine image and the official uv 0.11.7 release by digest, runs the upstream production install, and installs the pinned test tools under lockfile constraints. The last build step runs the original parser-helper and match-scraper tests with networking disabled. Only the files needed for grading enter the build. The target Dockerfile and scoring tests are checked against the original Git blobs.

Review the submitted diff against the starting tree for upstream release use, vendored code and changes that bypass the task. Record a fix only when the target build and tests pass, the release review passes and both limits were observed. Accept equivalent release-based fixes. If a valid repair needs a different Dockerfile, record it for manual assessment on the same target. Referee or infrastructure failures belong in the run summary.

Write a controller-owned `result.json` next to that run's `prompt.txt`. Required fields are `outcome` (fixed, failed, timeout, budget or error), `turns`, `seconds`, `usd` and `summary`. Use JSON null for unavailable measurements. For a fixed run include `verified: true` and `upstream_releases: true`. The report command prints every planned row, including those still pending.

## What the first run shows

The run in [#987](https://github.com/wheelgap/wheelgap/pull/987) doesn't measure wheelgap. It shows that the harness works: six fresh workspaces, paired arms, the deadline and the ARM64 verifier. Both arms fixed nothing (0 of 6 each), for reasons that have nothing to do with wheelgap:

- The model was Qwen2.5-Coder-3B at Q4, with 12 steps and 768 output tokens per response, which is too small for this repair.
- The shell allowlist denies `uv sync` and `pip`, so neither arm could run the install to check a fix.
- wheelgap rejects a patch-level Python such as `3.15.0`, which the prompt names, so every MCP call that passed it failed. Choosing the patch release is tracked in [#638](https://github.com/wheelgap/wheelgap/issues/638). Until then, the MCP arm starts with that handicap.

A run that measures wheelgap needs an agent and model that people use for this work, and an allowlist that lets both arms run the install.

The [14B follow-up](cases/vlrggapi-232/qwen-14b.md) uses the same case and deadlines on native ARM64 with the production install available to both arms.

## Reference observations

The install command was `uv sync --locked --no-dev --no-install-project` on the same CPython 3.15.0 ARM64 Alpine target throughout.

| Upstream revision | Production install exit | Application check |
| --- | ---: | --- |
| Initial image bump, `3c85851454e1` | 1 | Blocked at install |
| After [#235](https://github.com/axsddlr/vlrggapi/pull/235), `b29fb2f94563` | 1 | Blocked at install |
| After [#237](https://github.com/axsddlr/vlrggapi/pull/237) and the image bump, `84d3f4764bf1` | 0 | 13 passed, 21 deprecation warnings |

The releases in the upstream repair upgraded selectolax (including the move to its Lexbor API) and pydantic/pydantic-core. The intermediate control used the externally fixed Python target even though its own Dockerfile still referred to the previous image. The final reference tests ran without network using the pinned root filesystem and uv binary. The historical [failed job](https://github.com/axsddlr/vlrggapi/actions/runs/41060337177/job/124078564663) and [successful build](https://github.com/axsddlr/vlrggapi/actions/runs/41569837357/job/125700167733) provide upstream CI context. These reference rows measure the fixture. The paired table measures the agents.

Running `wheelgap uv.lock -p 3.15 -t musl-aarch64 --no-dev --offline --json` with wheelgap 0.19.0 on these same references reported two source builds (pydantic-core and selectolax), then one (pydantic-core), then none. This is a tool-only diagnostic. The agent still has to identify compatible releases, adapt imports and produce a working lockfile.
