"""End-to-end tests for scripts/backfill.py.

Each test runs the real script in a throwaway HOME against a dummy Langfuse on
localhost, then looks at the spans that arrived. Nothing leaves the machine.

    python3 -m venv .venv && .venv/bin/pip install "langfuse>=4.7,<5"
    .venv/bin/python -m unittest discover tests
"""

import gzip
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)

BACKFILL = Path(__file__).resolve().parent.parent / "scripts" / "backfill.py"
SESSION = "11111111-2222-3333-4444-555555555555"


class DummyLangfuse(http.server.ThreadingHTTPServer):
    """Collects spans. `names` are the root observations it claims to hold for
    the session; `v2` / `v1` switch the two read APIs on and off."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), DummyHandler)
        self.spans, self.reads = [], []
        self.names, self.v1, self.v2 = [], False, True


class DummyHandler(http.server.BaseHTTPRequestHandler):
    def _send(self, code, body=b"", ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        req = ExportTraceServiceRequest()
        req.ParseFromString(body)
        for rs in req.resource_spans:
            for ss in rs.scope_spans:
                self.server.spans.extend(ss.spans)
        self._send(200, ctype="application/x-protobuf")

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        self.server.reads.append(self.path)
        rows = [{"name": n} for n in self.server.names]
        if url.path == "/api/public/v2/observations" and self.server.v2:
            self._send(200, json.dumps({"data": rows, "meta": {"cursor": None}}).encode())
        elif url.path == "/api/public/traces" and self.server.v1:
            self._send(200, json.dumps({"data": rows, "meta": {"totalPages": 1}}).encode())
        else:
            self._send(404, b"{}")

    def log_message(self, *args):
        pass


def ts(second):
    return f"2026-12-01T10:{second // 60:02d}:{second % 60:02d}.000Z"


def user(second, text):
    return {"type": "user", "timestamp": ts(second),
            "message": {"role": "user", "content": text}}


def reply(second, message_id, *blocks):
    """One assistant row. Claude Code writes one row per content block, and all
    rows of a reply share the message id and carry the same usage."""
    return {"type": "assistant", "timestamp": ts(second),
            "message": {"role": "assistant", "id": message_id, "model": "claude-test",
                        "usage": {"input_tokens": 100, "output_tokens": 50},
                        "content": list(blocks)}}


def text(value):
    return {"type": "text", "text": value}


def tool(tool_id, name):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": {"arg": tool_id}}


def result(second, tool_id):
    return {"type": "user", "timestamp": ts(second),
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tool_id, "content": f"out-{tool_id}"}]}}


SPLIT_REPLY = [
    user(0, "do three things"),
    reply(1, "m1", text("I will do three things.")),
    reply(2, "m1", tool("a", "Read")),
    reply(3, "m1", tool("b", "Grep")),
    result(4, "a"),
    reply(5, "m1", tool("c", "Bash")),
    result(6, "b"),
    result(7, "c"),
    reply(8, "m2", text("done")),
]


class BackfillCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.project = self.home / ".claude" / "projects" / "-demo"
        self.server = DummyLangfuse()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def write(self, rows, relative=f"{SESSION}.jsonl"):
        path = self.project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        old = time.time() - 3 * 3600  # backfill leaves recent files alone
        os.utime(path, (old, old))
        return path

    def backfill(self, *args, port=None, **extra_env):
        env = {
            "HOME": str(self.home), "PATH": os.environ["PATH"],
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANGFUSE_PUBLIC_KEY": "pk-lf-test", "LANGFUSE_SECRET_KEY": "sk-lf-test",
            "LANGFUSE_BASE_URL": f"http://127.0.0.1:{port or self.server.server_port}",
            **extra_env,
        }
        return subprocess.run([sys.executable, str(BACKFILL), *args], env=env,
                              capture_output=True, text=True, timeout=120)

    def names(self):
        return sorted(s.name for s in self.server.spans)

    def attr(self, span, key):
        return next((a.value.string_value for a in span.attributes if a.key == key), None)

    def state_path(self):
        return self.home / ".claude" / "state" / "langfuse_backfill_state.json"

    def file_state(self):
        return next(iter(json.loads(self.state_path().read_text())["files"].values()))


class SplitReplies(BackfillCase):
    def test_every_parallel_tool_call_is_sent(self):
        self.write(SPLIT_REPLY)
        self.backfill()
        self.assertEqual([n for n in self.names() if n.startswith("Tool:")],
                         ["Tool: Bash", "Tool: Grep", "Tool: Read"])

    def test_text_before_the_tool_calls_is_kept(self):
        self.write(SPLIT_REPLY)
        self.backfill()
        outputs = [self.attr(s, "langfuse.observation.output") or ""
                   for s in self.server.spans if s.name == "Claude Generation 1"]
        self.assertEqual(len(outputs), 1)
        self.assertIn("I will do three things.", outputs[0])

    def test_no_tool_ends_before_it_starts(self):
        self.write(SPLIT_REPLY)
        self.backfill()
        tools = [s for s in self.server.spans if s.name.startswith("Tool:")]
        self.assertEqual(len(tools), 3)
        for s in tools:
            self.assertLessEqual(s.start_time_unix_nano, s.end_time_unix_nano, s.name)

    def test_a_row_written_twice_counts_once(self):
        rows = list(SPLIT_REPLY)
        rows.insert(3, reply(2, "m1", tool("a", "Read")))
        self.write(rows)
        self.backfill()
        self.assertEqual(self.names().count("Tool: Read"), 1)


class Subagents(BackfillCase):
    def setUp(self):
        super().setUp()
        self.write([
            user(0, "first prompt"), reply(1, "m1", text("ok")),
            user(10, "second prompt"), reply(11, "m2", tool("t", "Agent")),
            result(30, "t"), reply(31, "m3", text("agent is done")),
        ])
        self.write([
            user(12, "look around"), reply(13, "s1", tool("g", "Glob")),
            result(14, "g"), reply(15, "s2", text("found it")),
        ], f"{SESSION}/subagents/agent-abc.jsonl")
        meta = self.project / SESSION / "subagents" / "agent-abc.meta.json"
        meta.write_text(json.dumps({"agentType": "Explore"}), encoding="utf-8")

    def roots(self):
        return [n for n in self.names() if n.startswith("Claude Code - Turn")]

    def test_a_subagent_is_sent_under_the_turn_that_started_it(self):
        self.backfill()
        self.assertEqual(self.roots(), [
            "Claude Code - Turn 1", "Claude Code - Turn 2", "Claude Code - Turn 2 / Explore abc"])
        self.assertIn("Tool: Glob", self.names())

    def test_a_subagent_belongs_to_the_same_session(self):
        self.backfill()
        glob = next(s for s in self.server.spans if s.name == "Tool: Glob")
        self.assertEqual(self.attr(glob, "session.id"), SESSION)

    def test_workflow_subagents_without_a_type_are_found_too(self):
        self.write([user(20, "step"), reply(21, "w1", text("step done"))],
                   f"{SESSION}/subagents/workflows/wf_1/agent-r1.jsonl")
        self.backfill()
        self.assertIn("Claude Code - Turn 2 / subagent r1", self.roots())

    def test_a_second_run_sends_nothing_twice(self):
        self.backfill()
        self.server.names = self.roots()
        self.assertEqual(len(self.server.names), 3)
        self.server.spans.clear()
        out = self.backfill().stdout
        self.assertEqual(self.names(), [])
        self.assertIn("1 already backfilled", out)


TWO_TURNS = [
    user(0, "first prompt"), reply(1, "m1", text("ok")),
    user(10, "second prompt"), reply(11, "m2", text("ok again")),
]


class Verification(BackfillCase):
    def setUp(self):
        super().setUp()
        self.write(TWO_TURNS)
        self.backfill()
        self.assertEqual(self.file_state()["pending"], [1, 2])
        self.server.spans.clear()

    def make_state_older(self):
        state = json.loads(self.state_path().read_text())
        for entry in state["files"].values():
            entry["updated"] = "2026-12-01T00:00:00+00:00"
        self.state_path().write_text(json.dumps(state))

    def test_turns_found_in_langfuse_are_confirmed(self):
        self.server.names = ["Claude Code - Turn 1", "Claude Code - Turn 2"]
        self.backfill()
        self.assertEqual(self.file_state()["confirmed"], [1, 2])
        self.assertEqual(self.file_state()["pending"], [])

    def test_a_lost_turn_is_sent_again(self):
        self.server.names = ["Claude Code - Turn 1"]
        self.make_state_older()
        self.backfill()
        self.assertEqual([n for n in self.names() if " - Turn" in n], ["Claude Code - Turn 2"])

    def test_a_turn_sent_a_moment_ago_is_not_called_lost(self):
        self.backfill()  # Langfuse has not shown anything yet
        self.assertEqual(self.names(), [])
        self.assertEqual(self.file_state()["pending"], [1, 2])

    def test_turns_of_a_deleted_log_are_not_called_re_queued(self):
        self.make_state_older()
        (self.project / f"{SESSION}.jsonl").unlink()
        self.server.reads.clear()
        run = self.backfill()
        self.assertNotIn("re-queued", run.stdout)
        self.assertEqual(self.server.reads, [])

    def test_older_self_hosted_langfuse_is_asked_through_the_old_api(self):
        self.server.v1, self.server.v2 = True, False
        self.server.names = ["Claude Code - Turn 1", "Claude Code - Turn 2"]
        self.backfill()
        self.assertEqual(self.file_state()["confirmed"], [1, 2])


class NoDuplicates(BackfillCase):
    def test_a_session_that_langfuse_already_has_is_skipped(self):
        self.write(TWO_TURNS)
        self.server.names = ["Claude Code Turn"]  # sent live by Langfuse's plugin
        out = self.backfill().stdout
        self.assertEqual(self.names(), [])
        self.assertIn("1 already in Langfuse", out)

    def test_nothing_is_marked_as_sent_when_langfuse_is_unreachable(self):
        self.write(TWO_TURNS)
        run = self.backfill(port=1)
        self.assertEqual(run.returncode, 1)
        self.assertIn("cannot reach Langfuse", run.stderr)
        self.assertEqual(json.loads(self.state_path().read_text())["files"], {})

    def test_a_dry_run_sends_nothing(self):
        self.write(TWO_TURNS)
        run = self.backfill("--dry-run")
        self.assertEqual((run.returncode, self.names()), (0, []))
        self.assertIn("4 events across 2 turns", run.stdout)


class Setup(BackfillCase):
    def test_another_hook_version_in_the_home_folder_is_ignored(self):
        self.write(TWO_TURNS)
        other = self.home / ".claude" / "hooks" / "langfuse_hook.py"
        other.parent.mkdir(parents=True)
        other.write_text("# a version without the functions we need\n")
        run = self.backfill()
        self.assertEqual(run.returncode, 0, run.stderr[-300:])
        self.assertIn("Claude Code - Turn 2", self.names())

    def test_a_missing_langfuse_sdk_is_reported(self):
        self.write(TWO_TURNS)
        broken = self.home / "broken"
        broken.mkdir()
        (broken / "langfuse.py").write_text("raise ImportError('not installed')\n")
        run = self.backfill(PYTHONPATH=str(broken))
        self.assertEqual(run.returncode, 1)
        self.assertIn("pip install", run.stderr)


if __name__ == "__main__":
    unittest.main()
