import sys
import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main()
