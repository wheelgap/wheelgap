"""A read-only stdio MCP test double: advertises real schemas but performs no checks."""

import json
import sys
from pathlib import Path


def respond(request, schema):
    if "id" not in request:
        return None
    method = request.get("method")
    params = request.get("params", {})
    if method == "initialize":
        result = {
            "protocolVersion": params.get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "wheelgap", "version": "evaluation"},
            "instructions": schema["instructions"],
        }
    elif method == "tools/list":
        result = {"tools": schema["tools"]}
    elif method == "tools/call":
        if params.get("name") not in {tool["name"] for tool in schema["tools"]}:
            return {
                "jsonrpc": "2.0",
                "id": request["id"],
                "error": {"code": -32602, "message": "Unknown tool"},
            }
        result = {
            "content": [{"type": "text", "text": "Evaluation stub: no compatibility checks were performed."}],
            "isError": False,
        }
    elif method == "ping":
        result = {}
    else:
        return {
            "jsonrpc": "2.0",
            "id": request["id"],
            "error": {"code": -32601, "message": "Method not found"},
        }
    return {"jsonrpc": "2.0", "id": request["id"], "result": result}


def main():
    schema = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    for line in sys.stdin:
        response = respond(json.loads(line), schema)
        if response is not None:
            print(json.dumps(response), flush=True)


if __name__ == "__main__":
    main()
