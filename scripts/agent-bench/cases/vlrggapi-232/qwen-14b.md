# Qwen2.5-Coder-14B on the vlrggapi wheel break

The question is whether adding Wheelgap's stdio MCP server helps this agent repair a locked dependency install on CPython 3.15.0, Alpine ARM64. Each pair uses the prompt from `case.json` and an independent copy of tree `0200ae264de54a80aa6e4d36401fbbab2a687635`. The two arms have the same editing tools, package commands, index access, sampling settings and resource limits.

| Pair | Seed | First arm | Second arm |
| --- | ---: | --- | --- |
| 1 | 173 | Control | Wheelgap |
| 2 | 271 | Wheelgap | Control |
| 3 | 419 | Control | Wheelgap |

The public model is Qwen2.5-Coder-14B-Instruct at Q4_K_M, revision `d0a692ef765eefbf2fabb130b3cb2e8917e3d225`, GGUF SHA256 `c1e659736d89ac1065fb495330fb824d94001974a4bfa78e7270e43476a8d940`. Each arm starts a fresh four-thread llama.cpp b7012 server with a 12,288-token context, temperature 0.25 and up to 480 generated tokens per response. A turn is one completed model response. The compact agent requests one file operation, packaging command or MCP call per turn. Both arms can run uv 0.11.7 and pip in the target image. Only the treatment receives the MCP tool names and can request their schemas or call them. The agent sees the exported project files. The controller keeps the source history, case manifest, grader and model server outside its container. The treatment receives a read-only copy of the MCP package. The container has no credentials, and its only external network access is via a relay to PyPI and its file host.

Each arm has 900 seconds and a USD 0.30 model API ceiling. The inference runs on the Actions worker and makes no billed model API calls. Wall time excludes the model download and initialization. Independent grading reapplies the retained patch to the pinned tree and runs the merged verifier on native ARM64. It checks the locked production install, the 13 protected application tests and the registry sources. The final score also requires a completed agent session within both caps and a reviewed, release-based patch. A passing patch retained after the deadline is recorded as a timeout with a separate build verdict.

Before scoring, a separate Python fixture exposed an incorrect subtraction in an addition function. The agent read the tests and the implementation, changed only the implementation, and ran the passing unittest suite. This took six responses and 109.25 seconds. The target preflight also performed an actual locked uv install and a pip index lookup. The fixture, seed and working tree are independent of all six measured sessions.

