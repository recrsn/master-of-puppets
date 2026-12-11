"""Tests for Markdown rulebooks (fleet, machine, project, archive), CLI, WELCOME, sync and migration.
Run: python3 -I skills/master-of-puppets/tests/test_rules.py
Each test runs in its own isolated MACHINE_LEASE_DIR."""
import importlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts"))


def load_scripts(state_dir):
    os.environ["MACHINE_LEASE_DIR"] = state_dir
    os.environ["MOP_DIRECT"] = "1"
    if SCRIPTS not in sys.path:
        sys.path.insert(0, SCRIPTS)
    for mod in ("moplib", "coordinator", "puppet"):
        sys.modules.pop(mod, None)
    m = importlib.import_module("moplib")
    c = importlib.import_module("coordinator")
    p = importlib.import_module("puppet")
    return m, c, p


class MarkdownRulebooksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = os.path.join(self.tmp.name, "state")
        self.proj = os.path.join(self.tmp.name, "repo")
        os.makedirs(self.state, exist_ok=True)
        os.makedirs(self.proj, exist_ok=True)
        self.m, self.c, self.p = load_scripts(self.state)
        self.run_c("register", "coord", "--focus", "demo")

    def tearDown(self):
        self.tmp.cleanup()

    def run_c(self, *argv):
        buf, err = io.StringIO(), io.StringIO()
        cmd = [*argv, "--by", "coord"] if argv and argv[0] in ("rules", "memory") and argv[1] in ("add", "update", "supersede", "retire", "export", "import", "migrate", "remove") else list(argv)
        with redirect_stdout(buf), redirect_stderr(err):
            rc = self.c.main(cmd)
        return rc, buf.getvalue(), err.getvalue()

    def run_p(self, *argv):
        buf, err = io.StringIO(), io.StringIO()
        with redirect_stdout(buf), redirect_stderr(err):
            rc = self.p.main(list(argv))
        return rc, buf.getvalue(), err.getvalue()

    def test_parse_render_roundtrip_and_validation(self):
        sample = [
            {
                "id": "r-pr-template",
                "title": "Use repository PR template",
                "category": "PR & Review",
                "status": "active",
                "applies": ["coordinator", "puppet"],
                "updated": "2026-12-10T20:05:00+00:00",
                "by": "user",
                "body": "Always use `.github/pull_request_template.md`.\n\n- Keep sections intact.",
            },
        ]
        md = self.m.render_rulebook("Fleet Rules", sample)
        parsed = self.m.parse_rulebook(md)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["id"], "r-pr-template")
        self.assertEqual(parsed[0]["category"], "PR & Review")
        self.assertEqual(parsed[0]["applies"], ["coordinator", "puppet"])
        self.assertIn("- Keep sections intact.", parsed[0]["body"])
        self.assertTrue(self.m.validate_rulebook(parsed))

        # Duplicate ID rejected
        with self.assertRaises(ValueError):
            self.m.validate_rulebook([sample[0], dict(sample[0])])
        # Naive timestamp rejected
        bad = dict(sample[0], updated="2026-12-10T20:05:00")
        with self.assertRaises(ValueError):
            self.m.validate_rulebook([bad])
        # Bad status rejected
        bad_status = dict(sample[0], status="unknown")
        with self.assertRaises(ValueError):
            self.m.validate_rulebook([bad_status])

    def test_add_update_supersede_retire_and_role_filter(self):
        rc, out, _ = self.run_c(
            "rules", "add", "--scope", "fleet", "--id", "r-one",
            "--title", "First rule", "--category", "PR & Review",
            "--applies", "coordinator,puppet", "--body", "Do X first.",
        )
        self.assertEqual(rc, 0)
        self.assertIn("r-one", out)
        rev1 = self.run_p("rules", "rev")[1].strip()

        rc, out, _ = self.run_c(
            "rules", "add", "--scope", "machine", "--id", "r-scout-only",
            "--title", "Scout cadence", "--category", "Scouts",
            "--applies", "scout", "--body", "Check every 15m.",
        )
        self.assertEqual(rc, 0)
        rev2 = self.run_p("rules", "rev")[1].strip()
        self.assertNotEqual(rev1, rev2)

        # Role filtering
        rc, p_out, _ = self.run_p("rules", "list", "--role", "puppet")
        self.assertEqual(rc, 0)
        self.assertIn("r-one", p_out)
        self.assertNotIn("r-scout-only", p_out)
        rc, s_out, _ = self.run_p("rules", "list", "--role", "scout")
        self.assertEqual(rc, 0)
        self.assertIn("r-scout-only", s_out)
        self.assertNotIn("r-one", s_out)

        # Supersede r-one -> r-two
        rc, out, _ = self.run_c(
            "rules", "supersede", "--scope", "fleet", "--old", "r-one", "--new", "r-two",
            "--title", "Second rule", "--body", "Do Y instead.", "--reason", "user update",
        )
        self.assertEqual(rc, 0)
        self.assertIn("r-two supersedes r-one", out)
        rc, active_json, _ = self.run_p("rules", "list", "--scope", "fleet", "--json")
        self.assertEqual(rc, 0)
        ids = [r["id"] for r in json.loads(active_json)["rules"]]
        self.assertEqual(ids, ["r-two"])

        # Archived rule preserved with superseded-by status
        rc, all_json, _ = self.run_p("rules", "list", "--scope", "fleet", "--include-archived", "--json")
        statuses = {r["id"]: r["status"] for r in json.loads(all_json)["rules"]}
        self.assertEqual(statuses["r-one"], "superseded-by:r-two")
        self.assertEqual(statuses["r-two"], "active")

        # Retire r-two
        rc, out, _ = self.run_c("rules", "retire", "--scope", "fleet", "--id", "r-two", "--reason", "no longer needed")
        self.assertEqual(rc, 0)
        rc, active_json, _ = self.run_p("rules", "list", "--scope", "fleet", "--json")
        self.assertEqual(json.loads(active_json)["rules"], [])

        # Validate succeeds
        rc, v_out, _ = self.run_p("rules", "validate")
        self.assertEqual(rc, 0)
        self.assertIn("valid", v_out)

    def test_welcome_and_whoami_include_rules_rev(self):
        self.run_c("rules", "add", "--scope", "fleet", "--id", "r-draft",
                   "--title", "Draft first", "--category", "PR", "--applies", "puppet", "--body", "Always open Draft.")
        self.run_c("member", "add", "--coordinator", "coord", "--name", "m1", "--tool", "codex",
                   "--session-id", "s-m1", "--task", "demo", "--worktree", self.proj)
        rc, w_out, _ = self.run_c("welcome", "--coordinator", "coord", "--name", "m1")
        self.assertEqual(rc, 0)
        self.assertIn("Rules revision:", w_out)
        self.assertIn("[r-draft]", w_out)

        rc, who_out, _ = self.run_p("whoami", "--session-id", "s-m1")
        self.assertEqual(rc, 0)
        me = json.loads(who_out)
        self.assertEqual(len(me.get("rulesRev", "")), 8)

    def test_export_import_propagates_tombstones_and_keeps_machine_local(self):
        # Peer A adds fleet + machine rules, exports to Peer B
        self.run_c("rules", "add", "--scope", "fleet", "--id", "r-shared",
                   "--title", "Shared rule", "--body", "Sync me.")
        self.run_c("rules", "add", "--scope", "machine", "--id", "r-local-a",
                   "--title", "Host A only", "--body", "Stay on A.")
        rc, exp1, _ = self.run_c("rules", "export", "--scope", "fleet")
        self.assertEqual(rc, 0)
        exp1_file = os.path.join(self.tmp.name, "exp1.json")
        with open(exp1_file, "w") as f:
            f.write(exp1)

        # Import into Peer B
        state_b = os.path.join(self.tmp.name, "state_b")
        os.makedirs(state_b, exist_ok=True)
        _, cb, pb = load_scripts(state_b)
        with redirect_stdout(io.StringIO()):
            cb.main(["register", "coord-b", "--focus", "b"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cb.main(["rules", "import", "--file", exp1_file, "--by", "coord-b"])
        self.assertEqual(rc, 0)
        buf = io.StringIO()
        with redirect_stdout(buf):
            pb.main(["rules", "list", "--json"])
        b_ids = [r["id"] for r in json.loads(buf.getvalue())["rules"]]
        self.assertEqual(b_ids, ["r-shared"])  # machine rule r-local-a NOT imported

        # Retire r-shared on Peer A, re-export, import on Peer B -> must archive on B (no resurrection)
        self.m, self.c, self.p = load_scripts(self.state)
        rc, _, _ = self.run_c("rules", "retire", "--scope", "fleet", "--id", "r-shared", "--reason", "retired on A")
        self.assertEqual(rc, 0)
        rc, exp2, _ = self.run_c("rules", "export", "--scope", "fleet")
        self.assertEqual(rc, 0)
        exp2_file = os.path.join(self.tmp.name, "exp2.json")
        with open(exp2_file, "w") as f:
            f.write(exp2)

        _, cb, pb = load_scripts(state_b)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cb.main(["rules", "import", "--file", exp2_file, "--by", "coord-b"])
        self.assertEqual(rc, 0)
        buf = io.StringIO()
        with redirect_stdout(buf):
            pb.main(["rules", "list", "--scope", "fleet", "--json"])
        self.assertEqual(json.loads(buf.getvalue())["rules"], [])

    def test_migrate_legacy_json_and_memory_list_fallback(self):
        rc, _, _ = self.run_c("memory", "add", "--kind", "rule", "--text", "Legacy machine rule")
        self.assertEqual(rc, 0)
        rc, _, _ = self.run_c("memory", "add", "--kind", "rule", "--project-root", self.proj, "--text", "Legacy project rule")
        self.assertEqual(rc, 0)

        rc, out, _ = self.run_c("rules", "migrate", "--project-root", self.proj)
        self.assertEqual(rc, 0)
        self.assertIn("migrated 1 entries", out)
        # Legacy .json backed up to .json.bak
        self.assertTrue(os.path.exists(self.m.memory_path()[0] + ".bak"))
        self.assertFalse(os.path.exists(self.m.memory_path()[0]))
        # Backwards-compatible memory list reads from Markdown rulebooks
        rc, m_out, _ = self.run_p("memory", "list", "--project-root", self.proj)
        self.assertEqual(rc, 0)
        self.assertIn("Legacy machine rule", m_out)
        self.assertIn("Legacy project rule", m_out)


if __name__ == "__main__":
    unittest.main()
