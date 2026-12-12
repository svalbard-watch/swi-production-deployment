"""rollback-component.yml offers exactly the services of stack.yml."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_the_service_choice_matches_the_stack():
    workflow = yaml.safe_load((ROOT / ".github/workflows/rollback-component.yml").read_text(encoding="utf-8"))
    # PyYAML reads the bare `on:` key as True
    options = workflow[True]["workflow_dispatch"]["inputs"]["service"]["options"]
    stack = yaml.safe_load((ROOT / "stack.yml").read_text(encoding="utf-8"))
    assert options == list(stack["services"]), (
        "Update the `service` options of rollback-component.yml to the services of stack.yml"
    )
