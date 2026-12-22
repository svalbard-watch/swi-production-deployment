"""The map server runs a pinned version of its configuration repository, never a branch."""

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
STACK = yaml.safe_load((ROOT / "stack.yml").read_text(encoding="utf-8"))

# A full commit id, or a release tag such as v1.2.3 / swi-mapproxy-configuration-v1.2.3
PINNED = re.compile(r"^(?:[0-9a-f]{40}|(?:[\w-]+-)?v\d+\.\d+\.\d+(?:-[\w.]+)?)$")


def environment(service):
    return dict(item.split("=", 1) for item in STACK["services"][service]["environment"])


class MapProxyConfigTest(unittest.TestCase):
    def test_the_configuration_version_is_a_commit_or_a_release_tag(self):
        ref = environment("mapproxy-server").get("SWI_MAPPROXY_CONFIG_REF")
        self.assertIsNotNone(ref, "mapproxy-server has no SWI_MAPPROXY_CONFIG_REF")
        self.assertRegex(ref, PINNED)

    def test_the_pattern_refuses_branches_and_short_ids(self):
        for ref in ("main", "pre-prod", "HEAD", "aec3c62", "${SWI_MAPPROXY_CONFIG_REF}"):
            with self.subTest(ref):
                self.assertNotRegex(ref, PINNED)
        for ref in ("v1.0.0", "swi-mapproxy-configuration-v0.2.0", "a" * 40):
            with self.subTest(ref):
                self.assertRegex(ref, PINNED)


if __name__ == "__main__":
    unittest.main()
