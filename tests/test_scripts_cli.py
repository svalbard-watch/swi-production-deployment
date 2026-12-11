"""Command lines of lint_stack.py and promotion_summary.py, as the workflows call them."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import lint_stack  # noqa: E402
import promotion_summary  # noqa: E402

CLEAN = "services:\n  api:\n    image: x:1\nnetworks:\n  public:\n    driver: overlay\n"


# --- lint_stack -----------------------------------------------------------------------


def test_lint_rejects_a_non_mapping():
    assert lint_stack.lint(["services"]) == ["not a YAML mapping"]


def test_lint_cli_clean(tmp_path, capsys):
    (tmp_path / "stack.yml").write_text(CLEAN)
    assert lint_stack.main([str(tmp_path / "stack.yml")]) == 0
    out = capsys.readouterr().out
    assert "stack name (the Dokploy app name) may be at most 59 characters" in out
    assert out.endswith("OK: no Compose-only features found\n")


def test_lint_cli_reports_every_file(tmp_path, capsys):
    (tmp_path / "a.yml").write_text(CLEAN)
    (tmp_path / "b.yml").write_text("name: swi\nservices:\n  api:\n    restart: always\n")
    assert lint_stack.main([str(tmp_path / "a.yml"), str(tmp_path / "b.yml")]) == 1
    out = capsys.readouterr().out
    assert "b.yml: top-level `name`" in out
    assert "b.yml: services.api.restart" in out
    assert "OK:" not in out


# --- promotion_summary ----------------------------------------------------------------


def version(release, **components):
    return {
        "release": release,
        "release_name": "Fox",
        "components": {k: {"version": v} for k, v in components.items()},
    }


def test_removed_component_and_baseline_without_major():
    out = promotion_summary.build_summary(
        version("3.0.0", a="1.0.0", gone="2.0.0"),
        version("3.0.1", a="1.0.1"),
        baseline=version("3.0.0", a="1.0.0"),
    )
    assert "| gone | `2.0.0` | - | removed |" in out
    assert "| a | `1.0.0` | `1.0.1` | patch |" in out  # no URL: plain name
    assert "raised to a major version" not in out
    assert "(no date)" in out


@pytest.fixture
def files(tmp_path):
    paths = {}
    for name, data in {
        "base": version("3.0.0", a="1.0.0"),
        "head": version("4.0.0", a="2.0.0"),
        "baseline": version("3.0.0", a="1.0.0"),
    }.items():
        paths[name] = tmp_path / f"{name}.json"
        paths[name].write_text(json.dumps(data))
    return paths


def test_summary_cli_staging(files, capsys):
    assert promotion_summary.main(["p", str(files["base"]), str(files["head"]), str(files["baseline"])]) == 0
    out = capsys.readouterr().out
    assert out.startswith('## 🧊 Release 4.0.0 "Fox"')
    assert "raised to a major version by: **a** (1.0.0 -> 2.0.0)." in out
    assert "frozen" not in out


def test_summary_cli_production(files, capsys):
    assert promotion_summary.main(["p", "--production", str(files["base"]), str(files["head"])]) == 0
    assert "`pre-prod` is frozen at this stage" in capsys.readouterr().out


@pytest.mark.parametrize("args", [[], ["one.json"], ["a", "b", "c", "d"]])
def test_summary_cli_usage(capsys, args):
    assert promotion_summary.main(["p", *args]) == 2
    assert "Usage: promotion_summary.py" in capsys.readouterr().err
