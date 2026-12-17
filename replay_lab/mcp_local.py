"""Fixed read-only MCP server over newline-delimited stdio JSON-RPC."""
import json
import sys

DATA = {"queue": {"pending": 73, "limit": 50}, "worker": {"online": 4, "expected": 4}}
NAME = "read_metric"
SCHEMA = {"type": "object", "properties": {"name": {"type": "string", "enum": sorted(DATA)}},
          "required": ["name"], "additionalProperties": False}
TOOL = {"name": NAME, "description": "Read a synthetic queue or worker metric.",
        "inputSchema": SCHEMA, "annotations": {"readOnlyHint": True}}
VERSION = "2025-06-18"


def validate(name, args):
    if (name != NAME or not isinstance(args, dict) or set(args) != {"name"}
            or not isinstance(args["name"], str) or args["name"] not in DATA):
        raise ValueError("invalid or disallowed MCP tool arguments")


def serve():
    phase = 0
    for line in sys.stdin:
        msg = json.loads(line)
        method, ident = msg["method"], msg.get("id")
        reply = dict(jsonrpc="2.0", id=ident)
        params = msg.get("params", {})
        if phase == 0 and method == "initialize" and ident is not None:
            phase = 1
            reply["result"] = dict(protocolVersion=VERSION, capabilities={"tools": {}},
                                   serverInfo={"name": "synthetic-replay-lab", "version": "1"})
        elif phase == 1 and method == "notifications/initialized" and ident is None:
            phase = 2
        elif phase == 2 and method == "tools/list":
            reply["result"] = {"tools": [TOOL]}
        elif phase == 2 and method == "tools/call":
            try:
                validate(params.get("name"), params.get("arguments"))
                reply["result"] = {"content": [{"type": "text", "text": json.dumps(DATA[params["arguments"]["name"]], sort_keys=True)}]}
            except ValueError:
                reply["error"] = {"code": -32602, "message": "Invalid or disallowed arguments"}
        else:
            reply["error"] = {"code": -32601, "message": "Unknown method or invalid lifecycle"}
        if ident is not None:
            print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    serve()
