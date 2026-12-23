"""Every cache job passes its monitoring endpoint, so a missed run can raise an alert."""

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
STACK = yaml.safe_load((ROOT / "stack.yml").read_text(encoding="utf-8"))
EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")

HEARTBEATS = {
    "CRON_seaice_cache": "SWI_SEAICE_MONITORING_ENDPOINT",
    "CRON_avalanche_cache": "SWI_AVALANCHE_MONITORING_ENDPOINT",
    "CRON_metobs_cache": "SWI_METOBS_MONITORING_ENDPOINT",
    "CRON_AAforecast_cache": "SWI_AAFORECAST_MONITORING_ENDPOINT",
}


class HeartbeatTest(unittest.TestCase):
    def test_every_cron_job_has_a_heartbeat(self):
        crons = {name for name in STACK["services"] if name.startswith("CRON_")}
        self.assertEqual(crons, set(HEARTBEATS))

    def test_each_job_gets_its_endpoint_from_the_environment(self):
        for service, variable in HEARTBEATS.items():
            with self.subTest(service):
                self.assertIn(
                    f"{variable}=${{{variable}}}", STACK["services"][service]["environment"]
                )
                self.assertRegex(EXAMPLE, rf"(?m)^{variable}=")


if __name__ == "__main__":
    unittest.main()
