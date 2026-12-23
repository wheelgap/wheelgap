"""Offline checks for the manual agent-selection benchmark."""

import argparse
import importlib.util
import json
import subprocess
import threading
from pathlib import Path

import pytest

from wheelgap.mcp import TOOLS

ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


evaluation = load_script("agent_eval")
stub = load_script("agent_eval_stub")


def test_balanced_prompts_and_real_tool_names():
    rows = evaluation.load_prompts(evaluation.PROMPTS)
    names = {tool["name"] for tool in TOOLS}
    assert all(set(row["expected_tools"]) <= names for row in rows)
    assert len({row["group"] for row in rows}) == 4
    assert all(
        sum(row["positive"] for row in rows if row["group"] == group) == 5 for group in {row["group"] for row in rows}
    )


def transcript(surface, name, result=None, exit_code=0, model="model-version"):
    init = {
        "type": "system",
        "subtype": "init",
        "model": "model-version",
        "apiKeySource": "none",
        "skills": ["check-wheels"],
        "mcp_servers": [{"name": "wheelgap", "status": "connected"}],
    }
    content = [{"type": "text", "text": "I called a tool"}]
    if name:
        content.append({"type": "tool_use", "name": name, "input": {"skill": "check-wheels"}})
    events = [
        init,
        {"type": "assistant", "message": {"model": model, "content": content}},
        {"type": "result", **(result or {"subtype": "success", "is_error": False})},
    ]
    stdout = "\n".join(json.dumps(event) for event in events)
    return evaluation.selection(stdout, surface, "model-version", exit_code, "login")


def test_selection_counts_events_not_claims():
    assert transcript("mcp", None)["calls"] == []
    assert transcript("mcp", "mcp__wheelgap__check_package")["calls"] == ["check_package"]
    assert transcript("skill", "Skill")["calls"] == ["check-wheels"]
    assert transcript("mcp", "Skill")["calls"] == []
    assert evaluation.selection("", "mcp", "model-version", 1, "login")["errors"]


def test_turn_limit_is_an_observation():
    result = {"subtype": "error_max_turns", "is_error": True}
    row = transcript("mcp", "mcp__wheelgap__check_package", result, exit_code=1)
    assert (row["calls"], row["errors"], row["stop"]) == (["check_package"], [], "error_max_turns")


@pytest.mark.parametrize(
    ("result", "exit_code", "model"),
    [
        # As Claude Code 2.1.357 reports an API error: an error despite the subtype.
        ({"subtype": "success", "is_error": True, "api_error_status": 404}, 1, "<synthetic>"),
        ({"subtype": "error_max_budget_usd", "is_error": True}, 1, "model-version"),
        ({"subtype": "success", "is_error": False}, 124, "model-version"),
        ({"subtype": "success", "is_error": False}, 0, "another-model"),
    ],
)
def test_failed_sessions_are_errors_not_missing_calls(result, exit_code, model):
    assert transcript("mcp", None, result, exit_code, model)["errors"]


@pytest.mark.parametrize(
    "path",
    [
        r"C:\Users\Some.One\x",
        r"c:\\users\\some.one\\x",
        "C:/Users/Some.One/x",
        "/c/Users/Some.One/x",
        "/mnt/c/Users/Some.One/x",
    ],
)
def test_path_redaction_covers_every_spelling(path):
    pattern = evaluation.path_pattern(r"C:\Users\Some.One")
    assert "one" not in pattern.sub("[home]", f"see {path}").lower()


def test_saved_transcripts_are_redacted_but_still_scorable(tmp_path):
    home = str(Path.home())
    session = "0b8f2c1e-1111-4222-8333-944455556666"
    tool = "toolu_01ABCDEFGHIJKLMNOPQRST"
    events = [
        {"type": "system", "subtype": "init", "model": "m", "cwd": home, "new_field": home, "skills": ["check-wheels"]},
        {
            "type": "assistant",
            "session_id": session,
            "message": {
                "content": [
                    {"type": "text", "text": f"In {tmp_path / 'project'}, write to a.person@example.com"},
                    {"type": "tool_use", "id": tool, "name": "Skill", "input": {"skill": "check-wheels"}},
                    {"type": "tool_result", "tool_use_id": tool, "content": json.dumps({"path": home, "id": session})},
                ]
            },
        },
        {"type": "rate_limit_event", "rate_limit_info": {"resetsAt": 1234567890}},
        {"type": "result", "total_cost_usd": 0.5, "credential_expires_at": "2030-01-01", "result": "limit; resets 3pm"},
    ]
    redactor = evaluation.Redactor(tmp_path)
    saved = redactor.transcript("\n".join(json.dumps(event) for event in events) + f"\nnot JSON {home}")
    for private in (home, json.dumps(home)[1:-1], session, tool, "a.person", "1234567890", "2030-01-01", "3pm"):
        assert private not in saved
    init, assistant, _, result = (json.loads(line) for line in saved.splitlines()[:4])
    assert (init["model"], init["skills"], result["total_cost_usd"]) == ("m", ["check-wheels"], 0.5)
    text, call, answer = assistant["message"]["content"]
    assert "[workspace]" in text["text"]
    assert call["input"] == {"skill": "check-wheels"}
    assert call["id"] == answer["tool_use_id"]


