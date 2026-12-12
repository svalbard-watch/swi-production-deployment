"""rollback-component.yml offers the full deployment and exactly the services of stack.yml."""

import os
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import rollback  # noqa: E402


@pytest.mark.skipif(
    os.environ.get("GITHUB_HEAD_REF", "").startswith("rollback/"),
    reason="a full rollback restores an older stack.yml, whose services may differ from today's list",
)
def test_the_service_choice_matches_the_stack():
    workflow = yaml.safe_load((ROOT / ".github/workflows/rollback-component.yml").read_text(encoding="utf-8"))
    # PyYAML reads the bare `on:` key as True
    options = workflow[True]["workflow_dispatch"]["inputs"]["service"]["options"]
    stack = yaml.safe_load((ROOT / "stack.yml").read_text(encoding="utf-8"))
    assert options == [rollback.FULL, *stack["services"]], (
        "Update the `service` options of rollback-component.yml to the services of stack.yml"
    )
