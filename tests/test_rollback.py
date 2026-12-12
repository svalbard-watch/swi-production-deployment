"""scripts/rollback.py: roll back one service (prepare), release notes, staging realign."""

import datetime
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import rollback  # noqa: E402
from pr_commands import set_service_tag  # noqa: E402

TODAY = datetime.date(2026, 12, 12)
MAPPROXY = "ghcr.io/svalbard-watch/swi-mapproxy"
API = "ghcr.io/svalbard-watch/swi-metobs-backend"

STACK = f"""\
# SWI stack
services:
  redis:
    image: redis:8.12-alpine  # pinned on purpose
    deploy:
      labels:
        - "traefik.enable=false"
  titiler-cache:
    image: "nginx:1.31-alpine-slim"
  edge:
    image: nginx:1.31-alpine-slim
  mapproxy-server:
    image: {MAPPROXY}:trixie-p3.13-mp8.1.1-0.0.25
  met-public-api:
    image: {API}:3.6.3
  pinned:
    image: redis@sha256:abc
  no-image:
    deploy: {{}}
networks:
  public:
    driver: overlay
"""

CONFIG = f"""\
ignore: []
images:
  {MAPPROXY}:
    tag_pattern: '^trixie-p\\d+\\.\\d+-mp\\d+\\.\\d+\\.\\d+-(?P<version>\\d+\\.\\d+\\.\\d+)$'
"""

TAGS = {
    "library/nginx": ["1.29-alpine-slim", "1.31-alpine-slim", "1.27-alpine-slim", "latest"],
    "svalbard-watch/swi-mapproxy": ["trixie-p3.13-mp8.1.1-0.0.24", "trixie-p3.13-mp8.1.1-0.0.25"],
    "svalbard-watch/swi-metobs-backend": ["3.6.2", "3.6.3"],
    "library/redis": ["8.10-alpine", "8.12-alpine"],
}


def fake_tags(registry, path):
    return TAGS.get(path, [])


def version_json(release, **components):
    return {
        "release": release,
        "release_name": "Fox",
        "release_date": "2026-12-01",
        "prerelease_type": "beta",
        "components": {k: {"url": f"https://github.com/svalbard-watch/{k}", "version": v} for k, v in components.items()},
    }


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A checkout of main: stack.yml, info/version.json, the updater config."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "stack.yml").write_text(STACK, encoding="utf-8")
    (tmp_path / "info").mkdir()
    (tmp_path / "info/version.json").write_text(
        json.dumps(version_json("3.0.0", **{"swi-mapproxy": "trixie-p3.13-mp8.1.1-0.0.25", "swi-metobs-backend": "3.6.3"}))
    )
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/version-updater.yml").write_text(CONFIG)
    (tmp_path / ".github/image-holds.json").write_text("{}\n")
    return tmp_path


def plan(service="titiler-cache", version="1.29-alpine-slim", reason="502s on every tile", releases=None):
    return rollback.plan(service, version, reason, "LouisPauchet", TODAY, releases or {}, fake_tags)


# ---- set_service_tag -------------------------------------------------------------------


def test_set_service_tag_changes_only_that_service():
    text, old = set_service_tag(STACK, "titiler-cache", "1.29-alpine-slim")
    assert old == "nginx:1.31-alpine-slim"
    assert '    image: "nginx:1.29-alpine-slim"\n' in text  # quotes kept
    assert "  edge:\n    image: nginx:1.31-alpine-slim\n" in text  # same image, other service
    assert text.count("1.31-alpine-slim") == 1


def test_set_service_tag_keeps_comments_and_the_rest():
    text, old = set_service_tag(STACK, "redis", "8.10-alpine")
    assert old == "redis:8.12-alpine"
    assert "    image: redis:8.10-alpine  # pinned on purpose\n" in text
    assert text.replace("8.10-alpine", "8.12-alpine") == STACK


def test_set_service_tag_keeps_crlf():
    crlf = STACK.replace("\n", "\r\n")
    text, _ = set_service_tag(crlf, "met-public-api", "3.6.2")
    assert f"    image: {API}:3.6.2\r\n" in text


@pytest.mark.parametrize("service", ["nope", "pinned", "no-image", "public"])
def test_set_service_tag_without_a_plain_image_line(service):
    assert set_service_tag(STACK, service, "1") == (STACK, None)


# ---- tags and releases -----------------------------------------------------------------


