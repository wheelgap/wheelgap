"""Manual, bounded Claude Code tool-selection evaluation (no live model calls in tests)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROMPTS = ROOT / "tests" / "agent-evals" / "prompts.jsonl"
SKILL = ROOT / "integrations" / "claude-code" / "skills" / "check-wheels" / "SKILL.md"
STUB = Path(__file__).with_name("agent_eval_stub.py")
PREFIX = "mcp__wheelgap__"
# Looking at files must be possible, or a wheelgap call could be the model's only way to do anything.
FILE_TOOLS = ["Read", "Glob", "Grep"]
BUILTIN_TOOLS = {"skill": [*FILE_TOOLS, "Skill"], "mcp": FILE_TOOLS}
# What the init event reports as apiKeySource for each --auth choice.
KEY_SOURCES = {"login": "none", "api-key": "ANTHROPIC_API_KEY"}

# The init event describes the machine and the result event the account, so only these fields of them are saved.
INIT_FIELDS = {
    "type",
    "subtype",
    "model",
    "claude_code_version",
    "apiKeySource",
    "permissionMode",
    "output_style",
    "tools",
    "skills",
    "mcp_servers",
    "agents",
    "slash_commands",
}
RESULT_FIELDS = {
    "type",
    "subtype",
    "is_error",
    "api_error_status",
    "errors",
    "result",
    "stop_reason",
    "terminal_reason",
    "num_turns",
    "duration_ms",
    "duration_api_ms",
    "usage",
    "modelUsage",
    "total_cost_usd",
    "permission_denials",
}
PRIVATE_KEY = re.compile(
    r"uuid|cwd|socket|signature|inference_geo|rate_?limit|email|credential|expires"
    r"|(session|request|account|organi[sz]ation|user)_?id",
    re.IGNORECASE,
)
UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# "You've hit your session limit - resets 3pm (Area/City)" gives away the account's state and time zone.
LIMIT_RESET = re.compile(r"(\blimit\b[^\n]*?)\bresets\b[^\n]*", re.IGNORECASE)
API_ID = re.compile(r"\b(toolu|srvtoolu|msg|req)_[A-Za-z0-9]{16,}\b")
REDACTED = "[redacted]"
SKILL_FOLDER = re.compile(r"Base directory for this skill: [^\n]*[\\/]([^\\/\s]+)")


def dump(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")


def load_prompts(path):
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if len(rows) != 40 or len({row["id"] for row in rows}) != 40:
        raise ValueError("expected 40 prompts with distinct IDs")
    if sum(row["positive"] is True for row in rows) != 20:
        raise ValueError("expected 20 positive prompts")
    for row in rows:
        if row["positive"] != bool(row["expected_tools"]):
            raise ValueError("positive prompts must specify expected tools; negatives must not")
        if not row["id"].replace("-", "").isalnum():
            raise ValueError("unsafe prompt ID")
    return rows


def prompt_hash(path):
    """The SHA-256 with LF line endings, so a Windows checkout gives the same value as a Linux one."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def select_prompts(prompts, ids):
    """The prompts with these comma-separated IDs, in file order; all of them without IDs."""
    if ids is None:
        return prompts
    wanted = {item.strip() for item in ids.split(",")}
    unknown = wanted - {row["id"] for row in prompts}
    if unknown:
        raise ValueError(f"unknown prompt IDs: {', '.join(sorted(unknown))}")
    return [row for row in prompts if row["id"] in wanted]


