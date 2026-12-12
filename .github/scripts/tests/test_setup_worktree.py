import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/setup-worktree.sh"


class DevVarsLinkTest(unittest.TestCase):
    def run_setup(self, existing=None):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project, worktree, bin_dir = tmp / "project", tmp / "worktree", tmp / "bin"
        for directory in (project, worktree / "scripts", bin_dir):
            directory.mkdir(parents=True)
        (project / ".dev.vars").write_text("SECRET=main\n")
        shutil.copy(SCRIPT, worktree / "scripts")
        for tool in ("cargo", "npm", "git"):
            (bin_dir / tool).write_text("#!/bin/sh\n")
            (bin_dir / tool).chmod(0o755)
        target = worktree / ".dev.vars"
        if existing is not None:
            target.write_text(existing)
        subprocess.run(
            ["bash", worktree / "scripts/setup-worktree.sh"],
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "T3CODE_PROJECT_ROOT": str(project)},
            check=True,
            capture_output=True,
        )
        return project / ".dev.vars", target

    def test_links_the_main_checkout_env_file_when_the_worktree_has_none(self):
        source, target = self.run_setup()
        self.assertTrue(target.is_symlink())
        self.assertEqual(target.resolve(), source.resolve())

    def test_keeps_a_real_env_file(self):
        _, target = self.run_setup(existing="SECRET=worktree\n")
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_text(), "SECRET=worktree\n")