def test_release_key_orders_qualifiers_before_the_release():
    names = ["2.0.10", "junk", "2.0.8", "2.0.9", "2.0.8-alpha1", "v2.0.7"]
    assert sorted(names, key=rollback.release_key) == ["junk", "v2.0.7", "2.0.8-alpha1", "2.0.8", "2.0.9", "2.0.10"]


def test_is_older():
    assert rollback.is_older("1.29-alpine-slim", "1.31-alpine-slim")
    assert not rollback.is_older("1.31-alpine-slim", "1.31-alpine-slim")
    assert not rollback.is_older("1.29-alpine", "1.31-alpine-slim")  # another variant
    assert not rollback.is_older("latest", "1.31-alpine-slim")
    pattern = r"^trixie-p\d+\.\d+-mp\d+\.\d+\.\d+-(?P<version>\d+\.\d+\.\d+)$"
    assert rollback.is_older("bookworm-p3.12-mp7.0.0-0.0.24", "trixie-p3.13-mp8.1.1-0.0.25", None) is False
    assert rollback.is_older("trixie-p3.12-mp7.0.0-0.0.24", "trixie-p3.13-mp8.1.1-0.0.25", pattern)
    assert not rollback.is_older("other", "trixie-p3.13-mp8.1.1-0.0.25", pattern)


def stack_with(**images):
    return "services:\n" + "".join(f"  {s}:\n    image: {i}\n" for s, i in images.items())


def test_default_version_walks_back_to_the_last_older_tag():
    releases = {
        "3.0.2": stack_with(**{"titiler-cache": "nginx:1.31-alpine-slim"}),  # same as prod
        "3.0.1": stack_with(other="nginx:1.20-alpine-slim"),  # service missing
        "3.0.0": stack_with(**{"titiler-cache": "caddy:1.0"}),  # another image
        "3.0.0-beta1": "services: [",  # not YAML
        "2.0.9": stack_with(**{"titiler-cache": "nginx:1.29-alpine-slim"}),
        "2.0.8": stack_with(**{"titiler-cache": "nginx:1.27-alpine-slim"}),
    }
    assert rollback.default_version("titiler-cache", "nginx", "1.31-alpine-slim", releases) == "1.29-alpine-slim"


def test_default_version_none_when_nothing_older():
    releases = {"2.0.9": stack_with(**{"titiler-cache": "nginx@sha256:abc"})}
    assert rollback.default_version("titiler-cache", "nginx", "1.31-alpine-slim", releases) is None


def test_read_releases(tmp_path):
    (tmp_path / "2.0.9.yml").write_text("a")
    (tmp_path / "note.txt").write_text("b")
    assert rollback.read_releases(tmp_path) == {"2.0.9": "a"}
    assert rollback.read_releases(tmp_path / "missing") == {}
    assert rollback.read_releases("") == {}


# ---- plan ------------------------------------------------------------------------------


def test_plan(repo):
    result = plan()
    assert result["entry"] == {
        "service": "titiler-cache",
        "image": "nginx",
        "repository": "nginx",
        "from": "1.31-alpine-slim",
        "to": "1.29-alpine-slim",
        "release": "3.0.1",
        "date": "2026-12-12",
        "reason": "502s on every tile",
        "actor": "LouisPauchet",
    }
    assert result["branch"] == "rollback/titiler-cache-1.29-alpine-slim"
    assert result["title"] == "Rollback titiler-cache to 1.29-alpine-slim (3.0.1)"
    assert '+    image: "nginx:1.29-alpine-slim"' in result["diff"]
    assert result["notes"] == [
        "Also uses this image and keeps its tag: `edge`. "
        "info/version.json keeps one version per image, so it may still show the other tag."
    ]
    assert (repo / "stack.yml").read_text() == STACK  # nothing written


def test_plan_default_version_and_pattern(repo):
    releases = {"2.0.9": stack_with(**{"mapproxy-server": f"{MAPPROXY}:trixie-p3.13-mp8.1.1-0.0.24"})}
    result = plan("mapproxy-server", "", releases=releases)
    assert result["entry"]["to"] == "trixie-p3.13-mp8.1.1-0.0.24"
    assert result["entry"]["image"] == "swi-mapproxy"
    assert result["notes"] == []


