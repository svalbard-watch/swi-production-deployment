import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import polar_voice  # noqa: E402
from promotion_summary import build_summary  # noqa: E402


def version(release, **components):
    return {
        "release": release,
        "release_name": "Fox",
        "release_date": "2026-11-22",
        "components": {k: {"url": f"https://example.com/{k}", "version": v} for k, v in components.items()},
    }


class PromotionSummaryTest(unittest.TestCase):
    def test_table_lists_only_changed_components(self):
        base = version("2.0.9", a="1.0.0", b="2.0.0", c="3.0.0")
        head = version("2.1.0", a="1.1.0", b="2.0.0", c="3.0.1")
        out = build_summary(base, head)
        self.assertIn("| [a](https://example.com/a) | `1.0.0` | `1.1.0` | minor |", out)
        self.assertIn("| [c](https://example.com/c) | `3.0.0` | `3.0.1` | patch |", out)
        self.assertNotIn("| [b]", out)

    def test_new_component_and_major_explanation(self):
        base = version("2.0.9", a="0.0.1")
        head = version("3.0.0", a="1.0.1", f="2.11.0")
        baseline = version("2.0.9", a="0.0.1")
        out = build_summary(base, head, baseline)
        self.assertIn("**a** (0.0.1 -> 1.0.1)", out)
        self.assertIn("| [f](https://example.com/f) | - | `2.11.0` | new |", out)
        self.assertNotIn("raised to a major version by: **f**", out)

    def test_lists_the_maintainer_commands(self):
        base = version("2.0.9", a="1.0.0")
        out = build_summary(base, base)
        for command in ("/ignore", "/name", "/add-ref"):
            self.assertIn(command, out)
        self.assertNotIn("frozen", out)
        self.assertIn("frozen", build_summary(base, base, production=True))

    def test_lists_the_prerelease_commands_as_staging_only_on_the_production_pr(self):
        base = version("2.0.9", a="1.0.0")
        for production in (False, True):
            out = build_summary(base, base, production=production)
            self.assertIn("| `/alpha` or `/beta` |", out)
            self.assertIn("| `/stable` |", out)
        on_production = build_summary(base, base, production=True)
        rows = [line for line in on_production.splitlines() if line.startswith(("| `/alpha`", "| `/stable`"))]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row.endswith("| staging PR only |") for row in rows))
        self.assertIn("`/name`, `/alpha`, `/beta`, `/stable` and `/add-ref` change files", on_production)

    def test_names_the_right_target_and_signs_off(self):
        base, head = version("2.0.9", a="1.0.0"), version("2.1.0", a="1.1.0")
        staging = build_summary(base, head)
        self.assertIn("ready for pre-prod. Pre-prod runs `2.0.9` today", staging)
        self.assertNotIn("production", staging.split("<details>")[0])
        self.assertIn("ready for production. Production runs `2.0.9` today", build_summary(base, head, production=True))
        self.assertIn('## 🧊 Release 2.1.0 "Fox"', staging)
        self.assertIn(polar_voice.pick("2.1.0"), staging)
        self.assertIn("· polar-night-shift</sub>", staging)

    def test_release_without_a_name(self):
        head = version("2.1.0", a="1.1.0")
        head["release_name"] = ""
        self.assertIn("## 🧊 Release 2.1.0\n", build_summary(version("2.0.9", a="1.0.0"), head))

    def test_lists_hold_and_unhold(self):
        out = build_summary(version("2.0.9"), version("2.1.0"))
        self.assertIn("`/hold <image> <tag> <reason>`", out)
        self.assertIn("`/unhold <image>`", out)
        self.assertIn("Several `/ignore` lines may go in one comment.", out)

    def test_no_changes(self):
        base = version("2.0.9", a="1.0.0")
        self.assertIn("No component version changes.", build_summary(base, base))


if __name__ == "__main__":
    unittest.main()
