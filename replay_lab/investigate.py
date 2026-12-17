"""Bounded investigation and deterministic playback; no ticket writes."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import Request, HTTPRedirectHandler, ProxyHandler, build_opener

from .engine import digest
from .mcp_local import NAME, SCHEMA, TOOL, VERSION, validate

MAX_STEPS = 4
MAX_BYTES = 256_000
TOPICS = ("queue", "worker")
SYSTEM = "Inspect the requested synthetic metric using the tool. Summarize the observation briefly."
OPENAI_URL = "https://api.openai.com/v1/chat/completions"


def local_tool(name, args):
    validate(name, args)

    def req(method, ident, params):
        return dict(jsonrpc="2.0", id=ident, method=method, params=params)

    frames = [
        req("initialize", 1, {"protocolVersion": VERSION, "capabilities": {},
                              "clientInfo": {"name": "replay-lab", "version": "1"}}),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        req("tools/list", 2, {}),
        req("tools/call", 3, {"name": name, "arguments": args}),
    ]
    child = subprocess.run([sys.executable, "-m", "replay_lab.mcp_local"],
                           input="".join(json.dumps(x) + "\n" for x in frames),
                           capture_output=True, text=True, timeout=3, check=True,
                           env={k: v for k, v in os.environ.items() if k != "OPENAI_API_KEY"})
    replies = [json.loads(line) for line in child.stdout.splitlines()]
    if [r["id"] for r in replies] != [1, 2, 3] or any(r["jsonrpc"] != "2.0" for r in replies):
        raise ValueError("invalid MCP reply sequence")
    init, tools, result = [r["result"] for r in replies]
    if init["protocolVersion"] != VERSION or tools["tools"] != [TOOL]:
        raise ValueError("incompatible MCP server")
    return json.loads(result["content"][0]["text"])


def fake(messages):
    if messages[-1]["role"] == "user":
        return {"kind": "call", "name": NAME, "args": {"name": messages[-1]["content"]}, "id": "mock_1"}
    return {"kind": "final", "text": "Synthetic observation: " + messages[-1]["content"]}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def openai_provider():
    key, model = os.getenv("OPENAI_API_KEY"), os.getenv("OPENAI_MODEL")
    if not key or not model:
        raise ValueError("set OPENAI_API_KEY and OPENAI_MODEL")
    opener = build_opener(NoRedirect(), ProxyHandler({}))

    def ask(messages):
        body = dict(model=model, messages=messages, parallel_tool_calls=False, max_completion_tokens=512,
                    tools=[{"type": "function", "function": {"name": NAME, "parameters": SCHEMA,
                                                             "description": TOOL["description"], "strict": True}}])
        request = Request(OPENAI_URL, json.dumps(body).encode(),
                          {"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            with opener.open(request, timeout=10) as response:
                raw = response.read(MAX_BYTES + 1)
        except HTTPError as exc:
            raise ValueError(f"OpenAI returned HTTP {exc.code}") from None
        if len(raw) > MAX_BYTES:
            raise ValueError("provider response too large")
        choice = json.loads(raw)["choices"][0]
        message = choice["message"]
        calls = message.get("tool_calls") or []
        if len(calls) == 1 and choice["finish_reason"] == "tool_calls" and calls[0].get("type") == "function":
            call = calls[0]
            return dict(kind="call", id=call["id"], name=call["function"]["name"],
                        args=json.loads(call["function"]["arguments"]))
        if not calls and choice["finish_reason"] == "stop" and isinstance(message.get("content"), str):
            return dict(kind="final", text=message["content"])
        raise ValueError("unsupported or incomplete model response")
    return ask


def investigate(topic, provider, tool):
    if topic not in TOPICS:
        raise ValueError("unknown synthetic topic")
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": topic}]
    ids = set()
    for step in range(MAX_STEPS + 1):
        action = provider(messages)
        if action["kind"] == "final" and isinstance(action["text"], str) and 0 < len(action["text"].strip()) <= 4096:
            if not ids:
                raise ValueError("final response arrived before metric evidence")
            return action["text"]
        if action["kind"] != "call" or step == MAX_STEPS:
            raise ValueError("invalid model action or tool budget exhausted")
        name, args, ident = action["name"], action["args"], action["id"]
        validate(name, args)
        if args["name"] != topic or not isinstance(ident, str) or not 0 < len(ident) <= 128 or ident in ids:
            raise ValueError("topic mismatch or invalid tool call identifier")
        ids.add(ident)
        messages.append({"role": "assistant", "tool_calls": [
            {"id": ident, "type": "function", "function": {"name": name, "arguments": json.dumps(args, sort_keys=True)}}]})
        result = tool(name, args)
        fields = {"pending", "limit"} if topic == "queue" else {"online", "expected"}
        if not isinstance(result, dict) or set(result) != fields or any(type(v) is not int or v < 0 for v in result.values()):
            raise ValueError("invalid synthetic metric result")
        messages.append({"role": "tool", "tool_call_id": ident, "content": json.dumps(result, sort_keys=True)})


def record(topic, provider, tool=local_tool):
    turns = []

    def capture(kind, fn):
        def call(*args):
            # Freeze requests before the model context list grows.
            request = json.loads(json.dumps(args))
            response = fn(*args)
            turns.append({"kind": kind, "request": request, "response": response})
            return response
        return call

    final = investigate(topic, capture("model", provider), capture("mcp", tool))
    trace = dict(version=1, topic=topic, turns=turns, final=final)
    return dict(trace=trace, digest=digest("", "investigation", trace))


def playback(bundle):
    trace = bundle["trace"]
    if trace["version"] != 1 or digest("", "investigation", trace) != bundle["digest"]:
        raise ValueError("trace version or integrity mismatch")
    turns = iter(trace["turns"])

    def stub(kind):
        def call(*args):
            turn = next(turns, None)
            if turn is None or turn["kind"] != kind or turn["request"] != list(args):
                raise ValueError("replay diverged from recorded requests")
            return turn["response"]
        return call

    final = investigate(trace["topic"], stub("model"), stub("mcp"))
    if final != trace["final"] or next(turns, None) is not None:
        raise ValueError("unexpected final response or trailing interactions")
    return final


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    run = modes.add_parser("record")
    run.add_argument("topic", choices=TOPICS)
    run.add_argument("--provider", choices=["fake", "openai"], default="fake")
    run.add_argument("--out", required=True, type=Path)
    modes.add_parser("replay").add_argument("trace", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "record":
            provider = fake if args.provider == "fake" else openai_provider()
            bundle = record(args.topic, provider)
            with args.out.open("x", encoding="utf-8") as handle:
                json.dump(bundle, handle, ensure_ascii=False, indent=2)
            final = bundle["trace"]["final"]
        else:
            with args.trace.open("rb") as handle:
                raw = handle.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("trace exceeds size limit")
            final = playback(json.loads(raw))
        print(json.dumps({"mode": args.action, "final": final}, ensure_ascii=False))
    except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
