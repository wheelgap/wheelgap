"""Check the recorded Claude Code results offline: the scores must follow from the stored transcripts."""

import json
from collections import defaultdict
from pathlib import Path

import pytest
from test_agent_eval import evaluation

RESULTS = Path(__file__).resolve().parent / "agent-evals" / "results" / "2026-12-23"
SHARED = [
    "model",
    "claude_version",
    "auth",
    "prompt_ids",
    "prompt_sha256",
    "per_prompt_budget_usd",
    "timeout_seconds",
    "max_turns",
    "concurrency",
    "tools",
    "instructions",
]


def report(arm):
    return json.loads((RESULTS / arm / "results.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("arm", ["skill-baseline", "skill-candidate", "mcp-baseline"])
def test_scores_follow_from_the_transcripts(arm):
    recorded = report(arm)
    sessions = defaultdict(list)
    for line in (RESULTS / arm / "transcripts.jsonl").read_text(encoding="utf-8").splitlines():
        sessions[json.loads(line)["prompt_id"]].append(line)
    rows = recorded["rows"]
    assert recorded["complete"]
    assert len(rows) == 40
    assert [row["id"] for row in rows] == list(sessions) == recorded["prompt_ids"]
    for row in rows:
        observed = evaluation.selection(
            "\n".join(sessions[row["id"]]), recorded["surface"], recorded["model"], row["exit_code"], recorded["auth"]
        )
        assert observed == {key: row[key] for key in observed}, row["id"]
        assert not observed["errors"]
    assert evaluation.summarize(rows) == recorded["summary"]


def test_arms_differ_only_in_what_is_compared():
    baseline, candidate, mcp = (report(arm) for arm in ("skill-baseline", "skill-candidate", "mcp-baseline"))
    for other in (candidate, mcp):
        assert {key: other[key] for key in SHARED} == {key: baseline[key] for key in SHARED}
        for row, same in zip(other["rows"], baseline["rows"], strict=True):
            assert all(row[key] == same[key] for key in ("id", "group", "positive", "prompt", "expected_tools"))
    assert candidate["builtin_tools"] == baseline["builtin_tools"]
    # Applying the recorded description to the baseline skill must give the candidate skill, and nothing else.
    override = {"skill_description": candidate["changes"][0]["after"]}
    skill, _, _, changes = evaluation.apply_override(override, "skill", baseline["skill"], [], "")
    assert (skill, changes) == (candidate["skill"], candidate["changes"])
