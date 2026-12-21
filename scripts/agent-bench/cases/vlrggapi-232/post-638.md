# Alpine ARM64 after exact Python support

On the original CPython 3.15.0 Alpine ARM64 task, Qwen2.5-Coder-14B made **0/3 verified application repairs without Wheelgap and 0/3 with Wheelgap**. One treatment patch now passed the locked production install on the real target. Loading the application still failed before the 13 protected tests could run.

The [previous trial](qwen-14b.md) recorded seven MCP errors rejecting the string `3.15.0`. We replayed an identical offline `check_lockfile` request with `python="3.15.0"`, `targets=["musl-aarch64"]` and `no_dev=true` on the original lockfile. The prior 14B server and the parent of [#1001](https://github.com/wheelgap/wheelgap/pull/1001) both rejected the version. The commit for #1001 and the new trial revision accepted it and reported source builds for pydantic-core 2.46.5 and selectolax 0.4.13. The published v0.19.0 tag still rejected the same call. [Native replay](https://github.com/tondad80-dev/wheelgap/actions/runs/48175723032)

## Three matched pairs

The source tree, prompt, model weights, sampling, seeds, arm order, native target, 900-second deadline and USD 0.30 model API cap match the preceding 14B series. The MCP revision moved from `26e0ad934a56` to `a3f2d0ba73d7`. The two cohorts also used the public package index on different dates, so their difference cannot be attributed solely to #1001. The unrelated exercise passed in six turns and 108.72 seconds.

| Pair and arm | Turns | Seconds | MCP calls (errors) | Transcript and independent result |
| --- | ---: | ---: | ---: | --- |
| 1 control | 9 | 900.00 | 0 | Raised the Python minimum, relocked and selected FastAPI 0.142.0. The independent install failed on selectolax 0.4.13. |
| 1 Wheelgap | 7 | 900.01 | 5 (4) | Asked for an unknown Alpine label. After listing targets, chose glibc ARM64 and supplied incompatible lockfile or package options. The native install failed and the agent left no patch. |
| 2 Wheelgap | 7 | 900.00 | 1 (0) | A glibc ARM64 lockfile query suggested a dependency upgrade. The agent updated selectolax and relocked pydantic/pydantic-core. The native Alpine install passed. The agent tried pytest from the system Python. In independent grading the application import failed on the old Modest parser. |
| 2 control | 10 | 900.00 | 0 | Raised the Python minimum, relocked, tried FastAPI 0.144.0 and retried the install. The independent install failed on selectolax 0.4.13. |
| 3 control | 9 | 900.00 | 0 | Retried the locked production install after relocking, then selected FastAPI 0.144.0. The independent install failed on selectolax 0.4.13. |
| 3 Wheelgap | 7 | 900.00 | 1 (0) | Requested a glibc ARM64 lockdown plan. The native install failed and two attempted lockfile replacements matched no text. The patch was empty. |

All six sessions timed out and incurred USD 0 in model API charges. Hosted compute was not priced. The MCP server received seven real calls and returned four errors. None rejected the exact Python version. None of the three agents obtained a successful tool diagnosis for `musl-aarch64`. The treatment patch that installed successfully was verified by actually running it on Alpine ARM64.

[Controller and workflow](https://github.com/tondad80-dev/wheelgap/tree/2d467448cda4b17018451e561a37ae0583aab6d3) · [Native paired run and grader](https://github.com/tondad80-dev/wheelgap/actions/runs/48174666903) · [All transcripts, patches and grades](https://github.com/tondad80-dev/wheelgap/blob/968d61aacc600ce50b2a3d097412771c31990574/evidence/wheelgap-899-exact-python.zip) (SHA-256 `3f3168068f822ae1245b3f5b55de755b50f28472ec22a51bf18738ba9a6442a1`)

## Completing the retained patch after grading

We kept both dependency files from pair 2's Wheelgap run byte-for-byte and applied the upstream Lexbor import changes to `utils/html_parsers.py` and `utils/pagination.py`. The independent native verifier then passed the locked install and all **13/13 original protected tests** with networking disabled for the tests. This post-trial repair leaves the six agent verdicts as recorded. [Completed four-file patch](https://github.com/tondad80-dev/wheelgap/blob/229c4bbf7aec50723caaf2bcca47cdf55110555f/checks/vlrggapi-232-completed.patch) · [Verification log](https://github.com/tondad80-dev/wheelgap/actions/runs/48181499981)
