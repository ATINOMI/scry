"""Minimal MCP stdio bridge. Restrict the ELF and transport at launch."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

cli = Path(__file__).resolve().parents[1] / "build/scry.pyz"
parser = argparse.ArgumentParser()
parser.add_argument("--elf", required=True)
parser.add_argument("--live-port", type=int)
args = parser.parse_args()
methods = {"inspect": "Inspect a global or field in the configured ELF offline"}
if args.live_port:
    methods["read"] = "Read a scalar expression from the configured local Tcl server"


def handle(method, params):
    if method == "initialize":
        version = params.get("protocolVersion")
        return dict(protocolVersion=version if version in ("2024-11-05", "2025-03-26",
                    "2025-06-18", "2025-11-25") else "2025-06-18",
                    capabilities={"tools": {}}, serverInfo=dict(name="scry", version="0.1.0"))
    if method == "tools/list":
        return dict(tools=[dict(name=k, description=v, inputSchema={
            "type": "object", "properties": {"expression": {"type": "string"}},
            "required": ["expression"], "additionalProperties": False})
            for k, v in methods.items()])
    if method != "tools/call":
        raise LookupError("unknown method")
    action = params["name"]
    expr = params["arguments"]["expression"]
    if action not in methods or not isinstance(expr, str) or expr.startswith("-"):
        raise ValueError("invalid tool or expression")
    cmd = [sys.executable, "-B", cli, "--json", action, "--elf", args.elf, expr]
    if action == "read":
        cmd.extend(["--port", str(args.live_port)])
    result = subprocess.run(cmd, capture_output=True, timeout=30)
    return dict(content=[dict(type="text", text=result.stdout.decode("ascii"))],
                isError=bool(result.returncode))


for line in sys.stdin.buffer:
    response = {"jsonrpc": "2.0", "id": None}
    try:
        request = json.loads(line)
        if "id" not in request:
            continue
        response["id"] = request["id"]
        response["result"] = handle(request["method"], request.get("params", {}))
    except Exception as exc:
        response["error"] = dict(code=-32601 if type(exc) is LookupError else -32602,
                                 message=str(exc))
    print(json.dumps(response), flush=True)

