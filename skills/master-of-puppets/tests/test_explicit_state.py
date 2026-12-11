"""Explicit state instead of guesses: session processes in drain, the expiry notice to the holder, a pin to a
resource that left the pool, and the roster compared with the app's live sessions.
Run: python3 -I skills/master-of-puppets/tests/test_explicit_state.py
Each test runs in its own empty MACHINE_LEASE_DIR; nothing touches the live state, sends a message or reads the app."""
import datetime as dt
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
import warnings
from contextlib import redirect_stdout

SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts")


class Base(unittest.TestCase):
    def setUp(self):
        warnings.simplefilter("ignore", ResourceWarning)  # the helpers read JSON with open() and no close
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["MACHINE_LEASE_DIR"] = os.path.join(self.tmp.name, "state")
        os.makedirs(os.environ["MACHINE_LEASE_DIR"])
        sys.path.insert(0, SCRIPTS)
        for name in ("moplib", "coordinator"):
            sys.modules.pop(name, None)
        self.m = importlib.import_module("moplib")
        self.c = importlib.import_module("coordinator")
        self.m.RUN.env = {"MOP_ACTOR": "a"}
        self.told = []
        self.c.tell_member = lambda sender, coord, name, text: self.told.append((name, text)) or f"{name}: test"
        roster = self.m.load_roster()
        roster["coordinators"]["a"] = {"heartbeat": self.m.now().isoformat(), "focus": "test", "prs": []}
        self.m.save_roster(roster)
        self.tree = os.path.join(self.tmp.name, "wt")
        os.makedirs(self.tree)

    def tearDown(self):
        sys.path.remove(SCRIPTS)
        self.tmp.cleanup()

    def run_cmd(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.c.main(argv)
        return code, buf.getvalue()


class Sessions(Base):
    def member(self, name, sid, worktree=None, prs=None):
        roster = self.m.load_roster()
        roster["members"].setdefault("a", []).append({"name": name, "tool": "claude", "sessionId": sid, "status": "active",
                                                      "worktree": worktree or self.tree, "prs": prs or [], "repo": "o/r",
                                                      "task": "the task"})
        self.m.save_roster(roster)

    def test_report_compares_the_roster_with_live_sessions(self):
        subprocess.run(["git", "init", "-q", self.tree], check=True)
        with open(os.path.join(self.tree, "x"), "w") as f:
            f.write("x")
        idle, gone, new, other = ("11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222",
                                  "33333333-3333-3333-3333-333333333333", "44444444-4444-4444-4444-444444444444")
        moved = os.path.join(self.tmp.name, "moved")
        os.makedirs(moved)
        self.member("busy-one", idle)
        self.member("gone-one", gone, worktree=moved)
        self.member("app-id", "local_abc")
        self.c.app_sessions = lambda: {
            idle: {"sessionId": idle, "status": "idle", "cwd": self.tree, "name": "busy-one"},
            new: {"sessionId": new, "status": "busy", "cwd": moved, "name": "gone-one again"},
            other: {"sessionId": other, "status": "idle", "cwd": "/elsewhere", "name": "other"}}
        lines, untracked = self.c.session_report("a")
        text = "\n".join(lines)
        self.assertIn("IDLE-WITH-WORK busy-one: 1 uncommitted paths", text)
        self.assertIn(f"STALE gone-one: session 22222222 is not running; the one untracked session in its worktree is {new}", text)
        self.assertIn("NOT-CHECKED app-id", text)
        self.assertEqual(sorted(x["sessionId"] for x in untracked), [new, other])
        self.assertEqual(self.told, [])  # no message without send
        self.c.session_report("a", send=True)
        self.assertEqual([n for n, _ in self.told], ["busy-one"])


if __name__ == "__main__":
    unittest.main()
