"""update-info.py: component versions from the stack files, info/version.json and the
automatic release bump against the release-cycle baseline. Runs in tmp_path."""

import importlib.util
import json
import runpy
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "update-info.py"
spec = importlib.util.spec_from_file_location("update_info", SCRIPT)
ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ui)

STACK = """\
services:
  api:
    image: ghcr.io/svalbard-watch/swi-metobs-backend:3.1.0
  tiles:
    image: ghcr.io/svalbard-watch/swi-titiller
  redis:
    image: redis:7.4-alpine
  build-only:
    build: .
"""


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "stack.yml").write_text(STACK)
    return tmp_path


def write_json(path, data):
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(data))


def read_json(path):
    return json.loads(path.read_text())


# --- reading the stack ----------------------------------------------------------------


def test_extract_only_our_images(repo, capsys):
    (repo / "compose.yml").write_text("services: [broken\n")
    (repo / "compose.empty.yml").write_text("")
    (repo / "compose.volumes.yml").write_text("volumes: {}\n")
    assert ui.extract_versions_from_compose() == {
        "swi-metobs-backend": "3.1.0",
        "swi-titiller": "latest",
    }
    assert "Error parsing compose.yml" in capsys.readouterr().out


# --- comparing and bumping ------------------------------------------------------------


def test_compare_dicts():
    assert ui.compare_dicts({"a": 1, "b": 1, "c": 1}, {"b": 2, "c": 1, "d": 1}) == (
        {"d": 1},
        {"a": 1},
        {"b": (1, 2)},
    )


def test_display_changes(capsys):
    ui.display_changes({"a": 1}, {"a": 1})
    assert capsys.readouterr().out == "Up-to-date - Nothing to change\n"
    ui.display_changes({"a": 1, "b": 1}, {"b": 2, "c": 3})
    out = capsys.readouterr().out
    assert "=== New entries (green) ===\n\033[92mc: 3" in out
    assert "=== Removed entries (red) ===\n\033[91ma: 1" in out
    assert "=== Updated entries (blue) ===\n\033[94mb: 1 → 2" in out
    assert out.endswith("info/version.json updated successfully.\n")


@pytest.mark.parametrize(
    "old, new, level",
    [
        ("1.2.3", "1.2.3", None),
        ("1.2.3", "2.0.0", "major"),
        ("1.2.3", "1.3.0", "minor"),
        ("v1.2.3", "1.2.4", "patch"),
        ("trixie-p3.13-mp6.0.1-0.0.12", "trixie-p3.14-mp6.0.2-1.0.0", "patch"),
        ("latest", "1.0.0", "patch"),
    ],
)
def test_classify_bump(old, new, level):
    assert ui.classify_bump(old, new) == level


@pytest.mark.parametrize(
    "release, level, expected",
    [
        ("3.0.0", "major", "4.0.0"),
        ("3.0.2", "minor", "3.1.0"),
        ("3.0.2", "patch", "3.0.3"),
        ("dev-alpha", "patch", "0.0.1"),
    ],
)
def test_bump_release_version(release, level, expected):
    assert ui.bump_release_version(release, level) == expected


def components(**versions):
    return {repo.replace("_", "-"): {"url": "u", "version": v} for repo, v in versions.items()}


def test_release_bump_needs_a_baseline(repo):
    assert ui.load_baseline() is None
    assert ui.compute_release_bump(components(api="9.0.0"), "3.0.0") is None


def test_release_bump_takes_the_highest_level(repo):
    write_json(
        repo / ui.BASELINE_PATH,
        {"release": "3.0.0", "components": {"api": "1.0.0", "tiles": "1.0.0", "db": "1.0.0"}},
    )
    assert ui.compute_release_bump(components(api="1.0.1", tiles="1.1.0", db="1.0.0"), "x") == "3.1.0"
    assert ui.compute_release_bump(components(api="1.0.1", tiles="1.0.0", db="1.0.0"), "x") == "3.0.1"
    assert ui.compute_release_bump(components(api="2.0.0", tiles="1.1.0"), "x") == "4.0.0"
    # unchanged, or a component the cycle did not start with: no bump
    assert ui.compute_release_bump(components(api="1.0.0", new_one="5.0.0"), "x") is None


@pytest.mark.parametrize("version", ["1.0.1", "1.1.0", "2.0.0"])
def test_the_cycle_after_an_alpha_leads_to_the_same_release(repo, version):
    ui.write_baseline(
        {"release": "3.0.0", "prerelease_type": "alpha1", "components": components(api="1.0.0")}
    )
    assert ui.compute_release_bump(components(api=version), "3.0.0") == "3.0.0"
    assert ui.compute_release_bump(components(api="1.0.0"), "3.0.0") is None


# --- version.json and the baseline ---------------------------------------------------


def test_update_creates_version_json(repo):
    ui.update_version_json({"swi-titiller": "0.1.0"})
    data = read_json(repo / "info" / "version.json")
    assert data["release"] == "dev-alpha"
    assert data["components"] == {
        "swi-titiller": {"url": "https://github.com/svalbard-watch/swi-titiller", "version": "0.1.0"}
    }


def test_update_bumps_the_release_from_the_baseline(repo, capsys):
    write_json(
        repo / "info" / "version.json",
        {"release": "3.0.0", "release_name": "N", "components": components(swi_titiller="0.1.0")},
    )
    write_json(repo / ui.BASELINE_PATH, {"release": "3.0.0", "components": {"swi-titiller": "0.1.0"}})
    ui.update_version_json({"swi-titiller": "0.2.0", "swi-elevationapi": "1.0.0"})
    data = read_json(repo / "info" / "version.json")
    assert data["release"] == "3.1.0"
    assert data["release_name"] == "N"
    assert set(data["components"]) == {"swi-titiller", "swi-elevationapi"}
    assert "release: 3.0.0 → 3.1.0" in capsys.readouterr().out


def test_write_baseline(repo):
    ui.write_baseline({"release": "3.0.1", "components": components(swi_titiller="0.2.0")})
    assert read_json(repo / ui.BASELINE_PATH) == {
        "release": "3.0.1",
        "components": {"swi-titiller": "0.2.0"},
    }


# --- command line ---------------------------------------------------------------------


def run_cli(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), *args])
    runpy.run_path(str(SCRIPT), run_name="__main__")


def test_cli_updates_version_json_from_the_stack(repo, monkeypatch):
    run_cli(monkeypatch)
    versions = read_json(repo / "info" / "version.json")["components"]
    assert {k: v["version"] for k, v in versions.items()} == {
        "swi-metobs-backend": "3.1.0",
        "swi-titiller": "latest",
    }


def test_cli_writes_the_baseline(repo, monkeypatch, capsys):
    write_json(repo / "info" / "version.json", {"release": "3.0.2", "components": components(a="1.0.0")})
    run_cli(monkeypatch, "--write-baseline")
    assert read_json(repo / ui.BASELINE_PATH) == {"release": "3.0.2", "components": {"a": "1.0.0"}}
    assert "Baseline written to info/.release-baseline.json." in capsys.readouterr().out
