import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import out  # noqa: E402
import secret  # noqa: E402

# token-shaped but made up; put together here so secret scanners don't take the source for a leaked token
TOKEN = ".".join(["x" * 26, "y" * 6, "z" * 38])


class TokenCmd(unittest.TestCase):
    def run_cmd(self, printed):
        cmd = subprocess.list2cmdline([sys.executable, "-c", f"import sys; sys.stdout.buffer.write({printed!r}.encode())"])
        return secret.bot_token({"token_cmd": cmd})  # no "token" name: nothing is cached

    def test_crlf_quotes_and_banner_lines_are_dropped(self):
        self.assertEqual(self.run_cmd(TOKEN + "\r\n"), TOKEN)
        self.assertEqual(self.run_cmd(f'"{TOKEN}"\r\n'), TOKEN)
        self.assertEqual(self.run_cmd(f"vault unlocked\r\n{TOKEN}\r\n"), TOKEN)
        # what `cmd /c echo %VAR%` prints under shell=True: the outer quoting leaves a trailing quote
        self.assertEqual(self.run_cmd(TOKEN + '"\n'), TOKEN)

    def test_unset_variable_is_refused_not_cached(self):
        with self.assertRaises(out.Fail) as e:
            self.run_cmd("%CTX_TEST_NEVER_SET%\r\n")
        self.assertIn("unset variable", str(e.exception))
        self.assertIn("nothing cached", str(e.exception))


if __name__ == "__main__":
    unittest.main()
