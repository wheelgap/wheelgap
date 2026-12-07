"""Run one arm inside an already isolated Linux sandbox with a dedicated local model."""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

MODEL = "local/wheel-bench"
LIMIT_SECONDS = 900
KEEP_ENV = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "TERM")


def configuration(arm):
    permissions = {
        "*": "deny",
        "list": "allow",
        "glob": "allow",
        "grep": "allow",
        "read": "allow",
        "edit": "allow",
        "write": "allow",
        "bash": {
            "*": "deny",
            "uv lock*": "allow",
            "uv tree*": "allow",
            "uv --version": "allow",
            "python3 --version": "allow",
            "cat pyproject.toml": "allow",
            "ls*": "allow",
        },
    }
    config = {
        "enabled_providers": ["local"],
        "autoupdate": False,
        "share": "disabled",
        "provider": {
            "local": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Local inference",
                "options": {"baseURL": "http://127.0.0.1:19357/v1", "apiKey": "local-placeholder"},
                "models": {
                    "wheel-bench": {
                        "name": "Qwen2.5-Coder-3B-Instruct Q4_K_M",
                        "limit": {"context": 16384, "output": 768},
                        "tool_call": True,
                    }
                },
            }
        },
        "model": MODEL,
        "small_model": MODEL,
        "permission": permissions,
        "agent": {
            "repair": {
                "mode": "primary",
                "description": "Repairs Python packaging compatibility.",
                "prompt": (
                    "Inspect the supplied project and make the smallest working changes. Public PyPI releases are "
                    "available. Update the universal lock with uv lock. Summarize edits and verification."
                ),
                "temperature": 0.25,
                "steps": 12,
            }
        },
    }
    if arm == "wheelgap":
        for tool in ("wheelgap_check_lockfile", "wheelgap_check_package"):
            permissions[tool] = "allow"
        config["mcp"] = {"wheelgap": {"type": "local", "command": ["wheelgap-mcp"], "enabled": True}}
    return config


def run(arm, prompt, workspace):
    with tempfile.TemporaryDirectory() as tmp:
        settings = Path(tmp) / "opencode.json"
        settings.write_text(json.dumps(configuration(arm)), encoding="utf-8")
        # Only what OpenCode needs: nothing else from the controller's environment (a token, say) reaches the agent.
        env = {key: os.environ[key] for key in KEEP_ENV if key in os.environ}
        env |= {
            "OPENCODE_CONFIG": str(settings),
            "OPENCODE_DISABLE_MODELS_FETCH": "true",
            "OPENCODE_DISABLE_AUTOUPDATE": "true",
            "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
        }
        command = [
            "opencode",
            "run",
            "--pure",
            "--format",
            "json",
            "--agent",
            "repair",
            "--model",
            MODEL,
            "--title",
            "Dependency repair",
            prompt,
        ]
        with subprocess.Popen(
            command, cwd=workspace, env=env, stdin=subprocess.DEVNULL, start_new_session=True
        ) as agent:
            try:
                return agent.wait(LIMIT_SECONDS)
            except subprocess.TimeoutExpired:
                os.killpg(agent.pid, signal.SIGKILL)
                agent.wait()
                return 124


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices=("control", "wheelgap"))
    parser.add_argument("prompt", type=Path)
    parser.add_argument("workspace", type=Path)
    args = parser.parse_args()
    sys.exit(run(args.arm, args.prompt.read_text(encoding="utf-8"), args.workspace))
