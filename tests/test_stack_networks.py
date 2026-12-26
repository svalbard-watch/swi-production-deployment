"""stack.yml: each service is only on the networks it needs, and Redis has a user per service."""

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
STACK = yaml.safe_load((ROOT / "stack.yml").read_text(encoding="utf-8"))

NETWORKS = {
    "dokploy-network": {
        "mapproxy-server", "met-public-api", "titiler-cache", "elevation_api", "frontend", "landing-proxy",
    },
    "internal": {"mapproxy-server", "met-public-api", "titiler-cache", "elevation_api", "frontend"},
    "redis": {"redis", "mapproxy-server", "met-public-api"},
    "titiler": {"met-tilling-api", "titiler-cache"},
    "esri": {"esri-cache", "frontend"},
    "jobs": {"CRON_seaice_cache", "CRON_avalanche_cache", "CRON_metobs_cache", "CRON_AAforecast_cache"},
}


def environment(service):
    env = STACK["services"][service]["environment"]
    return env if isinstance(env, dict) else dict(line.split("=", 1) for line in env)


def redis_users():
    script = STACK["services"]["redis"]["command"][-1]
    return {line.split()[1]: line.split()[2:] for line in script.splitlines() if line.startswith("user ")}


class NetworksTest(unittest.TestCase):
    def test_each_service_is_only_on_the_networks_it_needs(self):
        members = {name: set() for name in STACK["networks"]}
        for name, service in STACK["services"].items():
            for network in service["networks"]:
                members[network].add(name)
        self.assertEqual(members, NETWORKS)

    def test_redis_and_titiler_have_no_way_out(self):
        closed = {name for name, spec in STACK["networks"].items() if spec.get("internal")}
        self.assertEqual(closed, {"redis", "titiler"})


class RedisUsersTest(unittest.TestCase):
    def test_the_default_user_is_off(self):
        self.assertEqual(redis_users()["default"], ["off"])

    def test_no_user_has_every_command_or_every_key(self):
        for name, rules in redis_users().items():
            with self.subTest(name):
                self.assertFalse({"~*", "allkeys", "allcommands", "&*"} & set(rules))
                self.assertFalse([rule for rule in rules if rule.startswith("+@")])

    def test_only_the_health_user_has_no_password_and_it_can_only_ping(self):
        users = redis_users()
        self.assertEqual([name for name, rules in users.items() if "nopass" in rules], ["health"])
        self.assertEqual(users["health"], ["on", "nopass", "+ping"])

    def test_each_service_logs_in_as_its_own_user_with_its_own_password(self):
        mapproxy, metobs = environment("mapproxy-server"), environment("met-public-api")
        logins = {
            mapproxy["MAPPROXY_REDIS_USERNAME"]: mapproxy["MAPPROXY_REDIS_PASSWORD"],
            metobs["SWI_METSERVICES_REDIS_USERNAME"]: metobs["SWI_METSERVICES_REDIS_PWD"],
        }
        self.assertEqual(set(logins), set(redis_users()) - {"default", "health"})
        self.assertEqual(len(set(logins.values())), 2)

        script = STACK["services"]["redis"]["command"][-1]
        redis_env = environment("redis")
        for user, password in logins.items():
            with self.subTest(user):
                variable = re.search(rf'user {user} on #\$\$\(sha256 "\$\$(\w+)"\)', script).group(1)
                self.assertEqual(redis_env[variable], password)


if __name__ == "__main__":
    unittest.main()
