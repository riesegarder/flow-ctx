import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import project  # noqa: E402


class DataRoot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name).resolve()

    def tearDown(self):
        self.tmp.cleanup()

    def test_worktrees_share_the_main_checkout_without_running_git(self):
        main = self.base / "main"
        (main / ".git" / "worktrees" / "wt").mkdir(parents=True)
        (main / ".git" / "worktrees" / "wt" / "commondir").write_text("../..\n", encoding="utf-8")
        wt = main / ".claude" / "worktrees" / "wt"
        (wt / "sub").mkdir(parents=True)
        (wt / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'wt'}\n", encoding="utf-8")
        self.assertEqual(project.git_common_root(wt / "sub"), main)
        self.assertEqual(project.git_common_root(main / "sub"), main)
        self.assertEqual(Path(project.data_root(wt)), main)

    def test_outside_git_is_the_folder_itself(self):
        self.assertIsNone(project.git_common_root(self.base))


class WatcherLaunch(unittest.TestCase):
    def test_the_watcher_doesnt_inherit_this_commands_onefile_parent(self):
        import live

        with unittest.mock.patch.dict(os.environ, {"NUITKA_ONEFILE_PARENT": "1234", "NUITKA_ONEFILE_START": "x", "CTX_KEEP": "1"}):
            env = live.watcher_env()
        self.assertNotIn("NUITKA_ONEFILE_PARENT", env)
        self.assertNotIn("NUITKA_ONEFILE_START", env)
        self.assertEqual(env["CTX_KEEP"], "1")

    def launch_in_locked_job(self, attached_ok):
        import live

        calls = []

        def popen(cmd, creationflags=0, **kw):
            calls.append(creationflags)
            if creationflags & live.BREAKAWAY:
                raise PermissionError("no breakaway")

        with tempfile.TemporaryDirectory() as d, \
                unittest.mock.patch.object(live.os, "name", "nt"), \
                unittest.mock.patch.object(live, "in_job", lambda: True), \
                unittest.mock.patch.object(live.subprocess, "Popen", popen):
            p = unittest.mock.Mock(data=Path(d), root=Path(d))
            return live.start_watcher(p, attached_ok=attached_ok), calls

    def test_a_job_without_breakaway_starts_nothing_detached(self):
        started, calls = self.launch_in_locked_job(attached_ok=False)
        self.assertFalse(started)
        self.assertEqual(len(calls), 1)

    def test_a_long_command_runs_the_watcher_as_its_own_child(self):
        import live

        started, calls = self.launch_in_locked_job(attached_ok=True)
        self.assertTrue(started)
        self.assertEqual(calls[-1], live.NO_WINDOW)


if __name__ == "__main__":
    unittest.main()