def test_only_the_check_wheels_skill_text_is_saved(tmp_path):
    def load(name, text):
        return [
            {"type": "user", "tool_use_result": {"success": True, "commandName": name}},
            {"type": "user", "isSynthetic": True, "message": {"content": [{"type": "text", "text": text}]}},
        ]

    folder = "Base directory for this skill: C:\\some where\\"
    events = [
        *load("check-wheels", f"{folder}check-wheels\n\nOur text"),
        *load("run", f"{folder}run\n\nBundled text"),
        *load("debug", "Bundled text without a folder"),
    ]
    saved = evaluation.Redactor(tmp_path).transcript("\n".join(json.dumps(event) for event in events))
    assert "Our text" in saved
    assert "Bundled" not in saved
    assert "the run skill removed" in saved
    assert "the debug skill removed" in saved


def test_host_name_redaction_leaves_ordinary_words(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluation.platform, "node", lambda: "BUILD")
    assert evaluation.Redactor(tmp_path).text("a build on BUILD") == "a build on [host]"


@pytest.mark.parametrize("surface", ["skill", "mcp"])
def test_file_tools_are_offered_but_not_allowed_everywhere(surface, tmp_path, monkeypatch):
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(evaluation.subprocess, "run", fake_run)
    args = argparse.Namespace(
        surface=surface, claude="claude", model="m", turns=1, budget=1, auth="login", timeout=1, output=tmp_path
    )
    prompt = {"id": "x", "prompt": "Hello", "positive": False, "expected_tools": []}
    evaluation.run_session(args, prompt, "skill", TOOLS, "")
    options = dict(zip(commands[0], commands[0][1:], strict=False))
    assert {"Read", "Glob", "Grep"} <= set(options["--tools"].split(","))
    # A bare Read rule would let a session read any file on the machine.
    assert not any(tool in options["--allowedTools"] for tool in ("Read", "Glob", "Grep"))
    assert options["--permission-mode"] == "dontAsk"


def test_a_failure_stops_new_sessions_and_keeps_prompt_order():
    prompts = [{"id": name} for name in "abcdef"]
    started, saves = [], []
    both_running = threading.Barrier(2, timeout=30)
    failure_saved = threading.Event()

    def session(prompt):
        started.append(prompt["id"])
        both_running.wait()
        if prompt["id"] == "a":
            assert failure_saved.wait(30)
        return {**prompt, "errors": ["failed"] if prompt["id"] == "b" else []}

    def save(rows):
        saves.append([row["id"] for row in rows])
        failure_saved.set()

    rows = evaluation.run_all(prompts, session, 2, save)
    assert sorted(started) == ["a", "b"]
    assert [row["id"] for row in rows] == ["a", "b"]
    assert saves == [["b"], ["a", "b"]]


def test_metrics_exclude_errors_and_show_denominators():
    rows = [
        {"group": "a", "positive": True, "expected": ["check_package"], "calls": ["check_package"], "errors": []},
        {"group": "a", "positive": True, "expected": ["check_package"], "calls": ["check_dist"], "errors": []},
        {"group": "a", "positive": False, "expected": [], "calls": ["check_package"], "errors": []},
        {"group": "a", "positive": False, "expected": [], "calls": [], "errors": ["timeout"]},
    ]
    score = evaluation.summarize(rows)["all"]
    assert score["planned"] == 4
    assert score["completed"] == 3
    assert score["errors"] == 1
    assert score["hit_rate"] == 1
    assert score["appropriate_rate"] == 0.5
    assert score["false_trigger_rate"] == 1
    assert evaluation.summarize(rows[:2])["all"]["false_trigger_rate"] is None


def test_stub_advertises_schema_without_execution():
    schema = {"tools": TOOLS, "instructions": "Test"}
    listed = stub.respond({"id": 1, "method": "tools/list"}, schema)
    assert listed["result"]["tools"] == TOOLS
    called = stub.respond(
        {"id": 2, "method": "tools/call", "params": {"name": "check_package", "arguments": {}}},
        schema,
    )
    assert "no compatibility checks" in called["result"]["content"][0]["text"]
    assert stub.respond({"method": "notifications/initialized"}, schema) is None
