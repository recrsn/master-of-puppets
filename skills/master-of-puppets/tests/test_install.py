import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import install as mop_install  # noqa: E402
import verify_install  # noqa: E402


class TestInstall(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.old_env = os.environ.pop("MOP_STATE_DIR", None)

    def tearDown(self):
        if self.old_env is not None:
            os.environ["MOP_STATE_DIR"] = self.old_env
        else:
            os.environ.pop("MOP_STATE_DIR", None)
        self.tmp.cleanup()

    def test_migrates_legacy_machine_leases_dir_and_removes_legacy_helpers(self):
        legacy = self.home / ".local" / "state" / "machine-leases"
        (legacy / "rules").mkdir(parents=True)
        (legacy / "rules" / "fleet.md").write_text("# Fleet Rules\n")
        for helper in ("moplib.py", "coordinator.py", "puppet.py", "server.py"):
            (legacy / helper).write_text("# legacy\n")

        state_dir = mop_install.run_install(home=self.home, sync_skills=False, workflows=False)
        self.assertEqual(state_dir, self.home / ".local" / "state" / "master-of-puppets")
        self.assertFalse(legacy.exists())
        self.assertTrue((state_dir / "rules" / "fleet.md").is_file())
        for helper in ("moplib.py", "coordinator.py", "puppet.py", "server.py"):
            self.assertFalse((state_dir / helper).exists())
        src = json.loads((state_dir / "source.json").read_text())
        self.assertEqual(src["commit"], mop_install.git_head(SCRIPTS))

    def test_syncs_skill_roots_and_deploys_workflows_without_overwriting_local_json(self):
        (self.home / ".gemini" / "config").mkdir(parents=True)
        (self.home / ".agents" / "skills" / "master-of-puppets").mkdir(parents=True)
        claude = self.home / ".claude" / "skills"
        claude.mkdir(parents=True)
        os.symlink(self.home / ".agents" / "skills" / "master-of-puppets", claude / "master-of-puppets")

        wf_mop = self.home / ".t3" / "workflows" / "mop"
        wf_mop.mkdir(parents=True)
        (self.home / ".t3" / "workflows" / "coordinator.ts").write_text("// old\n")
        (wf_mop / "local.json").write_text('{"space":"local"}\n')

        state_dir = mop_install.run_install(home=self.home)
        for root in (self.home / ".agents" / "skills", self.home / ".gemini" / "config" / "skills"):
            for role in mop_install.skill_roles():
                self.assertTrue((root / role / "SKILL.md").is_file())
                self.assertFalse((root / role).is_symlink())
        for role in mop_install.skill_roles():
            self.assertTrue((claude / role).is_symlink())

        self.assertEqual((wf_mop / "local.json").read_text(), '{"space":"local"}\n')
        self.assertIn("mop-", (self.home / ".t3" / "workflows" / "coordinator.ts").read_text())
        self.assertTrue((wf_mop / "core.ts").is_file())
        self.assertTrue((wf_mop / "coord.py").is_file())

        # Every synced skill file matches the working tree copy
        src_skill = (mop_install.SKILLS_SRC / "master-of-puppets" / "SKILL.md").read_bytes()
        self.assertEqual((self.home / ".agents" / "skills" / "master-of-puppets" / "SKILL.md").read_bytes(), src_skill)
        self.assertEqual((self.home / ".gemini" / "config" / "skills" / "master-of-puppets" / "SKILL.md").read_bytes(), src_skill)

        # verify_install rejects a wrong commit SHA
        os.environ["MOP_STATE_DIR"] = str(state_dir)
        with self.assertRaises(ValueError):
            verify_install.verify("0" * 40, [self.home / ".agents" / "skills"])


if __name__ == "__main__":
    unittest.main()