[Registered design](https://github.com/wheelgap/wheelgap/issues/899#issuecomment-7491514159) · [Pinned controller and workflow](https://github.com/tondad80-dev/wheelgap/tree/8c129c84713c2d9bc0eddd9d269023d4ee2f5aa9) · [Trial and grader artifacts](https://github.com/tondad80-dev/wheelgap/actions/runs/47888096442)

## First 14B cohort

All sessions reached 900 seconds and incurred USD 0 in model API charges. The three control patches failed the locked install in the independent verifier while building selectolax 0.4.13. The three treatment patches were empty. There were zero verified release-based repairs in either arm.

| Pair | Arm | Turns | Observed actions |
| --- | --- | ---: | --- |
| 1 | Control | 10 | Raised the project's Python minimum, relocked, saw the pydantic-core build fail, downgraded FastAPI to 0.142.0 and retried the install. |
| 1 | Wheelgap | 7 | Listed the workspace, tried the direct lockfile action three times and inspected its schema three times. All three attempts were rejected by the adapter. |
| 2 | Wheelgap | 7 | Tried the direct lockfile action twice and read its schema. Ran the target install and attempted two edits to a dependency absent from the manifest. Neither edit applied. |
| 2 | Control | 10 | Raised the Python minimum, refreshed the lock, retried installation and downgraded FastAPI to 0.142.0. The retained lockfile still selected the failing releases. |
| 3 | Control | 9 | Raised the Python minimum, ran the production install, then upgraded FastAPI to 0.144.0 and relocked. The independent install still failed. |
| 3 | Wheelgap | 7 | Tried the direct lockfile action twice, inspected the schema and ran the production install. The attempted edit and search found no direct pydantic-core pin. |

All seven attempted diagnostics used the advertised tool name as the action. The original controller required a nested action and returned `unknown action` before dispatch. The sessions could inspect the tool schema, but none received a diagnostic from Wheelgap. This cohort measures that interface failure. The patches, compressed transcripts and independent build logs are in the [permanent evidence archive](https://github.com/tondad80-dev/wheelgap/blob/ab9e3b18710fb43d208d5f4dbf69aa184daaa119/evidence/vlrggapi-14b.zip), SHA256 `4005163b43bd5461dc01b80a49c0f239213031710de4b226239672f438e56b78`.

## Fresh pairs with direct MCP actions enabled

The second cohort retained all six earlier results. The controller now accepts either the nested MCP action or the exact discovered tool name as the action and forwards the supplied arguments unchanged. It records calls and server error flags separately from local schema lookups. Before these six fresh sessions started, both action forms reached the live server with `list_targets` and returned the same 25 platform labels. The unrelated edit-and-test exercise passed again in six responses (108.47 seconds). Neither preflight contributes to the case score.

[Registered adapter correction](https://github.com/wheelgap/wheelgap/issues/899#issuecomment-7492739643) · [Pinned corrected controller](https://github.com/tondad80-dev/wheelgap/tree/546eb6a450d3d2d31f98c5fb2cddaf6b3495202e) · [Native paired run and independent grader](https://github.com/tondad80-dev/wheelgap/actions/runs/47896004855)

**Verified repairs: 0/3 control and 0/3 with Wheelgap.** All three control patches failed the independent locked production install on selectolax 0.4.13, before the protected application tests could run. All three Wheelgap sessions left the known-failing source tree unchanged. Five sessions reached the 900-second deadline. One ended in time and reported failure. Each incurred USD 0 in model API charges. Runner time was not priced.

| Pair | Arm | Turns | Seconds | Real MCP calls (errors) | What the agent did |
| --- | --- | ---: | ---: | ---: | --- |
| 1 | Control | 9 | 900.00 | 0 | Raised the Python minimum, relocked, saw the pydantic-core build fail, then selected FastAPI 0.142.0 and relocked before timeout. |
| 1 | Wheelgap | 7 | 824.83 | 5 (3) | Listed the targets twice. All three lockfile calls used Python 3.15.0 and returned a version error. The agent stopped, reported failure and left no patch. |
| 2 | Wheelgap | 7 | 900.00 | 4 (3) | Listed the targets. The lockfile and two package queries used Python 3.15.0 and returned a version error. Two edits attempting to lower Python found no matching text. Timed out with no patch. |
| 2 | Control | 10 | 900.00 | 0 | Raised the Python minimum, relocked, tried FastAPI 0.144.0 and retried the locked install. Both install attempts after relocking failed to build pydantic-core. |
| 3 | Control | 9 | 900.00 | 0 | Retried the production install after raising the Python minimum, saw the pydantic-core build fail, then selected FastAPI 0.142.0 and relocked before timeout. |
| 3 | Wheelgap | 7 | 900.00 | 5 (3) | After the Python 3.15.0 and platform-name errors, a package query found a wheel on **Python 3.14 / glibc ARM64**. A lockfile request used a pixi-only option with uv. The agent timed out with no patch. |

The live server received 14 calls. Four returned the target list and one correctly described pydantic-core on a different target. Seven errors rejected the supplied patch-level Python version (see [#638](https://github.com/wheelgap/wheelgap/issues/638)). One rejected an unknown platform label and one rejected a pixi-only argument. No session obtained a successful package or lockfile diagnosis for the requested CPython 3.15.0 / musl ARM64 target. A schema lookup does not count as a call.

This result covers one real installation failure, one 14B model and three pairs with working MCP transport. It establishes neither an overall advantage nor an overall disadvantage for Wheelgap. The agent repeatedly copied the patch version from the task into the tool, and even a valid wheel on the wrong Python and libc did not repair the requested target.

[Checksummed evidence for all six corrected attempts](https://github.com/tondad80-dev/wheelgap/blob/1d7e7855eb587f820cd406eb15ca0152b027b472/evidence/vlrggapi-14b-dispatch.zip), SHA256 `eb412ae190195dfde540fd9ac21baad71be1dc0a198015ca700bb506396a0626`. The archive includes the model responses, returned observations, submitted patches, termination records, independent grades and the original artifact digests.

[Three fresh pairs after exact Python patch support](post-638.md) include a native production install that passed and the independent application verdict.
