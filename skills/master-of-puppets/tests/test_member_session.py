"""Tests that coordinator member add/update persist --session bare IDs."""
import importlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

SCRIPTS = str(pathlib.Path(__file__).resolve().parents[1] / "scripts")


def load_scripts(state_dir):
    os.environ["MACHINE_LEASE_DIR"] = state_dir
    os.environ["MOP_DIRECT"] = "1"
    os.environ["CLAUDE_CODE_SESSION_ID"] = "coord-session-1"
    if SCRIPTS not in sys.path:
        sys.path.insert(0, SCRIPTS)
    for mod in ("moplib", "coordinator", "puppet"):
        sys.modules.pop(mod, None)
    m = importlib.import_module("moplib")
    c = importlib.import_module("coordinator")
    return m, c


class MemberSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state, exist_ok=True)
        self.m, self.c = load_scripts(self.state)
        rc, out = self.run_coord("register", "alpha", "--focus", "test repo")
        self.assertEqual(rc, 0, out)

    def tearDown(self):
        self.tmp.cleanup()

    def run_coord(self, *argv):
        buf, err = io.StringIO(), io.StringIO()
        with redirect_stdout(buf), redirect_stderr(err):
            try:
                rc = self.c.main(list(argv))
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else 1
        return rc, buf.getvalue() + err.getvalue()

    def roster(self):
        return json.loads((pathlib.Path(self.state) / "roster.json").read_text())

    def test_member_add_and_update_persist_bare_session_flag(self):
        rc, out = self.run_coord(
            "member", "add",
            "--name", "worker-a",
            "--tool", "antigravity",
            "--task", "demo task",
            "--session", "mcp:launch:abc123",
        )
        self.assertEqual(rc, 0, out)
        m = self.roster()["members"]["alpha"][0]
        self.assertEqual(m.get("sessionId"), "mcp:launch:abc123")
        self.assertEqual(m.get("t3Thread"), "mcp:launch:abc123")

        rc2, out2 = self.run_coord(
            "member", "update",
            "--name", "worker-a",
            "--session", "thread:mcp:111:222:0",
            "--status", "active",
        )
        self.assertEqual(rc2, 0, out2)
        m2 = self.roster()["members"]["alpha"][0]
        self.assertEqual(m2.get("sessionId"), "thread:mcp:111:222:0")
        self.assertEqual(m2.get("t3Thread"), "thread:mcp:111:222:0")

    def test_member_add_keeps_explicit_session_id_when_session_is_url(self):
        rc, out = self.run_coord(
            "member", "add",
            "--name", "worker-b",
            "--tool", "claude",
            "--task", "url link test",
            "--session-id", "sid-explicit-1",
            "--session", "https://example.com/thread/1",
        )
        self.assertEqual(rc, 0, out)
        m = self.roster()["members"]["alpha"][0]
        self.assertEqual(m.get("sessionId"), "sid-explicit-1")
        self.assertNotIn("t3Thread", m)


if __name__ == "__main__":
    unittest.main()
