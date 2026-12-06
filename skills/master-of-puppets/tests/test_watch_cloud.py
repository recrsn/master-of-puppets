"""watch_cloud keeps the last state of each cloud task, so a restarted watch prints only changes.
Run: python3 -I skills/master-of-puppets/tests/test_watch_cloud.py
Runs in its own empty MACHINE_LEASE_DIR; no cloud task is read."""
import importlib
import io
import os
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import warnings
from contextlib import redirect_stdout

SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts")


class Stop(Exception):
    pass


class WatchCloud(unittest.TestCase):
    def setUp(self):
        warnings.simplefilter("ignore", ResourceWarning)
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["MACHINE_LEASE_DIR"] = self.tmp.name
        sys.path.insert(0, SCRIPTS)
        for name in ("moplib", "coordinator"):
            sys.modules.pop(name, None)
        self.c = importlib.import_module("coordinator")
        self.state = {"t1": "running", "t2": "done"}
        self.read_state = self.c.cloud_state
        self.c.cloud_state = lambda tid: self.state[tid]
        self.c.nap = lambda s: (_ for _ in ()).throw(Stop())
        self.path = os.path.join(self.tmp.name, "cloud-a.txt")
        with open(self.path, "w") as f:
            f.write("t1 w1\nt2 w2\n")

    def tearDown(self):
        sys.path.remove(SCRIPTS)
        self.tmp.cleanup()

    def cycle(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(Stop):
            self.c.watch_cloud(self.path, 1)
        return [x for x in out.getvalue().splitlines() if x]

    def test_a_restart_prints_only_changes(self):
        self.assertEqual(len(self.cycle()), 2)
        self.assertEqual(self.cycle(), [])  # a new watch: nothing changed
        self.state["t1"] = "done"
        self.assertEqual(self.cycle(), ["CLOUD t1 w1 done"])

    def test_legacy_task_uses_bundled_provider(self):
        provider, = self.c.CLOUD_PROVIDERS
        adapter = self.c.cloud_adapter(provider)
        self.assertTrue(self.c.session_link(provider, "t1").endswith("/t1"))
        result = SimpleNamespace(stdout='{"type":"complete","task":{"status":"running"}}', stderr="")
        with patch.object(adapter.subprocess, "run", return_value=result) as command:
            self.assertEqual(self.read_state("t1"), "status=running")
            self.assertIn("t1", command.call_args.args[0])

    def test_watch_admission_is_per_coordinator_and_released_on_exit(self):
        first = SimpleNamespace(me="first")
        second = SimpleNamespace(me="second")
        started = []

        def run(args):
            started.append(args.me)
            if args is first:
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(self.c.watch_cmd(first), 0)
                self.assertIn("already active", output.getvalue())
                self.assertEqual(self.c.watch_cmd(second), 0)
                raise Stop()
            return 0

        with patch.object(self.c, "watch_stream", side_effect=run):
            for _ in range(2):
                with self.assertRaises(Stop):
                    self.c.watch_cmd(first)
        self.assertEqual(started, ["first", "second", "first", "second"])


if __name__ == "__main__":
    unittest.main()
