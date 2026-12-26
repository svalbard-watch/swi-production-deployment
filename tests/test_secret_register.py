"""Every secret that stack.yml reads has a line in the register of API_KEYS.md."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRET = re.compile(r"_(KEY|TOKEN|SECRET|PWD|PASSWORD|USERS|MONITORING_ENDPOINT)$")


class SecretRegisterTest(unittest.TestCase):
    def test_every_secret_of_the_stack_is_in_the_register(self):
        stack = (ROOT / "stack.yml").read_text(encoding="utf-8")
        # Only `${NAME...}` comes from Dokploy; `$${...}` is read inside a container.
        variables = set(re.findall(r"(?<!\$)\$\{(\w+)", stack))
        secrets = {name for name in variables if SECRET.search(name)}
        self.assertIn("SWI_REDIS_METOBS_PWD", secrets)

        text = (ROOT / "API_KEYS.md").read_text(encoding="utf-8")
        section = text.split("## Register of secrets", 1)[1].split("\n## ", 1)[0]
        rows = "\n".join(line for line in section.splitlines() if line.startswith("|"))
        self.assertEqual({name for name in secrets if f"`{name}`" not in rows}, set())


if __name__ == "__main__":
    unittest.main()