def apply_override(override, surface, skill, tools, instructions):
    """Swap in candidate descriptions, returning the texts to test and a list of what changed."""
    allowed = {"skill_description"} if surface == "skill" else {"tools", "instructions"}
    if not isinstance(override, dict) or not override or set(override) - allowed:
        raise ValueError(f"an override for the {surface} surface may only set: {', '.join(sorted(allowed))}")
    changes = []

    def change(target, before, after):
        if not isinstance(after, str) or not after.strip() or after == before:
            raise ValueError(f"the override for {target} must be new, non-empty text")
        changes.append({"target": target, "before": before, "after": after})
        return after

    if surface == "skill":
        found = re.search(r"^description: (.*)$", skill, re.MULTILINE)
        if not found:
            raise ValueError("SKILL.md has no one-line description")
        text = change("skill_description", found[1], override["skill_description"])
        # A JSON string is a valid YAML one, so a colon or quote in the text can't break the front matter.
        skill = skill[: found.start(1)] + json.dumps(text, ensure_ascii=False) + skill[found.end(1) :]
        return skill, tools, instructions, changes
    descriptions = override.get("tools", {})
    unknown = set(descriptions) - {tool["name"] for tool in tools}
    if unknown:
        raise ValueError(f"unknown tools in the override: {', '.join(sorted(unknown))}")
    tools = [
        {**tool, "description": change(tool["name"], tool["description"], descriptions[tool["name"]])}
        if tool["name"] in descriptions
        else tool
        for tool in tools
    ]
    if "instructions" in override:
        instructions = change("instructions", instructions, override["instructions"])
    return skill, tools, instructions, changes


def path_pattern(path):
    """Match a path in either slash style, JSON-escaped or not, and as Git Bash or WSL writes it."""
    first, *rest = [part for part in re.split(r"[\\/]+", str(path)) if part]
    if re.fullmatch(r"[A-Za-z]:", first):
        start = rf"(?:{first}|[\\/]+(?:mnt[\\/]+)?{first[0]}(?=[\\/]))"
    else:
        start = r"[\\/]+" + re.escape(first)
    return re.compile(r"[\\/]+".join([start, *map(re.escape, rest)]) + r"(?![A-Za-z0-9])", re.IGNORECASE)


class Redactor:
    """Remove personal and machine details from what is saved, keeping what the scores rest on."""

    def __init__(self, workspace):
        home = Path.home()
        places = {
            workspace: "[workspace]",
            ROOT: "[checkout]",
            Path(tempfile.gettempdir()): "[temp]",
            home: "[home]",
        }
        # The resolved form differs for a symlink or a Windows 8.3 short name.
        places |= {path.resolve(): label for path, label in places.items()}
        ordered = sorted(places.items(), key=lambda item: len(str(item[0])), reverse=True)
        self.patterns = [(path_pattern(path), label) for path, label in ordered if path.name]
        # The host name keeps its case: one such as "BUILD" would otherwise replace an ordinary word.
        for name, label, flags in ((home.name, "[user]", re.IGNORECASE), (platform.node(), "[host]", 0)):
            if name:
                word = rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])"
                self.patterns.append((re.compile(word, flags), label))
        self.patterns += [(UUID, "[id]"), (EMAIL, "[email]"), (LIMIT_RESET, r"\1[reset time]")]
        self.ids = {}
        self.loaded_skill = "unknown"

    def text(self, value):
        for pattern, label in self.patterns:
            value = pattern.sub(label, value)
        # Numbered, so a tool call can still be matched with its result.
        return API_ID.sub(lambda m: self.ids.setdefault(m[0], f"{m[1]}_{len(self.ids) + 1}"), value)

    def value(self, value, key=""):
        if value is not None and PRIVATE_KEY.search(key):
            return REDACTED
        if isinstance(value, dict):
            return {self.text(k): self.value(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [self.value(item) for item in value]
        if isinstance(value, str) and key not in {"type", "subtype", "role"}:
            return self.text(value)
        return value

    def skill_body(self, block):
        """Keep the check-wheels text; Claude Code's own skills are not ours to publish."""
        if block.get("type") != "text":
            return block
        folder = SKILL_FOLDER.match(block["text"])
        if folder and folder[1] == "check-wheels":
            return block
        return {**block, "text": f"[text of the {folder[1] if folder else self.loaded_skill} skill removed]"}

    def event(self, event):
        if not isinstance(event, dict):
            return self.value(event)
        if event.get("type") == "user":
            result = event.get("tool_use_result")
            if isinstance(result, dict) and "commandName" in result:
                self.loaded_skill = result["commandName"]
            # Claude Code passes a loaded skill to the model as a synthetic user message.
            if event.get("isSynthetic"):
                message = event["message"]
                content = message["content"]
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}]
                event = {**event, "message": {**message, "content": [self.skill_body(block) for block in content]}}
        if event.get("type") == "rate_limit_event":
            return {"type": "rate_limit_event", "details": REDACTED}
        if event.get("type") == "system" and event.get("subtype") == "init":
            kept = {k: self.value(v) if k in INIT_FIELDS else REDACTED for k, v in event.items()}
            kept["plugins"] = [
                {"name": self.value(plugin.get("name")), "source": self.value(plugin.get("source"))}
                for plugin in event.get("plugins", [])
            ]
            return kept
        if event.get("type") == "result":
            return {k: self.value(v) if k in RESULT_FIELDS else REDACTED for k, v in event.items()}
        return self.value(event)

    def transcript(self, stdout):
        lines = []
        for line in stdout.splitlines():
            try:
                lines.append(json.dumps(self.event(json.loads(line))))
            except ValueError:
                lines.append(self.text(line))
        return "".join(line + "\n" for line in lines)


