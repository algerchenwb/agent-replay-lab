"""Each step invokes a fresh interpreter, including recovery steps."""
from contextlib import closing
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
        with closing(sqlite3.connect(self.root / "tickets.db")) as db, db:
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
        with closing(sqlite3.connect(self.root / "events.db")) as db, db:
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
        with closing(sqlite3.connect(self.root / "events.db")) as db, db:
            db.execute("UPDATE events SET data=? WHERE kind='result'", (json.dumps(snapshot["response"]),))
        self.cli("replay", "--fixture", path, code=2)

    def save(self, name, data):
        path = self.root / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_versioned_model_and_unknown_version(self):
        model = dict(tool="ticket.create", title="Fixture B")
        bad = self.save("bad.json", dict(schema_version=2, model=model))
        self.cli("init", "--fixture", bad, code=2)
        good = self.save("v1.json", dict(schema_version=1, model=model))
        self.cli("init", "--fixture", good)
        self.assertEqual(self.cli("preview")["model"], model)

    def test_reject_and_preview_never_dispatch(self):
        self.cli("init")
        before = self.cli("status")
        self.assertFalse(self.cli("preview")["would_call"])
        self.assertEqual(self.cli("status"), before)
        self.cli("reject", "--reason", "Duplicate request")
        self.cli("approve")
        self.cli("run", code=8)
        self.check("rejected", 0, 0)

    def test_timeout_and_attempt_budget(self):
        self.cli("init", "--max-attempts", "1")
        self.cli("approve")
        self.assertTrue(self.cli("preview")["would_call"])
        self.cli("run", "--timeout", "after-tool", code=5)
        self.check("in_flight", 1, 1)
        self.assertFalse(self.cli("preview")["would_call"])
        self.cli("run", code=4)
        self.check("uncertain", 1, 1)

    def test_reconciliation_confirms_or_abandons(self):
        self.cli("init", "--unsafe")
        self.cli("approve")
        self.cli("run", "--timeout", "after-tool", code=5)
        self.cli("run", code=4)
        self.cli("resolve", "--ticket-id", "999", "--reason", "checked", code=2)
        self.cli("resolve", "--ticket-id", "1", "--reason", "Checked ticket in mock service")
        self.cli("replay")
        self.check("done", 1, 1)

    def test_abandon_without_call(self):
        self.cli("init", "--unsafe")
        self.cli("approve")
        self.cli("run", "--timeout", "before-tool", code=5)
        self.cli("run", code=4)
        self.cli("resolve", "--abandon", "--reason", "Not safe to retry")
        self.cli("run", code=8)
        self.check("abandoned", 0, 0)

    def test_portable_trace_and_diff(self):
        self.cli("init")
        self.cli("approve")
        self.cli("run")
        trace = self.cli("trace")
        sample = self.cli("record")
        left = self.save("left.json", sample)
        right = self.save("right.json", dict(schema_version=1, **sample))
        self.assertEqual(self.cli("diff", left, right), {})
        sample["response"]["ticket_id"] = 42
        right = self.save("right.json", sample)
        self.assertIn("response", self.cli("diff", left, right, code=7))
        (self.root / "events.db").rename(self.root / "hidden")
        file = self.save("trace.json", trace)
        self.assertEqual(self.cli("verify-trace", file)["events_verified"], 4)
        trace["events"].pop()
        self.cli("verify-trace", self.save("trace.json", trace), code=2)

    def test_matrix_report_is_isolated(self):
        report = self.cli("matrix", "--summary")
        self.assertEqual((report["passed"], report["total"]), (6, 6))
        self.assertFalse((self.root / "events.db").exists())
