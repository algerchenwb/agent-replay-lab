import argparse
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from .engine import SAMPLE, execute, load_snapshot, verify_trace
from .matrix import matrix, summarize


def demo():
    with tempfile.TemporaryDirectory() as tmp:
        def step(*argv, expected=0):
            proc = subprocess.run([sys.executable, "-m", "replay_lab", "--state", tmp, *argv],
                                  text=True, stdout=subprocess.PIPE)
            if proc.returncode != expected:
                raise RuntimeError((argv, proc.returncode, proc.stdout))
            if expected:
                print(f"CRASH {argv[-1]} (exit {expected}); starting fresh process")
                return
            result = json.loads(proc.stdout)
            print(f"{argv[0]:8} {result['state']:10}",
                  f"calls={result['calls']} tickets={result['tickets']}"
                  if "calls" in result else "fixture matched; no tool calls")
            return result

        step("init")
        step("approve")
        step("run", "--crash", "after-commit", expected=86)
        step("status")
        end = step("run")
        step("replay")
        if (end["state"], end["calls"], end["tickets"]) != ("done", 2, 1):
            raise RuntimeError("deduplication invariant failed")


def main():
    parser = argparse.ArgumentParser(description="Reproduce a lost tool acknowledgement")
    parser.add_argument("--state", type=Path, default=Path(".lab"))
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("demo", "status", "record", "preview", "trace"):
        commands.add_parser(name)
    init = commands.add_parser("init")
    init.add_argument("--unsafe", action="store_true", help="downstream lacks idempotency")
    init.add_argument("--max-attempts", type=int)
    reject = commands.add_parser("reject")
    reject.add_argument("--reason", required=True)
    resolve = commands.add_parser("resolve")
    resolve.add_argument("--reason", required=True)
    decision = resolve.add_mutually_exclusive_group(required=True)
    decision.add_argument("--ticket-id", type=int)
    decision.add_argument("--abandon", action="store_true")
    commands.add_parser("verify-trace").add_argument("input", type=Path)
    diff = commands.add_parser("diff")
    diff.add_argument("left", type=Path)
    diff.add_argument("right", type=Path)
    commands.add_parser("matrix").add_argument("--summary", action="store_true")
    for sub in (init, commands.add_parser("replay")):
        sub.add_argument("--fixture", type=Path, default=SAMPLE)
    commands.add_parser("approve").add_argument("--crash", choices=["after-approval"])
    run = commands.add_parser("run")
    run.add_argument("--timeout", choices=["before-tool", "after-tool"])
    run.add_argument("--crash", choices=["before-call", "after-dispatch", "after-commit"])
    args = parser.parse_args()
    if args.action == "demo":
        return demo()
    try:
        if args.action == "matrix":
            rows = matrix()
            print(json.dumps(summarize(rows) if args.summary else rows))
            return 0 if all(row["passed"] for row in rows) else 6
        if args.action == "verify-trace":
            result = verify_trace(args.input)
        elif args.action == "diff":
            left = load_snapshot(args.left)
            right = load_snapshot(args.right)
            changes = {key: {"left": left.get(key), "right": right.get(key)}
                       for key in sorted(left.keys() | right.keys())
                       if key not in left or key not in right or left[key] != right[key]}
            print(json.dumps(changes))
            return 7 if changes else 0
        else:
            result = execute(args)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as err:
        parser.error(str(err))
    print(json.dumps(result))
    if args.action == "run":
        if result.get("timed_out"):
            return 5
        return {"pending": 3, "uncertain": 4, "rejected": 8, "abandoned": 8}.get(result["state"], 0)


if __name__ == "__main__":
    sys.exit(main())