def selection(stdout, surface, model, exit_code, auth):
    """Count observed invocations, not text that claims a tool was used."""
    calls = []
    models = set()
    initial = None
    result = None
    errors = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            errors.append("invalid JSON event")
            continue
        if not isinstance(event, dict):
            errors.append("invalid event")
            continue
        if event.get("type") == "system" and event.get("subtype") == "init":
            initial = event
        if event.get("type") == "assistant":
            message = event.get("message", {})
            models.add(message.get("model"))
            for block in message.get("content", []):
                if block.get("type") != "tool_use":
                    continue
                name = block.get("name", "")
                if surface == "mcp" and name.startswith(PREFIX):
                    calls.append(name.removeprefix(PREFIX))
                elif surface == "skill" and name == "Skill":
                    if block.get("input", {}).get("skill") == "check-wheels":
                        calls.append("check-wheels")
        if event.get("type") == "result":
            result = event
    if not initial or initial.get("model") != model:
        errors.append("requested model not confirmed by init")
    # init only repeats the requested name. The CLI's own error messages come from "<synthetic>".
    if models - {model, "<synthetic>"}:
        errors.append("another model answered")
    if initial and initial.get("apiKeySource") != KEY_SOURCES[auth]:
        errors.append("requested authentication not confirmed by init")
    if initial and surface == "skill" and "check-wheels" not in initial.get("skills", []):
        errors.append("skill not confirmed by init")
    if initial and surface == "mcp":
        servers = initial.get("mcp_servers", [])
        if not any(s.get("name") == "wheelgap" and s.get("status") == "connected" for s in servers):
            errors.append("wheelgap MCP connection not confirmed")
    stop = result.get("subtype") if result else None
    # At the turn limit the CLI reports an error and exits 1, but the selections were already made.
    if stop != "error_max_turns" and (exit_code != 0 or stop != "success" or result.get("is_error")):
        errors.append("run did not complete successfully")
    return {
        "calls": calls,
        "errors": errors,
        "stop": stop,
        "permission_denials": [d.get("tool_name") for d in (result or {}).get("permission_denials") or []],
        "observed_model": ", ".join(sorted(str(name) for name in models)) or None,
        "turns": result.get("num_turns") if result else None,
        "cost_usd": result.get("total_cost_usd") if result else None,
    }


def summarize(rows):
    """Keep failed runs out of the denominators and show coverage explicitly."""
    out = {}
    for group in ["all", *sorted({row["group"] for row in rows})]:
        subset = [row for row in rows if group == "all" or row["group"] == group]
        valid = [row for row in subset if not row["errors"]]
        positives = [row for row in valid if row["positive"]]
        negatives = [row for row in valid if not row["positive"]]
        hits = sum(bool(row["calls"]) for row in positives)
        false_triggers = sum(bool(row["calls"]) for row in negatives)
        appropriate = sum(bool(set(row["calls"]) & set(row["expected"])) for row in positives)
        out[group] = {
            "planned": len(subset),
            "completed": len(valid),
            "errors": len(subset) - len(valid),
            "positive_completed": len(positives),
            "negative_completed": len(negatives),
            "hits": hits,
            "false_triggers": false_triggers,
            "appropriate": appropriate,
            "hit_rate": hits / len(positives) if positives else None,
            "false_trigger_rate": false_triggers / len(negatives) if negatives else None,
            "appropriate_rate": appropriate / len(positives) if positives else None,
        }
    return out


