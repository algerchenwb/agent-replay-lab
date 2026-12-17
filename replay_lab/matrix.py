"""Small black-box evaluation suite. Each step is a fresh CLI process."""
import json
import subprocess
import sys
import tempfile


def matrix():
    cases = (
        ("approval_gate", False, [("run", (), 3)], ("pending", 0, 0)),
        ("approval_crash", False, [("approve", ("--crash", "after-approval"), 86)], ("ready", 0, 0)),
        ("pre_dispatch_crash", False, [("approve", (), 0), ("run", ("--crash", "before-call"), 86)], ("ready", 0, 0)),
        ("lost_ack", False, [("approve", (), 0), ("run", ("--crash", "after-commit"), 86), ("run", (), 0)], ("done", 2, 1)),
        ("no_idempotency", True, [("approve", (), 0), ("run", ("--timeout", "after-tool"), 5), ("run", (), 4)], ("uncertain", 1, 1)),
        ("no_tool_write", True, [("approve", (), 0), ("run", ("--timeout", "before-tool"), 5), ("run", (), 4)], ("uncertain", 0, 0)),
    )
    rows = []
    for name, unsafe, steps, expected in cases:
        with tempfile.TemporaryDirectory() as state:
            def call(command, args=(), expected_code=0):
                proc = subprocess.run([sys.executable, "-m", "replay_lab", "--state", state,
                                       command, *args], capture_output=True, text=True, timeout=20)
                if proc.returncode != expected_code:
                    raise ValueError(f"{name}/{command}: expected {expected_code}, got {proc.returncode}: {proc.stderr}")
                return json.loads(proc.stdout) if proc.stdout else None
            call("init", ("--unsafe",) if unsafe else ())
            for command, args, code in steps:
                call(command, args, code)
            status = call("status")
            actual = tuple(status[key] for key in ("state", "calls", "tickets"))
            rows.append(dict(case=name, expected=expected, actual=actual, passed=actual == expected))
    return rows


def summarize(rows):
    return dict(passed=sum(row["passed"] for row in rows), total=len(rows),
                downstream_calls=sum(row["actual"][1] for row in rows),
                tickets=sum(row["actual"][2] for row in rows), cases=rows)
