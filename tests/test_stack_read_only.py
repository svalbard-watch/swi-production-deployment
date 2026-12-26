"""Every SWI service has a read-only root filesystem, and a writable place for what it writes."""

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SERVICES = yaml.safe_load((ROOT / "stack.yml").read_text(encoding="utf-8"))["services"]

# nginx caches: they write their configuration at start
WRITABLE = {"titiler-cache", "esri-cache", "landing-proxy"}

# What each image writes besides /tmp and its published data
WRITTEN = {
    "mapproxy-server": {"/run/mapproxy"},
    "CRON_seaice_cache": {"/swi/data"},
    "CRON_avalanche_cache": {"/swi/maps", "/swi/static"},
    "CRON_metobs_cache": {"/swi/config", "/swi/data/__swi-config__"},
    "CRON_AAforecast_cache": {"/swi/temp"},
    "elevation_api": {"/run", "/var/log/nginx", "/var/lib/nginx"},
}


def writable_targets(service):
    targets = set()
    for volume in service.get("volumes", []):
        if isinstance(volume, dict):
            targets.add(volume["target"])
        elif not volume.endswith(":ro"):
            targets.add(volume.split(":")[1].rstrip("/"))
    return targets


class ReadOnlyRootTest(unittest.TestCase):
    def test_only_the_nginx_caches_have_a_writable_root(self):
        writable = {name for name, service in SERVICES.items() if not service.get("read_only")}
        self.assertEqual(writable, WRITABLE)

    def test_read_only_services_can_write_where_they_need_to(self):
        for name, service in SERVICES.items():
            if name in WRITABLE:
                continue
            with self.subTest(name):
                needed = {"/tmp"} | WRITTEN.get(name, set())
                self.assertLessEqual(needed, writable_targets(service))

    def test_every_ram_folder_has_a_size_limit(self):
        for name, service in SERVICES.items():
            for volume in service.get("volumes", []):
                if isinstance(volume, dict) and volume["type"] == "tmpfs":
                    with self.subTest(service=name, target=volume["target"]):
                        self.assertGreater(volume["tmpfs"]["size"], 0)


if __name__ == "__main__":
    unittest.main()