def environment(home, auth):
    """An allowlist: no cloud provider overrides, parent-session variables or project secrets."""
    keys = ["PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "TEMP", "TMP"]
    if auth == "login":
        # Only where the CLI looks for its own login. This runner never opens it.
        keys += ["HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "USER", "XDG_CONFIG_HOME", "CLAUDE_CONFIG_DIR"]
    else:
        keys += ["ANTHROPIC_API_KEY"]
    env = {key: os.environ[key] for key in keys if key in os.environ}
    if auth == "api-key":
        env.update(HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(home / ".claude-config"))
    env.update(
        CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
        ENABLE_TOOL_SEARCH="false",
        DISABLE_AUTOUPDATER="1",
        DISABLE_TELEMETRY="1",
    )
    return env


def run_session(args, prompt, skill, tools, instructions):
    """Run one prompt in a fresh synthetic project, save its redacted events and score it."""
    # The model sees the workspace path, so the prefix must not mention wheelgap or an evaluation.
    with tempfile.TemporaryDirectory(prefix="work-", ignore_cleanup_errors=True) as directory:
        workspace = Path(directory)
        home = workspace / "home"
        home.mkdir()
        project = workspace / "project"
        project.mkdir()
        (project / "requirements.txt").write_text("cryptography==44.0.0\n", encoding="utf-8")
        (project / ".python-version").write_text("3.14\n", encoding="utf-8")
        (project / "Dockerfile").write_text("FROM python:3.14-alpine\n", encoding="utf-8")
        config = {"mcpServers": {}}
        if args.surface == "skill":
            skill_dir = project / ".claude" / "skills" / "check-wheels"
            skill_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(skill, encoding="utf-8", newline="\n")
            allowed = "Skill"
        else:
            schema = workspace / "schema.json"
            dump(schema, {"tools": tools, "instructions": instructions})
            config["mcpServers"]["wheelgap"] = {
                "command": sys.executable,
                "args": [str(STUB), str(schema)],
            }
            allowed = ",".join(PREFIX + tool["name"] for tool in tools)
        config_file = workspace / "mcp.json"
        dump(config_file, config)
        command = [
            args.claude,
            "-p",
            "--verbose",
            "--output-format",
            "stream-json",
            "--model",
            args.model,
            "--max-turns",
            str(args.turns),
            "--max-budget-usd",
            str(args.budget),
            "--no-session-persistence",
            "--strict-mcp-config",
            "--mcp-config",
            str(config_file),
            "--setting-sources",
            "project",
            "--tools",
            ",".join(BUILTIN_TOOLS[args.surface]),
            # Not the file tools: allowing them by name would open every path. Without a rule, dontAsk
            # permits reads in the working directory and denies the rest.
            "--allowedTools",
            allowed,
            "--permission-mode",
            "dontAsk",
            "--no-chrome",
            prompt["prompt"],
        ]
        started = time.monotonic()
        try:
            completed = subprocess.run(
                command,
                cwd=project,
                env=environment(home, args.auth),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=args.timeout,
            )
            stdout, stderr, code = completed.stdout, completed.stderr, completed.returncode
        except subprocess.TimeoutExpired as exc:
            stdout, stderr, code = exc.stdout or b"", exc.stderr or b"", 124
        seconds = round(time.monotonic() - started, 1)
        stdout = stdout.decode("utf-8", errors="replace")
        redactor = Redactor(workspace)
        (args.output / (prompt["id"] + ".jsonl")).write_text(redactor.transcript(stdout), encoding="utf-8")
        (args.output / (prompt["id"] + ".stderr.txt")).write_text(
            redactor.text(stderr.decode("utf-8", errors="replace")), encoding="utf-8"
        )
    observed = selection(stdout, args.surface, args.model, code, args.auth)
    if code == 124:
        observed["errors"].append("timeout")
    expected = prompt["expected_tools"] if args.surface == "mcp" else (["check-wheels"] if prompt["positive"] else [])
    return {**prompt, **observed, "expected": expected, "exit_code": code, "seconds": seconds}


def run_all(prompts, session, concurrency, save):
    """Run sessions side by side, starting no more after a failure; rows stay in prompt order."""
    rows = {}
    stop = threading.Event()
    lock = threading.Lock()

    def one(prompt):
        if stop.is_set():
            return
        try:
            row = session(prompt)
        except BaseException:
            stop.set()
            raise
        if row["errors"]:
            # Abort rather than paying for 39 identical authentication/configuration failures.
            stop.set()
        with lock:
            rows[prompt["id"]] = row
            save([rows[p["id"]] for p in prompts if p["id"] in rows])

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(one, prompt) for prompt in prompts]
        try:
            for future in futures:
                future.result()
        finally:
            stop.set()
    return [rows[p["id"]] for p in prompts if p["id"] in rows]


def run(args):
    from wheelgap.mcp import INSTRUCTIONS, TOOLS

    if not args.execute:
        raise SystemExit("Live evaluation requires --execute")
    if args.auth == "api-key" and not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("--auth api-key requires an explicitly supplied ANTHROPIC_API_KEY")
    if args.budget <= 0 or args.timeout <= 0 or args.turns < 1 or args.concurrency < 1:
        raise SystemExit("budget, timeout, turns and concurrency must be positive")
    claude = shutil.which(args.claude)
    if not claude:
        raise SystemExit("Claude Code was not found; pass --claude")
    args.claude = claude
    skill, tools, instructions, changes = SKILL.read_text(encoding="utf-8"), TOOLS, INSTRUCTIONS, []
    every_prompt = load_prompts(PROMPTS)
    try:
        prompts = select_prompts(every_prompt, args.prompts)
        if args.override:
            override = json.loads(args.override.read_text(encoding="utf-8"))
            skill, tools, instructions, changes = apply_override(override, args.surface, skill, tools, instructions)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    version = subprocess.run(
        [args.claude, "--version"], capture_output=True, text=True, check=True, timeout=20
    ).stdout.strip()
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    metadata = {
        "date": datetime.now(UTC).isoformat(),
        "model": args.model,
        "claude_version": version,
        "auth": args.auth,
        "surface": args.surface,
        "label": args.label,
        "partial": len(prompts) < len(every_prompt),
        "prompt_ids": [prompt["id"] for prompt in prompts],
        "prompt_sha256": prompt_hash(PROMPTS),
        "changes": changes,
        "skill": skill,
        "tools": tools,
        "builtin_tools": BUILTIN_TOOLS[args.surface],
        "instructions": instructions,
        "per_prompt_budget_usd": args.budget,
        "timeout_seconds": args.timeout,
        "max_turns": args.turns,
        "concurrency": args.concurrency,
    }
    dump(args.output / "metadata.json", metadata)

    def save(rows):
        # Only a full prompt set in which every session gave an observation can be compared.
        complete = len(rows) == len(every_prompt) and not any(row["errors"] for row in rows)
        report = {**metadata, "complete": complete, "rows": rows, "summary": summarize(rows)}
        dump(args.output / "results.json", report)

    rows = run_all(
        prompts, lambda prompt: run_session(args, prompt, skill, tools, instructions), args.concurrency, save
    )
    failed = [row["id"] for row in rows if row["errors"]]
    if failed:
        raise SystemExit(f"Evaluation stopped at {', '.join(failed)}: inspect the saved events")
    if metadata["partial"]:
        print(f"Partial run of {len(rows)} prompts: not a full evaluation")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--surface", required=True, choices=["skill", "mcp"])
    parser.add_argument("--label", required=True)
    parser.add_argument(
        "--auth", required=True, choices=list(KEY_SOURCES), help="Claude Code's own login, or an API key"
    )
    parser.add_argument("--model", required=True, help="Full, immutable model ID, not an alias")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--override", type=Path, help="JSON file with the candidate description to test")
    parser.add_argument("--prompts", help="Comma-separated prompt IDs for a pilot, recorded as partial")
    parser.add_argument("--claude", default="claude")
    parser.add_argument("--budget", type=float, required=True, help="Estimated USD cap per prompt")
    parser.add_argument("--timeout", type=int, default=60)
    parser.add_argument("--turns", type=int, default=6)
    parser.add_argument("--concurrency", type=int, default=4, help="Sessions to run side by side")
    parser.add_argument("--execute", action="store_true")
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
