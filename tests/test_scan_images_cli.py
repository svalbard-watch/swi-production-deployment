"""scan_images.py: the subcommands the scan workflow calls, the aggregate verdict over
report files, and the comment details not covered by test_image_gate.py."""

import datetime
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import scan_images as si  # noqa: E402

TODAY = datetime.date.today()
LATER = (TODAY + datetime.timedelta(days=30)).isoformat()


def report(*ids, severity="HIGH"):
    return {
        "Results": [
            {"Vulnerabilities": None},
            {
                "Vulnerabilities": [
                    {
                        "VulnerabilityID": vuln_id,
                        "Severity": severity,
                        "PkgName": "libc",
                        "InstalledVersion": "1",
                        "FixedVersion": "2",
                    }
                    for vuln_id in ids
                ]
            },
        ]
    }


def test_summary_caps_the_table():
    ids = [f"CVE-{i:03d}" for i in range(si.MAX_ROWS + 3)]
    text, count = si.summarize(report(*ids))
    assert count == si.MAX_ROWS + 3
    assert text.count("| HIGH |") == si.MAX_ROWS
    assert text.endswith("... and 3 more.\n")


def test_collect_findings_fills_missing_fields():
    assert si.collect_findings({"Results": [{"Vulnerabilities": [{}]}]}) == [("?", "?", "?", "?", "-")]


@pytest.mark.parametrize(
    "image, url",
    [
        ("ghcr.io/svalbard-watch/swi-titiller:0.1", "https://github.com/svalbard-watch/swi-titiller"),
        ("nginx:1.31-alpine", "https://hub.docker.com/_/nginx"),
        ("grafana/loki:3", "https://hub.docker.com/r/grafana/loki"),
        ("quay.io/prometheus/node-exporter:1", ""),
    ],
)
def test_source_url(image, url):
    assert si.source_url(image) == url


@pytest.mark.parametrize("body", ["<!-- swi-acks: !!!! -->", "<!-- swi-acks: bm90IGpzb24= -->", None])
def test_unreadable_or_missing_acks_are_empty(body):
    assert si.decode_acks(body) == []


def entry(name, mode="enforce", note="", image=None):
    return {"image": image or f"ghcr.io/o/{name}:1", "name": name, "mode": mode, "note": note}


def test_comment_for_a_missing_report_only():
    verdict, images = si.evaluate([entry("a")], {}, [], TODAY)
    comment = si.render_comment(verdict, images, [], TODAY, run_url="https://run/1")
    assert "## ❌ Image security gate: failed" in comment
    assert "\nno scan report for `a`.\n" in comment
    assert "unacknowledged" not in comment
    assert "[Scan run](https://run/1)" in comment


def test_comment_details_note_link_and_row_cap():
    many = [f"CVE-{i:03d}" for i in range(si.MAX_ROWS + 1)]
    entries = [
        entry("big", image="quay.io/x/big:1"),  # no known source page
        entry("quiet", mode="report", note="exception until 2027-01-01: vendor fix pending"),
        entry("clean"),
    ]
    reports = {"big": report(*many, severity="CRITICAL"), "quiet": report(), "clean": report()}
    verdict, images = si.evaluate(entries, reports, [], TODAY)

    comment = si.render_comment(verdict, images, [], TODAY)

    assert verdict == "fail"
    assert "Image `quay.io/x/big:1`, source:" not in comment
    assert f"**{si.MAX_ROWS + 1}** unacknowledged fixable HIGH/CRITICAL finding(s)." in comment
    assert "\n... and 1 more.\n" in comment
    assert "> exception until 2027-01-01: vendor fix pending" in comment
    assert "<b>quiet</b>: 0 open finding(s)" in comment
    assert "<b>clean</b>" not in comment
    assert "Scan run" not in comment


def test_aggregate_reads_the_report_files(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps(report("CVE-1")))
    matrix = {"include": [entry("a"), entry("b")]}
    acks = [{"image": "a", "vuln": "all", "reason": "r", "until": LATER, "by": "alice"}]

    verdict, markdown = si.aggregate(matrix, str(tmp_path), acks, TODAY)

    assert verdict == "fail"  # b has no report
    assert "| `a` | ☑️ acknowledged |" in markdown
    assert "| `b` | ⚠️ no report |" in markdown


# --- command line ---------------------------------------------------------------------


def run(*args):
    return si.main(["scan_images.py", *map(str, args)])


def test_cli_matrix(tmp_path, capsys):
    compose = tmp_path / "stack.yml"
    compose.write_text("services:\n  a:\n    image: redis:7.4\n  b:\n    image: ghcr.io/o/app:1\n")
    exceptions = tmp_path / "exceptions.json"
    exceptions.write_text(json.dumps([{"image": "redis", "reason": "r", "expires": LATER}]))
    assert run("matrix", compose, exceptions) == 0
    matrix = json.loads(capsys.readouterr().out)
    assert [(e["name"], e["mode"]) for e in matrix["include"]] == [("redis", "report"), ("app", "enforce")]


def test_cli_summary(tmp_path, capsys):
    path = tmp_path / "r.json"
    path.write_text(json.dumps(report("CVE-1")))
    assert run("summary", path) == 0
    assert capsys.readouterr().out.endswith("findings=1\n")


def test_cli_acks_round_trip(tmp_path, capsys):
    comment = tmp_path / "comment.md"
    acks = tmp_path / "acks.json"
    stored = [{"image": "a", "vuln": "CVE-1", "reason": "r", "until": LATER, "by": "bob"}]
    acks.write_text(json.dumps(stored))

    assert run("acks", comment) == 0  # no comment yet
    assert json.loads(capsys.readouterr().out) == []
    assert run("set-acks", comment, acks) == 0
    assert comment.read_text(encoding="utf-8").startswith(si.GATE_MARKER)
    assert run("set-acks", comment, acks) == 0  # replaces the marker, keeps one
    assert comment.read_text(encoding="utf-8").count("swi-acks") == 1
    assert run("acks", comment) == 0
    assert json.loads(capsys.readouterr().out) == stored


def test_cli_aggregate(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("RUN_URL", "https://run/9")
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "a.json").write_text(json.dumps(report()))
    (tmp_path / "matrix.json").write_text(json.dumps({"include": [entry("a")]}))
    (tmp_path / "acks.json").write_text("[]")
    out = tmp_path / "comment.md"
    assert run("aggregate", tmp_path / "matrix.json", tmp_path / "reports", tmp_path / "acks.json", out) == 0
    assert capsys.readouterr().out == "verdict=pass\n"
    assert "[Scan run](https://run/9)" in out.read_text(encoding="utf-8")


def test_cli_usage(capsys):
    assert run("nope") == 2
    assert "Two subcommands" in capsys.readouterr().err
