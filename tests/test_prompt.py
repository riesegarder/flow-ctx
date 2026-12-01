import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import prompt  # noqa: E402


class Prompt(unittest.TestCase):
    def typed(self, keys):
        shown = []
        it = iter(keys)
        value = prompt.masked_input("> ", read=lambda: next(it, ""), write=shown.append)
        return value, "".join(shown)

    def test_every_character_shows_as_a_star(self):
        value, shown = self.typed("abc\r")
        self.assertEqual(value, "abc")
        self.assertEqual(shown, "> ***\n")

    def test_backspace_and_special_keys(self):
        value, shown = self.typed(["a", "b", "\x08", "\xe0", "K", "c", "\x16", "\r"])
        self.assertEqual(value, "ac", "backspace removes, arrows and ctrl codes are ignored")
        self.assertIn("\b \b", shown)

    def test_ctrl_c_stops(self):
        with self.assertRaises(KeyboardInterrupt):
            self.typed(["a", "\x03"])

    def test_repeated_paste(self):
        token = ".".join(["a" * 24, "b" * 6, "c" * 38])  # token-shaped, built so secret scanners don't flag it
        self.assertEqual(prompt.repeats(token), 1)
        self.assertEqual(prompt.repeats(token * 4), 4)
        self.assertTrue(prompt.DISCORD_TOKEN.fullmatch(token))
        self.assertFalse(prompt.DISCORD_TOKEN.fullmatch(token * 2))


if __name__ == "__main__":
    unittest.main()
