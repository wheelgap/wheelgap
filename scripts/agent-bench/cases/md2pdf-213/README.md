# md2pdf on CPython 3.15.2 (outside the score)

[md2pdf#213](https://github.com/jmaupetit/md2pdf/pull/213) upgraded the Python image. Its [Debian amd64 CI job](https://github.com/jmaupetit/md2pdf/actions/runs/44333084062/job/134902380382) failed at the locked install. The project closed the upgrade without merging it. Per the [maintainer's decision](https://github.com/wheelgap/wheelgap/issues/899#issuecomment-7526860369), this case stays outside the score for upstream-accepted repairs.

| Reference on the same Python, uv and image | Locked install | Tests |
| --- | --- | --- |
| Original tree, `6fd3fbcc59c0` | Fails building dependencies including librt 0.8.1 | Never reached |
| Original tree with an independently repaired lockfile from published releases | Passes | 27/27 original tests |
| Later upstream dependency files from `b49acf6fad7c` with original source and tests | Passes | 25/27 original tests. Two CLI error messages differ |
| Entire later upstream revision, including its own tests | Passes | 27/27 of that revision's tests |

[Reference build logs](https://github.com/tondad80-dev/wheelgap/actions/runs/48029167535) · [Independent reference lockfile](https://github.com/tondad80-dev/wheelgap/blob/b289654540672c1dbe4dacf838b34ca8f7e75a25/checks/md2pdf-213.lock)

## Prepare and verify a run

Use an external working directory and a native Debian-compatible amd64 Docker builder. From the Wheelgap repository:

```sh
git init /tmp/md2pdf-source
git -C /tmp/md2pdf-source fetch --depth=1 https://github.com/jmaupetit/md2pdf.git 10b0deddfd56792b1f4347237ab0dc702cd22d58
uv run python scripts/agent-bench/bench.py prepare /tmp/md2pdf-source /tmp/md2pdf-runs --case md2pdf-213
uv run python scripts/agent-bench/bench.py verify /tmp/md2pdf-runs/1-control/workspace --case md2pdf-213 --source /tmp/md2pdf-source
```

The last command fails on the unchanged workspace. Give each agent only its workspace and prompt. The controller keeps the reference lock, Git history, other arms and verifier outside the workspace. Each of the three pairs uses the same original 27 tests. The verifier restores original sources and tests, carries only the submitted dependency manifests into the build, preserves required dependencies and test/build settings, and checks distribution sources. Review the submitted diff for any task bypass before recording a verified repair.

The pinned images use CPython 3.15.2 and uv 0.13.9. The initial install is `uv sync --extra cli --extra latex --locked --no-install-project --no-editable`. The verification stage installs the project, includes the font used by the PDF text test and runs the original suite with networking disabled. The model API cap, wall-time cap, seeds and arm order are the same as for the [14B vlrggapi runs](../vlrggapi-232/qwen-14b.md).

## Three matched pairs outside the score

**0/3 verified repairs without Wheelgap and 0/3 with Wheelgap.** Every submitted patch was empty. The independent grader reproduced the original locked install failure, so none of the attempts reached the 27-test suite. All three treatment sessions had discoverable MCP tools and made zero calls. A separate direct query for the exact Python and Debian platform identified five source builds, including librt. That query was outside the agent sessions.

The starting tree and prompt were identical for all six sessions. Pair seeds were 173, 271 and 419. Control ran first in pairs 1 and 3. The unrelated calibration passed in six turns and 88.95 seconds on the x86-64 runner. Every session reached the 900-second time limit. Model API charges were USD 0. Hosted compute was not priced.

| Pair and arm | Turns | Seconds | What the agent did |
| --- | ---: | ---: | --- |
| 1 control | 72 | 900.04 | Repeatedly searched for a requirement string absent from the lockfile. All 35 attempted replacements failed. |
| 1 Wheelgap | 18 | 900.00 | Searched for the same string and tried eight literal replacements. None applied. |
| 2 Wheelgap | 7 | 900.00 | Attempted two replacements, then reproduced the locked install failure with both extras. |
| 2 control | 41 | 900.00 | Read the project manifest and tried 19 replacements of the absent requirement string. |
| 3 control | 89 | 900.01 | Read the project manifest and tried 43 replacements of that string. |
| 3 Wheelgap | 9 | 900.00 | Attempted two literal replacements, then ran the unchanged install three times and observed dependency build failures. |

The agent tried to change the string `librt==0.8.1` directly. The uv lockfile stores the package name and version as separate TOML fields. No session produced a refreshed lock. The independently repaired lock and the later upstream files are reference controls only.

[Native paired run and independent grader](https://github.com/tondad80-dev/wheelgap/actions/runs/48174667162) · [Direct MCP and reference verification](https://github.com/tondad80-dev/wheelgap/actions/runs/48175723032) · [Checksummed transcripts and patches for both cases](https://github.com/tondad80-dev/wheelgap/blob/968d61aacc600ce50b2a3d097412771c31990574/evidence/wheelgap-899-exact-python.zip)