def test_plan_notes_a_hold(repo):
    (repo / ".github/image-holds.json").write_text(json.dumps({API: {"tag": "3.6.3", "reason": "schema change"}}))
    result = plan("met-public-api", "3.6.2")
    assert result["notes"] == [
        "`swi-metobs-backend` is held at `3.6.3` on the staging side (schema change). "
        "The hold is not changed by this rollback."
    ]


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"reason": "  "}, "Give a reason"),
        ({"service": "nope"}, "Unknown service `nope`. Services in the stack: `redis`, `titiler-cache`"),
        ({"service": "no-image"}, "`no-image` has no image in the stack."),
        ({"service": "pinned"}, "pinned by digest or has no tag"),
        ({"version": "bad tag!"}, "`bad tag!` is not an image tag."),
        ({"version": "1.31-alpine-slim"}, "is not older than production's `1.31-alpine-slim`"),
        ({"version": "1.33-alpine-slim"}, "is not older"),
        ({"version": "1.28-alpine-slim"}, "`nginx:1.28-alpine-slim` does not exist in the registry."),
        ({"version": ""}, "No release before this one ran an older `nginx` for `titiler-cache`"),
    ],
)
def test_plan_refusals(repo, kwargs, message):
    with pytest.raises(rollback.RollbackError) as error:
        plan(**kwargs)
    assert message in str(error.value)


def test_plan_needs_the_stack(repo):
    (repo / "stack.yml").unlink()
    with pytest.raises(rollback.RollbackError, match="2.0.9 compose.yml"):
        plan()


def test_plan_refuses_when_the_image_line_is_not_found(repo):
    # flow-style mapping: YAML sees the image, the line editor does not
    (repo / "stack.yml").write_text("services:\n  web: {image: 'nginx:1.31-alpine-slim'}\n")
    with pytest.raises(rollback.RollbackError, match="Could not find the image line of `web`"):
        plan("web")


# ---- apply and the PR body -------------------------------------------------------------


def test_apply_writes_the_rollback(repo):
    apply_once = plan("met-public-api", "3.6.2")
    rollback.apply(apply_once, TODAY)
    assert f"    image: {API}:3.6.2\n" in (repo / "stack.yml").read_text()
    data = json.loads((repo / "info/version.json").read_text())
    assert data["release"] == "3.0.1"
    assert data["release_date"] == "2026-12-12"
    assert data["prerelease_type"] is None
    assert data["components"]["swi-metobs-backend"]["version"] == "3.6.2"
    rollback.apply(plan(), TODAY)
    entries = json.loads((repo / "info/rollbacks.json").read_text())
    assert [e["service"] for e in entries] == ["met-public-api", "titiler-cache"]


def test_pr_body(repo):
    result = plan(reason="breaks @someone's tiles")
    body = rollback.pr_body(result)
    assert body.startswith("## ⏪ Rollback of `titiler-cache` in production\n")
    assert "polar-night-shift prepared this rollback for @LouisPauchet." in body
    assert "| `titiler-cache` | `nginx` | `1.31-alpine-slim` | `1.29-alpine-slim` |" in body
    assert "**Reason:** breaks `@someone`'s tiles" in body
    assert "releases **3.0.1** straight from `main`" in body
    assert "> Also uses this image and keeps its tag: `edge`." in body
    assert "polar-night-shift</sub>" in body


def test_pr_body_without_notes(repo):
    assert "\n> " not in rollback.pr_body(plan("met-public-api", "3.6.2"))


# ---- notes and realign -----------------------------------------------------------------


def test_release_notes():
    entries = [
        {"service": "a", "repository": "r", "from": "2", "to": "1", "release": "3.0.1", "reason": "old", "actor": "x", "date": "d"},
        {"service": "b", "repository": "nginx", "from": "1.31", "to": "1.29", "release": "3.0.1", "reason": "502s", "actor": "y", "date": "2026-12-12"},
    ]
    assert rollback.release_notes(entries, "3.0.1") == "Rollback of b (nginx) 1.31 -> 1.29: 502s (by y, 2026-12-12)."
    assert rollback.release_notes(entries, "3.0.2") is None


@pytest.fixture
def staging(repo):
    """A checkout of the active staging branch, cut after 3.0.0."""
    data = version_json("3.0.1", **{"swi-mapproxy": "trixie-p3.13-mp8.1.1-0.0.25", "swi-metobs-backend": "3.6.3"})
    (repo / "info/version.json").write_text(json.dumps(data))
    baseline = {"release": "3.0.0", "components": {"swi-mapproxy": "trixie-p3.13-mp8.1.1-0.0.25", "swi-metobs-backend": "3.6.3"}}
    (repo / "info/.release-baseline.json").write_text(json.dumps(baseline))
    return repo


