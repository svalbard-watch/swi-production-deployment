"""The logs of stack.yml: capped in size, and nothing in them describes a visitor."""

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
TEXT = (ROOT / "stack.yml").read_text(encoding="utf-8")
STACK = yaml.safe_load(TEXT)

CAPPED = {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}

# nginx variables that describe the visitor or carry the query string.
VISITOR_FIELDS = (
    "remote_addr",
    "proxy_add_x_forwarded_for",
    "http_x_forwarded_for",
    "realip_remote_addr",
    "http_user_agent",
    "http_referer",
    "http_cookie",
    "request_uri",
    "request",
    "args",
    "query_string",
    "arg_",
)


def log_formats():
    """Each nginx log_format of the stack's inline configs: name and its whole format string."""
    pattern = r"log_format\s+(\w+)\s+((?:'[^']*'\s*)+);"
    return {name: body for name, body in re.findall(pattern, TEXT)}


class Logging(unittest.TestCase):
    def test_every_service_caps_its_log(self):
        for name, service in STACK["services"].items():
            with self.subTest(service=name):
                self.assertEqual(service.get("logging"), CAPPED)

    def test_every_access_log_names_a_lean_format_or_is_off(self):
        """The default `combined` format logs the user agent and referrer of each request."""
        formats = log_formats()
        access_logs = re.findall(r"access_log\s+([^;]+);", TEXT)
        self.assertTrue(access_logs)
        for line in access_logs:
            with self.subTest(access_log=line):
                parts = line.split()
                self.assertTrue(
                    parts == ["off"] or (len(parts) == 2 and parts[1] in formats),
                    f"access_log {line}: give it one of {sorted(formats)} or turn it off",
                )

    def test_no_log_format_describes_the_visitor(self):
        formats = log_formats()
        self.assertTrue(formats)
        for name, body in formats.items():
            variables = re.findall(r"\$\$(\w+)", body)
            with self.subTest(log_format=name):
                self.assertTrue(variables)
                for variable in variables:
                    self.assertFalse(
                        variable in VISITOR_FIELDS or variable.startswith("arg_"),
                        f"log_format {name} logs ${variable}",
                    )


if __name__ == "__main__":
    unittest.main()
