"""round: a section that fails or times out is named again at the end, so a long round cannot hide it.
Run: python3 -I skills/master-of-puppets/tests/test_round.py
Runs in its own empty MACHINE_LEASE_DIR; nothing calls GitHub or sends a message."""
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import warnings
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts")


class Round(unittest.TestCase):
    def setUp(self):
        warnings.simplefilter("ignore", ResourceWarning)
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["MACHINE_LEASE_DIR"] = self.tmp.name
        sys.path.insert(0, SCRIPTS)
        for name in ("moplib", "coordinator"):
            sys.modules.pop(name, None)
        self.m = importlib.import_module("moplib")
        self.c = importlib.import_module("coordinator")
        self.m.RUN.env = {"MOP_ACTOR": "a"}
        roster = self.m.load_roster()
        roster["coordinators"]["a"] = {"heartbeat": self.m.now().isoformat(), "focus": "a", "prs": [], "tool": "claude"}
        self.m.save_roster(roster)

    def tearDown(self):
        sys.path.remove(SCRIPTS)
        self.tmp.cleanup()

    def test_a_failed_prs_section_is_named_at_the_end(self):
        def prs(*a):
            raise SystemExit(3)
        self.c.round_prs = prs
        out = io.StringIO()
        with redirect_stdout(out):
            code = self.c.main(["round"])
        self.assertEqual(code, 1)
        last = out.getvalue().strip().splitlines()[-1]
        self.assertTrue(last.startswith("ROUND INCOMPLETE — not checked: prs (exit 3)"), last)

    def test_helper_routes_on_a_legacy_roster(self):
        def run(*args, cli=self.c):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main(list(args)), 0)
            return output.getvalue()

        roster = self.m.load_roster()
        roster.pop("helpers")
        self.m.save_roster(roster)
        self.assertIn("no helpers", run("helper", "list"))
        run("helper", "set", "--resource", " Issue_Search ", "--session", "local-thread")
        run("helper", "set", "--resource", "Issue Search", "--session", "remote-thread",
            "--environment-id", "peer", "--title", "Lookup", "--access", "read-only", "--notes", "read issues")
        route = self.m.load_roster()["helpers"]["issue-search"]
        self.assertEqual(route, dict(resource="issue-search", thread_id="remote-thread", title="Lookup",
                                     environment_id="peer", access="read-only", notes="read issues"))
        sys.modules.pop("puppet", None)
        puppet = importlib.import_module("puppet")
        self.assertIn("read issues", run("helper", "list", cli=puppet))
        line = "issue-search -> Lookup (peer/remote-thread) [read-only]"
        self.assertIn(line, run("status", "--brief"))
        self.assertEqual(json.loads(run("status"))["helpers"], {"issue-search": route})
        with patch.object(self.c, "round_sessions", return_value=0), patch.object(self.c, "round_prs", return_value=0):
            self.assertIn(line, run("round"))
        self.assertNotIn("remote-thread", run("member", "stale"))
        self.assertEqual(self.m.load_roster()["members"], roster["members"])
        run("helper", "remove", "--resource", "ISSUE-SEARCH")
        self.assertIn("no helpers", run("helper", "list", cli=puppet))

    def test_role_routes_and_whoami(self):
        def run(*args, cli=self.c):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(cli.main(list(args)), 0)
            return output.getvalue()

        roster = self.m.load_roster()
        roster.pop("roles")
        self.m.save_roster(roster)
        self.assertIn("no roles", run("role", "list"))
        run("role", "set", "--role", "master", "--session", "master-thread",
            "--title", "Updates & Decisions", "--notes", "user front desk")
        run("role", "set", "--role", "governor", "--session", "gov-thread",
            "--environment-id", "peer", "--title", "Ops & Governance", "--notes", "hourly fleet audit")
        run("helper", "set", "--resource", "browser", "--session", "browser-thread",
            "--title", "Browser Helper", "--access", "read-only")
        roles = self.m.load_roster()["roles"]
        self.assertEqual(roles["master"], dict(role="master", thread_id="master-thread",
                                               title="Updates & Decisions", environment_id=None, notes="user front desk"))
        self.assertEqual(roles["governor"], dict(role="governor", thread_id="gov-thread",
                                                 title="Ops & Governance", environment_id="peer", notes="hourly fleet audit"))
        sys.modules.pop("puppet", None)
        puppet = importlib.import_module("puppet")
        self.assertIn("user front desk", run("role", "list", cli=puppet))
        self.assertEqual(json.loads(run("whoami", "--session-id", "master-thread", cli=puppet))["role"], "master")
        self.assertEqual(json.loads(run("whoami", "--session-id", "gov-thread", cli=puppet))["role"], "governor")
        helper_id = json.loads(run("whoami", "--session-id", "browser-thread", cli=puppet))
        self.assertEqual(helper_id["role"], "helper")
        self.assertEqual(helper_id["resource"], "browser")
        line = "governor -> Ops & Governance (peer/gov-thread)"
        self.assertIn(line, run("status", "--brief"))
        self.assertEqual(json.loads(run("status"))["roles"], roles)
        with patch.object(self.c, "round_sessions", return_value=0), patch.object(self.c, "round_prs", return_value=0):
            self.assertIn(line, run("round"))
        run("role", "remove", "--role", "master")
        run("role", "remove", "--role", "governor")
        self.assertIn("no roles", run("role", "list", cli=puppet))


    def test_optional_idle_refresh_updates_only_parked_worktrees(self):
        source = Path(self.tmp.name, "origin")
        clone = Path(self.tmp.name, "clone")

        def git(*args):
            return subprocess.check_output(["git", *map(str, args)], text=True,
                                           stderr=subprocess.STDOUT).strip()

        git("init", "-b", "trunk", source)
        def commit():
            git("-C", source, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit", "--allow-empty", "-m", "advance")

        commit()
        git("clone", "--origin", "upstream", source, clone)
        old = git("-C", clone, "rev-parse", "HEAD")
        paths = {"base": clone}
        for name in ("parked", "dirty", "active", "shared", "feature", "busy", "diverged"):
            paths[name] = Path(self.tmp.name, name)
            branch = ["-b", name] if name == "feature" else ["--detach"]
            git("-C", clone, "worktree", "add", *branch, paths[name], old)
        dirty = paths["dirty"] / "unfinished"
        dirty.write_text("keep")
        merge_head = Path(git("-C", paths["busy"], "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD"
        merge_head.write_text(old + "\n")
        git("-C", paths["diverged"], "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "commit", "--allow-empty", "-m", "local only")
        local = git("-C", paths["diverged"], "rev-parse", "HEAD")
        # Configuration saved through a symlink also applies to the linked worktrees.
        alias = Path(self.tmp.name, "checkout-alias")
        alias.symlink_to(clone, target_is_directory=True)
        key, root = self.m.project_key(str(alias))
        project = self.m.load_project(key, root)
        project["baseBranch"] = "trunk"
        self.m.save_project(project)
        roster = self.m.load_roster()
        roster["members"]["a"] = [{"name": n, "worktree": str(p), "status": "active" if n == "active" else "idle"}
                                  for n, p in paths.items()]
        roster["members"]["b"] = [{"name": "peer", "worktree": str(paths["shared"]), "status": "active"}]
        self.m.save_roster(roster)
        commit()
        new = git("-C", source, "rev-parse", "HEAD")

        with patch.object(self.c, "round_sessions", return_value=0), \
                patch.object(self.c, "round_prs", return_value=0), redirect_stdout(io.StringIO()):
            self.assertEqual(self.c.main(["round"]), 0)
            self.assertEqual(git("-C", clone, "rev-parse", "HEAD"), old)
            self.assertEqual(self.c.main(["round", "--refresh-idle-worktrees"]), 1)  # diverged

        for name, path in paths.items():
            expected = {"base": new, "parked": new, "diverged": local}.get(name, old)
            self.assertEqual(git("-C", path, "rev-parse", "HEAD"), expected, name)
        self.assertEqual(dirty.read_text(), "keep")
        self.assertTrue(merge_head.exists())
        self.assertEqual(self.m.load_roster()["members"], roster["members"])

    def test_active_only_leaves_paused_members_out(self):
        roster = self.m.load_roster()
        old = "2026-01-01T00:00:00+00:00"
        roster["members"]["a"] = [{"name": "p", "status": "paused", "updatedAt": old, "task": "parked"},
                                  {"name": "w", "status": "active", "updatedAt": old, "task": "working"}]
        self.m.save_roster(roster)
        out = io.StringIO()
        with redirect_stdout(out):
            self.c.round_stale(30, None, "a")
        text = out.getvalue()
        self.assertIn("w active", text)
        self.assertNotIn("p paused", text)
        self.assertIn("1 lines of paused members not shown", text)
        out = io.StringIO()
        with redirect_stdout(out):
            self.c.round_stale(30)
        self.assertIn("p paused", out.getvalue())  # without the flag, nothing is hidden

if __name__ == "__main__":
    unittest.main()