def test_realign_moves_the_cycle_after_the_rollback(staging):
    assert rollback.realign("3.0.1") == "staging/3.0.2"
    assert json.loads((staging / "info/.release-baseline.json").read_text())["release"] == "3.0.1"
    assert json.loads((staging / "info/version.json").read_text())["release"] == "3.0.2"


def test_realign_keeps_a_bigger_bump(staging):
    (staging / "stack.yml").write_text(STACK.replace(":3.6.3", ":3.7.0"))
    assert rollback.realign("3.0.1") == "staging/3.0.2"
    assert json.loads((staging / "info/version.json").read_text())["release"] == "3.1.0"


def test_realign_without_a_baseline(staging):
    (staging / "info/.release-baseline.json").unlink()
    rollback.realign("3.0.1")
    baseline = json.loads((staging / "info/.release-baseline.json").read_text())
    assert baseline["release"] == "3.0.1"
    assert baseline["components"]["swi-metobs-backend"] == "3.6.3"


def test_realign_needs_version_json(staging):
    (staging / "info/version.json").unlink()
    with pytest.raises(rollback.RollbackError, match="No info/version.json"):
        rollback.realign("3.0.1")


# ---- command line ----------------------------------------------------------------------


def run(*argv):
    return rollback.main(list(argv), list_tags=fake_tags)


PREPARE = ["prepare", "--service", "titiler-cache", "--reason", "502s", "--actor", "LouisPauchet", "--today", "2026-12-12"]


def test_cli_prepare_dry_run(repo, capsys):
    out_file, body_file = repo / "out.txt", repo / "body.md"
    code = run(*PREPARE, "--version", "1.29-alpine-slim", "--dry-run", "--github-output", str(out_file), "--body-file", str(body_file))
    assert code == 0
    out = capsys.readouterr().out
    assert out.startswith("Dry run: nothing written.\n\n--- stack.yml\n+++ stack.yml\n")
    assert "## ⏪ Rollback of `titiler-cache`" in out
    assert out_file.read_text() == (
        "branch=rollback/titiler-cache-1.29-alpine-slim\nrelease=3.0.1\n"
        "title=Rollback titiler-cache to 1.29-alpine-slim (3.0.1)\n"
    )
    assert body_file.read_text(encoding="utf-8").startswith("## ⏪ Rollback")
    assert (repo / "stack.yml").read_text() == STACK
    assert not (repo / "info/rollbacks.json").exists()


def test_cli_prepare_writes(repo, capsys):
    releases = repo / "releases"
    releases.mkdir()
    (releases / "2.0.9.yml").write_text(stack_with(**{"titiler-cache": "nginx:1.29-alpine-slim"}))
    assert run(*PREPARE, "--releases-dir", str(releases)) == 0
    assert not capsys.readouterr().out.startswith("Dry run")
    assert '"nginx:1.29-alpine-slim"' in (repo / "stack.yml").read_text()
    assert json.loads((repo / "info/rollbacks.json").read_text())[0]["to"] == "1.29-alpine-slim"


def test_cli_prepare_refused(repo, capsys):
    assert run(*PREPARE) == 3
    assert capsys.readouterr().out.startswith("Refused: No release before this one")


def test_cli_notes(repo, capsys):
    rollback.write_rollbacks([{"service": "b", "repository": "nginx", "from": "1", "to": "0", "release": "3.0.1", "reason": "r", "actor": "y", "date": "d"}])
    assert run("notes", "--version", "3.0.1") == 0
    assert capsys.readouterr().out == "Rollback of b (nginx) 1 -> 0: r (by y, d).\n"
    assert run("notes", "--version", "9.9.9") == 3
    assert "No rollback recorded for release 9.9.9" in capsys.readouterr().out


def test_cli_realign(staging, capsys):
    out_file = staging / "out.txt"
    assert run("realign", "--rollback-release", "3.0.1", "--github-output", str(out_file)) == 0
    assert capsys.readouterr().out.endswith("staging/3.0.2\n")
    assert out_file.read_text() == "branch=staging/3.0.2\n"


