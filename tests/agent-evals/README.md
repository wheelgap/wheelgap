# Agent tool-selection evaluation (#893)

This is separate from the end-to-end repair benchmark in `scripts/agent-bench/`.
The 40 fixed requests in `prompts.jsonl` are balanced across four categories.
An observation in the Claude Code runner is a fresh session, not a repair or a correct wheel answer.
Skill and MCP selection are separate experiments; run only one surface at a time.
The MCP server advertises the checkout's actual tool schemas and instructions but
never looks up packages or performs checks. All fixtures are synthetic.

## Offline tests

```sh
uv run --group dev pytest tests/test_agent_eval.py tests/test_agent_eval_evidence.py
```

## Manual live run

You need Claude Code installed. Nothing runs without `--execute`, and no live
runs are part of CI. No real package installs are needed. Choose how Claude Code
authenticates with `--auth`:

- `login` uses the login Claude Code already has. The `claude` process finds it
  itself: the runner never reads, copies or passes on credentials.
- `api-key` uses ANTHROPIC_API_KEY, with an empty home and configuration directory.

Both pass an allowlist of environment variables. With `login`, the session can
see your home directory, so its isolation rests on Claude Code's own options:
`--setting-sources project`, `--strict-mcp-config`, `--tools` and
`--permission-mode dontAsk`. They are not an operating-system sandbox.
Don't use `login` where managed settings or plugins are installed, or where a
`CLAUDE.md` or `.claude` folder sits above the system temp directory, which
holds the synthetic projects. Check the init event of a pilot for skills,
plugins and MCP servers that are not Claude Code's own.

Both surfaces offer Claude Code's `Read`, `Glob` and `Grep`, so a wheelgap call is not
the model's only way to act; the skill surface adds `Skill`. They reach only the
synthetic project: `dontAsk` denies reads outside the working directory, because no
rule allows the file tools by name. A denied read is listed under
`permission_denials` and is not an error.

`Bash`, `Edit` and `Write` are not offered. The check-wheels skill needs a shell to
do its work, so a session can select it but not carry it out, and a model that would
normally run a command first can't. Only the selection is measured.

Use a full model ID, and authorise the cost before running. Replace MODEL_ID
and CAP with your approved values. CAP is the estimated USD cap per prompt,
not a guaranteed billing ceiling; each arm runs 40 prompts. Try a few prompts first:

```sh
uv run python scripts/agent_eval.py --surface mcp --label pilot --auth login \
  --model MODEL_ID --budget CAP --prompts 1-p1,1-n1 --output /tmp/wheelgap-pilot --execute
```

A run with `--prompts` is recorded as `"partial": true` and `"complete": false`.
Leave the option out to run all 40. For the skill surface use `--surface skill`.
Keep the output outside the checkout.

For the after arm, put only the description under test in a JSON file and pass it
with `--override`, a different label and a new output directory. Production files
stay as they are, and the results record the text before and after under `changes`:

```json
{"tools": {"check_package": "The candidate description"}}
```

The MCP surface takes `tools` (descriptions by tool name) and `instructions`; the
skill surface takes `skill_description`. Keep all other settings and versions the
same in both arms.

Sessions have up to 6 turns (`--turns`), so that looking at files first doesn't hide a
later selection. They run four at a time (`--concurrency`), and rows are saved in
prompt order.
Each output directory contains metadata.json, per-prompt JSONL events and stderr,
and results.json with the complete skill content, tool schemas, server instructions,
available built-in tools, model ID, client version, date, authentication, budget and
per-group counts. `prompt_sha256` is taken with LF line endings, so it is the same on
every platform.

A session that stops at the turn limit (`"stop": "error_max_turns"`) counts, since
its selections were already made. Failures (authentication, another model, a skill
or server that didn't load, a timeout, a usage or budget limit) are recorded as
errors and excluded from rate denominators. After the first one no more sessions
start, though those already running finish. Runs without `"complete": true` must not
be presented as a full comparison.

Saved events and stderr are redacted, not byte-for-byte raw: home, temp, checkout
and workspace paths, the user and host names, email addresses, session, request and
message IDs, thinking signatures, and account and rate-limit details are replaced
with placeholders, in tool results too. The host name is matched in its own case only,
so that one which is also a word doesn't garble the text. The init and result events keep only
listed fields. Tool calls, answers, versions, usage and cost are kept. Scores come from the original events.
Sessions sometimes load one of Claude Code's own skills. Its text is replaced with a short marker that
names the skill; the check-wheels text is kept.

Hit rate is positives with any wheelgap invocation / completed positives.
False-trigger rate is negatives with any invocation / completed negatives.
Appropriate-tool rate is positives with at least one expected invocation /
completed positives. These are selections, not proof of a successful check.
The skill arm scores the check-wheels Skill invocation only.

Redaction can miss something, so review the logs before publishing them. Record the
tested repository revision along with both result directories when submitting.

## Recorded results (23 December 2026)

Three arms of 40 prompts each, run at `ba536d0` with Claude Code 2.1.357, its own login and
`claude-haiku-5-5`, with up to 6 turns and four sessions at a time. All 120 sessions
completed without errors. The two skill arms differ only in the skill's `description`.

| Prompts (positive / negative) | Skill, old description | Skill, new description | MCP: any tool | MCP: appropriate tool |
| --- | ---: | ---: | ---: | ---: |
| Install failure (5 / 5) | 4 | 5 | 5 | 4 |
| Compatibility (5 / 5) | 5 | 5 | 5 | 5 |
| Dependency change (5 / 5) | 2 | 3 | 4 | 4 |
| Release and targets (5 / 5) | 2 | 4 | 5 | 4 |
| **All (20 / 20)** | **13** | **17** | **19** | **17** |

The numbers are positive prompts where the skill or a tool was selected. For the skill, a hit is also the
appropriate tool. There were no false triggers in any arm (0 of 20).

The new description did better, so the check-wheels skill now uses it. The MCP descriptions are unchanged.
These prompts were still missed:

- **Skill, new description:** `3-p1` ("Add httpx to the project."), `3-p3` (compare the wheels in the old and
  new `uv.lock`) and `4-p3` (are the requirements ready for CPython 3.15.0 on Linux x86_64). The old
  description missed these and `1-p4`, `3-p5`, `4-p1` and `4-p2`.
- **MCP:** `3-p3` selected no wheelgap tool. `1-p3` (a Windows ARM build asks for Microsoft Visual C++) and
  `4-p4` (do the existing wheels cover 3.14t) selected only tools that aren't listed as expected for them.

What these results don't show:

- There is one run per arm, so the differences are descriptive, not statistically significant.
- The new description was written after looking at the old one's misses on these same prompts, so its gain may
  overstate what new prompts would show.
- `Bash`, `Edit` and `Write` were not offered, so sessions may behave differently from ordinary ones.
- Only one model was tested.
- Selection is measured, not whether a check was carried out or its answer was correct.
- The transcripts are redacted, as described above, not raw.

Each folder in [results/2026-12-23](results/2026-12-23) has `results.json` (model, version, date, settings,
the exact skill and tool text, and scores) and `transcripts.jsonl` (every saved event of every session, with
its `prompt_id`). `tests/test_agent_eval_evidence.py` recomputes the scores from the transcripts.

An earlier run called Gemini through a direct API; it was replaced because that wasn't the agreed method.
