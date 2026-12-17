"""Each step invokes a fresh interpreter, including recovery steps."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


class Recovery(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

    def cli(self, *args, code=0):
        proc = subprocess.run([sys.executable, "-m", "replay_lab", "--state", self.root, *args],
                              text=True, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, code, (args, proc.stderr, proc.stdout))
        if proc.stdout:
            return json.loads(proc.stdout)

    def check(self, state, calls, tickets):
        status = self.cli("status")
        self.assertEqual(status["state"], state)
        with sqlite3.connect(self.root / "tickets.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM calls").fetchone()[0], calls)
            self.assertEqual(db.execute("SELECT count(*) FROM tickets").fetchone()[0], tickets)
        return status["events"]

    def test_no_implicit_approval(self):
        self.cli("init")
        self.cli("run", code=3)
        self.cli("run", code=3)
        self.check("pending", 0, 0)

    def test_approved_once(self):
        self.cli("init")
        self.cli("approve", "--crash", "after-approval", code=86)
        self.cli("approve")
        events = self.check("ready", 0, 0)
        self.assertEqual([name for name, _ in events], ["plan", "approve"])
        self.cli("run")
        self.check("done", 1, 1)

    def test_before_dispatch_is_safe_even_without_dedup(self):
        self.cli("init", "--unsafe")
        self.cli("approve")
        self.cli("run", "--crash", "before-call", code=86)
        self.check("ready", 0, 0)
        self.cli("run")
        self.check("done", 1, 1)

    def test_commit_gap_repeated(self):
        self.cli("init")
        self.cli("approve")
        for attempt in (1, 2):
            self.cli("run", "--crash", "after-commit", code=86)
            self.check("in_flight", attempt, 1)
        self.cli("run")
        self.cli("run")
        events = self.check("done", 3, 1)
        self.assertEqual([v for k, v in events if k == "dispatch"], [events[0][1]["key"]] * 3)

    def test_unknown_outcome_never_retries(self):
        self.cli("init", "--unsafe")
        self.cli("approve")
        self.cli("run", "--crash", "after-commit", code=86)
        self.cli("run", code=4)
        self.cli("approve")
        self.cli("run", code=4)
        self.check("uncertain", 1, 1)

    def test_offline_replay_and_drift(self):
        self.cli("init")
        self.cli("replay", code=2)
        self.cli("approve")
        self.cli("run")
        remote = self.root / "tickets.db"
        remote.rename(self.root / "offline.db")
        sample = self.cli("record")
        path = self.root / "recorded.json"
        path.write_text(json.dumps(sample))
        self.assertEqual(self.cli("replay", "--fixture", path)["replay"], "match")
        sample["response"]["ticket_id"] += 1
        path.write_text(json.dumps(sample))
        self.cli("replay", "--fixture", path, code=2)
        self.assertFalse(remote.exists())

    def test_reject_missing_approval_in_history(self):
        self.cli("init")
        self.cli("approve")
        self.cli("run")
        with sqlite3.connect(self.root / "events.db") as db:
            db.execute("DELETE FROM events WHERE kind='approve'")
        self.cli("replay", code=2)

    def test_init_cannot_replace_an_existing_plan(self):
        original = self.cli("init")
        self.cli("init", "--unsafe", code=2)
        self.assertEqual(self.cli("status"), original)

    def test_concurrent_workers_dispatch_once_without_key(self):
        from concurrent.futures import ThreadPoolExecutor
        self.cli("init", "--unsafe")
        self.cli("approve")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.cli("run")["state"], range(16)))
        self.assertEqual(results, ["done"] * 16)
        self.check("done", 1, 1)

    def test_concurrent_recovery_after_lost_ack(self):
        from concurrent.futures import ThreadPoolExecutor
        self.cli("init")
        self.cli("approve")
        self.cli("run", "--crash", "after-commit", code=86)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.cli("run")["state"], range(16)))
        self.assertEqual(results, ["done"] * 16)
        self.check("done", 2, 1)

    def test_ambiguous_gap_without_a_downstream_write(self):
        self.cli("init", "--unsafe")
        self.cli("approve")
        self.cli("run", "--crash", "after-dispatch", code=86)
        self.check("in_flight", 0, 0)
        self.cli("run", code=4)
        self.check("uncertain", 0, 0)

    def test_detects_changed_payload_that_has_legal_transition(self):
        self.cli("init")
        self.cli("approve")
        self.cli("run")
        snapshot = self.cli("record")
        snapshot["response"]["ticket_id"] = 999
        path = self.root / "matching_forged_fixture.json"
        path.write_text(json.dumps(snapshot))
        with sqlite3.connect(self.root / "events.db") as db:
            db.execute("UPDATE events SET data=? WHERE kind='result'", (json.dumps(snapshot["response"]),))
        self.cli("replay", "--fixture", path, code=2)