# ---- merge-check -----------------------------------------------------------------------

BOT = "polar-night-shift[bot]"
SHA = "abc123"


def pr_json(**changes):
    pr = {
        "state": "open",
        "draft": False,
        "user": {"login": BOT},
        "labels": [{"name": "rollback"}],
        "head": {"ref": "rollback/titiler-cache-1.29-alpine-slim", "sha": SHA, "repo": {"full_name": "svalbard-watch/d"}},
        "base": {"ref": "main", "repo": {"full_name": "svalbard-watch/d"}},
    }
    pr.update(changes)
    return pr


def review(login, state, commit=SHA):
    return {"user": {"login": login}, "state": state, "commit_id": commit}


GREEN = [{"name": n, "bucket": "pass"} for n in rollback.REQUIRED_CHECKS] + [{"name": "merge", "bucket": "pending"}]
MAINTAINERS = {"ana": "maintain", "bo": "admin", "cy": "write"}


def problems(pr=None, reviews=None, checks=None):
    return rollback.merge_problems(
        pr or pr_json(), [review("ana", "APPROVED")] if reviews is None else reviews, MAINTAINERS,
        GREEN if checks is None else checks, BOT,
    )


def test_merge_ready():
    assert problems() == []
    assert problems(reviews=[review("cy", "APPROVED"), review("bo", "COMMENTED"), review("bo", "APPROVED")]) == []


def test_merge_not_a_rollback():
    assert problems(pr_json(head={"ref": "staging/3.0.1"})) == ["not a rollback/* branch"]
    fork = pr_json(head={"ref": "rollback/x-1", "sha": SHA, "repo": {"full_name": "someone/d"}})
    assert problems(fork) == ["the branch is not in this repository"]


def test_merge_pr_shape():
    pr = pr_json(state="closed", user={"login": "cy"}, labels=[], base={"ref": "pre-prod", "repo": {"full_name": "svalbard-watch/d"}})
    assert problems(pr) == [
        "the PR is not open and ready for review",
        "the PR does not target main",
        f"the PR was not opened by {BOT}",
        "the PR has no `rollback` label",
    ]
    assert problems(pr_json(draft=True)) == ["the PR is not open and ready for review"]


@pytest.mark.parametrize(
    "reviews",
    [
        [],
        [review("cy", "APPROVED")],  # write access is not enough
        [review("ana", "APPROVED", commit="old")],  # approved an earlier commit
        [review("ana", "APPROVED"), review("ana", "DISMISSED")],
    ],
)
def test_merge_needs_a_maintainer_approval(reviews):
    assert problems(reviews=reviews) == ["no approval on the latest commit from a maintainer"]


def test_merge_blocked_by_requested_changes():
    assert problems(reviews=[review("ana", "APPROVED"), review("cy", "CHANGES_REQUESTED")]) == ["changes were requested"]
    assert problems(reviews=[review("cy", "CHANGES_REQUESTED"), review("cy", "APPROVED"), review("ana", "APPROVED")]) == []


def test_merge_needs_green_checks():
    checks = [
        {"name": "smoke-test", "bucket": "pending"},
        {"name": "run-script", "bucket": "fail"},
        {"name": "run-script", "bucket": "pass"},  # an older run
        {"name": "CodeQL", "bucket": "cancel"},
    ]
    assert problems(checks=checks) == [
        "`smoke-test` has not passed",
        "`Image security gate` has not passed",
        "failed checks: `CodeQL`, `run-script`",
    ]


def test_cli_merge_check(tmp_path, capsys):
    files = []
    for name, data in (("pr", pr_json()), ("reviews", []), ("perms", MAINTAINERS), ("checks", GREEN)):
        files.append(tmp_path / f"{name}.json")
        files[-1].write_text(json.dumps(data))
    out_file = tmp_path / "out.txt"
    assert run("merge-check", *map(str, files), "--author", BOT, "--github-output", str(out_file)) == 0
    assert capsys.readouterr().out == "Not merged yet: no approval on the latest commit from a maintainer.\n"
    assert out_file.read_text() == "ready=false\n"
    files[1].write_text(json.dumps([review("bo", "APPROVED")]))
    assert run("merge-check", *map(str, files), "--author", BOT, "--github-output", str(out_file)) == 0
    assert capsys.readouterr().out == "ready\n"
    assert out_file.read_text() == "ready=false\nready=true\n"
