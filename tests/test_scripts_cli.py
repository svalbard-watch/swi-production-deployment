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


# --- promotion_summary: rolled back in production -------------------------------------

MAPPROXY = "ghcr.io/svalbard-watch/swi-mapproxy"
PATTERNS = {MAPPROXY: {"tag_pattern": r"^trixie-p\d+\.\d+-mp\d+\.\d+\.\d+-(?P<version>\d+\.\d+\.\d+)$"}}


def stack(**images):
    return "services:\n" + "".join(f"  {s}:\n    image: {i}\n" for s, i in images.items())


def entry(service="titiler-cache", repository="nginx", frm="1.31-alpine-slim", to="1.29-alpine-slim", **more):
    """A rollback event of one service, as scripts/rollback.py records it."""
    change = {"service": service, "image": repository.rsplit("/", 1)[-1], "repository": repository, "from": frm, "to": to}
    return dict(
        {"release": "3.0.1", "date": "2026-12-12", "reason": "502s | @someone", "actor": "x", "deployment": None, "services": [change]},
        **more,
    )


PROD = stack(**{"titiler-cache": "nginx:1.29-alpine-slim", "mapproxy-server": f"{MAPPROXY}:trixie-p3.13-mp8.1.1-0.0.24"})


def test_rollback_warning_while_prod_is_still_back():
    head = stack(**{"titiler-cache": "nginx:1.31-alpine-slim", "edge": "nginx:1.29-alpine-slim"})
    rows = promotion_summary.rollback.rollback_warnings([entry()], PROD, head, PATTERNS)
    assert [(r["service"], r["head"], r["shared"]) for r in rows] == [("titiler-cache", "1.31-alpine-slim", ["edge"])]
    newer = stack(**{"titiler-cache": "nginx:1.33-alpine-slim"})
    assert promotion_summary.rollback.rollback_warnings([entry()], PROD, newer, PATTERNS)[0]["head"] == "1.33-alpine-slim"


@pytest.mark.parametrize(
    "prod, head",
    [
        (PROD, stack(**{"titiler-cache": "nginx:1.30-alpine-slim"})),  # still below the bad version
        (PROD, stack(**{"titiler-cache": "nginx:1.29-alpine-slim"})),  # unchanged
        (stack(**{"titiler-cache": "nginx:1.31-alpine-slim"}), stack(**{"titiler-cache": "nginx:1.31-alpine-slim"})),  # prod past it
        (PROD, stack(**{"titiler-cache": "caddy:2.0"})),  # another image now
        (PROD, stack(other="nginx:1.31-alpine-slim")),  # service gone
        (stack(other="nginx:1.29-alpine-slim"), stack(**{"titiler-cache": "nginx:1.31-alpine-slim"})),  # not in prod
        (PROD, stack(**{"titiler-cache": "nginx@sha256:abc"})),  # digest
    ],
)
def test_no_rollback_warning(prod, head):
    assert promotion_summary.rollback.rollback_warnings([entry()], prod, head, PATTERNS) == []


def test_no_rollback_warning_for_a_service_the_rollback_added():
    head = stack(**{"titiler-cache": "nginx:1.31-alpine-slim"})
    assert promotion_summary.rollback.rollback_warnings([entry(frm=None)], PROD, head, {}) == []


