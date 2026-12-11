import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import polar_voice  # noqa: E402


class PolarVoiceTest(unittest.TestCase):
    def test_pick_is_stable_for_a_key(self):
        self.assertEqual(polar_voice.pick("3.0.0"), polar_voice.pick("3.0.0"))
        self.assertIn(polar_voice.pick("3.0.0"), polar_voice.QUOTES["playful"])
        self.assertIn(polar_voice.pick("2026-12-12fail", "steady"), polar_voice.QUOTES["steady"])

    def test_pick_accepts_a_missing_key(self):
        self.assertIn(polar_voice.pick(None), polar_voice.QUOTES["playful"])

    def test_footer_is_signed_and_separated(self):
        footer = polar_voice.footer("3.0.0")
        self.assertEqual(footer[:2], ["", "---"])
        self.assertIn(polar_voice.pick("3.0.0"), footer[2])
        self.assertTrue(footer[2].endswith(f"· {polar_voice.SIGNATURE}</sub>"))

    def test_quotes_stay_short_and_table_safe(self):
        for mood, quotes in polar_voice.QUOTES.items():
            for quote in quotes:
                with self.subTest(mood=mood, quote=quote):
                    self.assertLessEqual(len(quote), 100)
                    self.assertNotIn("|", quote)
                    self.assertNotIn("<", quote)


if __name__ == "__main__":
    unittest.main()
