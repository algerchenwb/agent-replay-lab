import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from replay_lab import investigate as lab


class Investigation(unittest.TestCase):
    def test_cli_record_and_offline_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            trace = Path(tmp) / "recording.json"
            cmd = [sys.executable, "-m", "replay_lab.investigate"]
            env = {k: v for k, v in os.environ.items() if not k.startswith("OPENAI_")}
            results = [json.loads(subprocess.check_output(cmd + argv, env=env, text=True, timeout=10))
                       for argv in [("record queue --out".split() + [trace]), ["replay", trace]]]
            self.assertEqual(results[0]["final"], results[1]["final"])
            self.assertIn("73", results[1]["final"])

    def test_playback_no_live_calls_and_rejects_drift_even_if_rehashed(self):
        bundle = lab.record("worker", lab.fake)
        with patch.object(lab.subprocess, "run", side_effect=AssertionError), patch.object(lab, "build_opener", side_effect=AssertionError):
            self.assertIn("online", lab.playback(bundle))
            trace = bundle["trace"]
            trace["turns"][1]["request"][1]["name"] = "queue"
            with self.assertRaisesRegex(ValueError, "integrity"):
                lab.playback(bundle)
            bundle["digest"] = lab.digest("", "investigation", trace)
            with self.assertRaisesRegex(ValueError, "diverged"):
                lab.playback(bundle)

    def test_tool_policy_and_limit(self):
        for action in [dict(kind="call", name="shell", args={}, id="x"),
                       dict(kind="call", name=lab.NAME, args={"name": "worker"}, id="x"),
                       dict(kind="call", name=lab.NAME, args={"name": "queue", "path": "/"}, id="x")]:
            tool = Mock(side_effect=AssertionError)
            with self.assertRaises(ValueError):
                lab.record("queue", lambda _: action, tool)
            tool.assert_not_called()
        tool = Mock(return_value={"pending": 73, "limit": 50})
        def persistent(messages):
            return dict(kind="call", name=lab.NAME, args={"name": "queue"}, id=str(len(messages)))
        with self.assertRaisesRegex(ValueError, "budget"):
            lab.record("queue", persistent, tool)
        self.assertEqual(tool.call_count, lab.MAX_STEPS)

    def test_real_adapter_wire_contract_using_fake_http(self):
        http = Mock()
        responses = [
            {"finish_reason": "tool_calls", "message": {"tool_calls": [
                {"id": "call1", "type": "function", "function": {"name": lab.NAME, "arguments": '{"name":"queue"}'}}]}},
            {"finish_reason": "stop", "message": {"content": "Queue backlog exceeds limit."}},
        ]
        http.open.side_effect = [io.BytesIO(json.dumps({"choices": [x]}).encode()) for x in responses]
        with patch.dict(os.environ, {"OPENAI_API_KEY": "not-a-key", "OPENAI_MODEL": "synthetic-model"}), patch.object(lab, "build_opener", return_value=http):
            bundle = lab.record("queue", lab.openai_provider())
        first, second = (c.args[0] for c in http.open.call_args_list)
        self.assertEqual(first.full_url, lab.OPENAI_URL)
        self.assertEqual(json.loads(first.data)["model"], "synthetic-model")
        wire = json.loads(second.data)
        self.assertEqual(wire["messages"][-1]["tool_call_id"], "call1")
        self.assertEqual(json.loads(wire["messages"][-1]["content"]), {"pending": 73, "limit": 50})
        self.assertNotIn("not-a-key", json.dumps(bundle))
        self.assertEqual(lab.playback(bundle), "Queue backlog exceeds limit.")

    def test_mcp_child_timeout_propagates(self):
        with patch.object(lab.subprocess, "run", side_effect=subprocess.TimeoutExpired("stdio", 3)) as child:
            with self.assertRaises(subprocess.TimeoutExpired):
                lab.local_tool(lab.NAME, {"name": "queue"})
            self.assertEqual(child.call_args.kwargs["timeout"], 3)