def test_full_deployment_warning(files, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    whole = entry(services=[], deployment={"from": "3.0.0", "to": "2.9.0"})
    (tmp_path / "rollbacks.json").write_text(json.dumps([whole]))
    (tmp_path / "prod.json").write_text(json.dumps(version("3.0.1")))
    (tmp_path / "prod.yml").write_text(PROD)
    (tmp_path / "head.yml").write_text(PROD + "    deploy: {replicas: 2}\n")
    flags = ["--rollbacks", "rollbacks.json", "--prod-version", "prod.json", "--prod-stack", "prod.yml", "--head-stack"]
    assert promotion_summary.main(["p", str(files["base"]), str(files["head"]), *flags, "head.yml"]) == 0
    out = capsys.readouterr().out
    assert "The **full deployment** was rolled back from 3.0.0 to 2.9.0 in 3.0.1 (2026-12-12): 502s \\| `@someone`" in out
    assert "| Service | Image |" not in out
    assert promotion_summary.main(["p", str(files["base"]), str(files["head"]), *flags, "prod.yml"]) == 0
    assert "Rolled back" not in capsys.readouterr().out  # the PR leaves stack.yml as production runs it


def test_rollback_warning_uses_the_tag_pattern_and_the_latest_entry():
    old = entry("mapproxy-server", MAPPROXY, "trixie-p3.13-mp8.1.1-0.0.20", "trixie-p3.13-mp8.1.1-0.0.19")
    new = entry("mapproxy-server", MAPPROXY, "trixie-p3.13-mp8.1.1-0.0.25", "trixie-p3.13-mp8.1.1-0.0.24")
    head = stack(**{"mapproxy-server": f"{MAPPROXY}:trixie-p3.14-mp8.2.0-0.0.26"})
    rows = promotion_summary.rollback.rollback_warnings([old, new], PROD, head, PATTERNS)
    assert [r["from"] for r in rows] == ["trixie-p3.13-mp8.1.1-0.0.25"]
    assert promotion_summary.rollback.rollback_warnings([new], PROD, head, {}) == []  # shapes differ without the pattern


def test_summary_shows_the_warning_first():
    head = stack(**{"titiler-cache": "nginx:1.31-alpine-slim", "edge": "nginx:1.31-alpine-slim"})
    rows = promotion_summary.rollback.rollback_warnings([entry()], PROD, head, {})
    out = promotion_summary.build_summary(version("3.0.1", a="1"), version("3.0.2", a="2"), warnings=rows)
    assert out.index("### ⚠ Rolled back in production") < out.index("### On the sledge")
    assert (
        "| `titiler-cache` | `nginx` | `1.31-alpine-slim` | `1.31-alpine-slim` -> `1.29-alpine-slim` in 3.0.1 (2026-12-12) "
        "| 502s \\| `@someone` |"
    ) in out
    assert "- To keep `titiler-cache` back: `/hold nginx 1.29-alpine-slim <reason>`. `/hold` pins the image for every service, also `edge`." in out
    single = promotion_summary.warning_lines([dict(rows[0], shared=[])])
    assert "- To keep `titiler-cache` back: `/hold nginx 1.29-alpine-slim <reason>`." in single


def test_summary_cli_with_rollbacks(files, tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no .github/version-updater.yml: default tag rules
    (tmp_path / "rollbacks.json").write_text(json.dumps([entry()]))
    (tmp_path / "prod.yml").write_text(PROD)
    (tmp_path / "head.yml").write_text(stack(**{"titiler-cache": "nginx:1.31-alpine-slim"}))
    (tmp_path / "prod.json").write_text(json.dumps(version("3.0.1")))
    flags = ["--rollbacks", str(tmp_path / "rollbacks.json"), "--prod-version", str(tmp_path / "prod.json"), "--prod-stack", str(tmp_path / "prod.yml"), "--head-stack", str(tmp_path / "head.yml")]
    assert promotion_summary.main(["p", "--production", str(files["base"]), str(files["head"]), *flags]) == 0
    out = capsys.readouterr().out
    assert "### ⚠ Rolled back in production" in out
    assert "`pre-prod` is frozen at this stage" in out
    # without all four files: no warning, the same text as before
    assert promotion_summary.main(["p", str(files["base"]), str(files["head"]), *flags[:2]]) == 0
    partial = capsys.readouterr().out
    assert promotion_summary.main(["p", str(files["base"]), str(files["head"])]) == 0
    assert partial == capsys.readouterr().out
    assert "Rolled back" not in partial


def test_summary_cli_flag_without_a_value(files, capsys):
    assert promotion_summary.main(["p", str(files["base"]), str(files["head"]), "--rollbacks"]) == 2
    assert "Usage: promotion_summary.py" in capsys.readouterr().err
