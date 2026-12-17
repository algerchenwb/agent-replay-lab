import argparse
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from .engine import SAMPLE, execute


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
    for name in ("demo", "status", "record"):
        commands.add_parser(name)
    init = commands.add_parser("init")
    init.add_argument("--unsafe", action="store_true", help="downstream lacks idempotency")
    for sub in (init, commands.add_parser("replay")):
        sub.add_argument("--fixture", type=Path, default=SAMPLE)
    commands.add_parser("approve").add_argument("--crash", choices=["after-approval"])
    commands.add_parser("run").add_argument("--crash", choices=["before-call", "after-dispatch", "after-commit"])
    args = parser.parse_args()
    if args.action == "demo":
        return demo()
    try:
        result = execute(args)
    except (ValueError, KeyError, OSError, sqlite3.Error) as err:
        parser.error(str(err))
    print(json.dumps(result))
    if args.action == "run":
        return {"pending": 3, "uncertain": 4}.get(result["state"], 0)


if __name__ == "__main__":
    sys.exit(main())
