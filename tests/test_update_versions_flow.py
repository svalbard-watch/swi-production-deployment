"""update_versions.py end to end: image discovery, the registry and GitHub clients
(urllib replaced), release notes, the compose edit and main(). No network."""

import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import update_versions as uv  # noqa: E402

COMPOSE = """\
services:
  api:
    image: "ghcr.io/svalbard-watch/swi-metobs-backend:3.0.6"  # pinned by the updater
  redis:
    image: redis:7.4-alpine
  proxy:
    image: traefik@sha256:abc
  worker: {}
"""


# --- image references ---------------------------------------------------------------


@pytest.mark.parametrize(
    "image, expected",
    [
        ("redis:7.4-alpine", ("registry-1.docker.io", "library/redis", "redis", "7.4-alpine")),
        ("grafana/loki:3.0.0", ("registry-1.docker.io", "grafana/loki", "grafana/loki", "3.0.0")),
        (
            "ghcr.io/svalbard-watch/swi-titiller:0.1.2",
            ("ghcr.io", "svalbard-watch/swi-titiller", "ghcr.io/svalbard-watch/swi-titiller", "0.1.2"),
        ),
        ("localhost/app:1.0", ("localhost", "app", "localhost/app", "1.0")),
        ("localhost:5000/app", None),  # the ':' is the registry port: no tag
        ("redis", None),
        ("redis@sha256:abc", None),
    ],
)
def test_split_image(image, expected):
    assert uv.split_image(image) == expected


def test_pick_latest_needs_a_recognisable_current_tag():
    assert uv.pick_latest("latest", ["1.0.0", "2.0.0"]) is None


def test_is_internal():
    assert uv.is_internal("ghcr.io/svalbard-watch/swi-titiller")
    assert not uv.is_internal("ghcr.io/other/swi-titiller")


def test_find_images_reads_compose_and_stack_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "stack.yml").write_text(COMPOSE)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "compose.yml").write_text("services:\n  a:\n    image: redis:7.4-alpine\n")
    (tmp_path / "compose.broken.yml").write_text("services: [unclosed\n")  # skipped
    (tmp_path / "compose.override.yml").write_text("")  # empty file
    (tmp_path / "other.yml").write_text(COMPOSE)  # not a compose/stack file name

    assert uv.find_images() == [
        ("stack.yml", "ghcr.io/svalbard-watch/swi-metobs-backend:3.0.6"),
        ("stack.yml", "redis:7.4-alpine"),
        ("stack.yml", "traefik@sha256:abc"),
        (str(Path("sub/compose.yml")), "redis:7.4-alpine"),
    ]


# --- registry and GitHub clients ----------------------------------------------------


class FakeResponse(io.BytesIO):
    def __init__(self, data, headers=None):
        super().__init__(json.dumps(data).encode())
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(url, code, headers=None):
    return urllib.error.HTTPError(url, code, "error", headers or {}, None)


@pytest.fixture
def web(monkeypatch):
    """urlopen replaced by a queue of answers; every request is recorded."""
    answers, requests = [], []

    def urlopen(req, timeout):
        requests.append(req)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(uv.urllib.request, "urlopen", urlopen)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return answers, requests


def test_get_sends_the_user_agent(web):
    answers, requests = web
    answers.append(FakeResponse({"ok": 1}, {"X": "y"}))
    assert uv._get("https://example.org/x", {"Accept": "a"}) == ({"ok": 1}, {"X": "y"})
    assert requests[0].get_header("User-agent") == uv.USER_AGENT
    assert requests[0].get_header("Accept") == "a"


CHALLENGE = 'Bearer realm="https://ghcr.io/token",service="ghcr.io",scope="repository:o/r:pull"'


def test_list_tags_follows_the_auth_challenge_and_pagination(web):
    answers, requests = web
    answers += [
        http_error("u", 401, {"WWW-Authenticate": CHALLENGE}),
        FakeResponse({"token": "T"}),
        FakeResponse({"tags": ["1.0.0"]}, {"Link": '</v2/o/r/tags/list?last=1.0.0&n=1000>; rel="next"'}),
        FakeResponse({"tags": None}),
    ]
    assert uv.list_tags("ghcr.io", "o/r") == ["1.0.0"]
    assert requests[1].full_url == "https://ghcr.io/token?service=ghcr.io&scope=repository%3Ao%2Fr%3Apull"
    assert requests[1].get_header("Authorization") is None  # anonymous without GITHUB_TOKEN
    assert requests[2].get_header("Authorization") == "Bearer T"
    assert requests[3].full_url == "https://ghcr.io/v2/o/r/tags/list?last=1.0.0&n=1000"


def test_token_uses_github_token_for_ghcr_only(web, monkeypatch):
    answers, requests = web
    monkeypatch.setenv("GITHUB_TOKEN", "gh")
    answers += [FakeResponse({"access_token": "A"}), FakeResponse({"token": "B"})]
    assert uv._bearer_token(CHALLENGE) == "A"
    assert requests[0].get_header("Authorization") == "Basic Z2l0aHViLWFjdGlvbnM6Z2g="
    assert uv._bearer_token('Bearer realm="https://auth.docker.io/token",service="x"') == "B"
    assert requests[1].get_header("Authorization") is None


@pytest.mark.parametrize("second", [401, 404])
def test_list_tags_gives_up_after_one_challenge_or_on_other_errors(web, second):
    answers, _ = web
    if second == 401:
        answers += [
            http_error("u", 401, {"WWW-Authenticate": CHALLENGE}),
            FakeResponse({"token": "T"}),
            http_error("u", 401),
        ]
    else:
        answers.append(http_error("u", 404))
    with pytest.raises(urllib.error.HTTPError):
        uv.list_tags("ghcr.io", "o/r")


def test_github_releases_pages_until_a_short_page(web, monkeypatch):
    answers, requests = web
    monkeypatch.setenv("GITHUB_TOKEN", "gh")
    answers += [FakeResponse([{"n": i} for i in range(100)]), FakeResponse([{"n": 100}])]
    assert len(uv.github_releases("redis/redis")) == 101
    assert requests[1].full_url.endswith("per_page=100&page=2")
    assert requests[0].get_header("Authorization") == "Bearer gh"


def test_github_releases_stops_after_three_pages(web):
    answers, requests = web
    answers += [FakeResponse([{}] * 100) for _ in range(3)]
    assert len(uv.github_releases("o/r")) == 300
    assert len(requests) == 3


# --- release notes ------------------------------------------------------------------


def release(tag, body="", draft=False, prerelease=False):
    return {
        "tag_name": tag,
        "body": body,
        "draft": draft,
        "prerelease": prerelease,
        "html_url": f"https://github.com/o/r/releases/tag/{tag}",
        "published_at": "2026-11-01T10:00:00Z",
    }


def test_releases_between_skips_drafts_prereleases_and_suffixes():
    releases = [
        release("v7.6.1"),
        release("v7.6.0"),
        release("v7.5.0", draft=True),
        release("v7.5.1", prerelease=True),
        release("v7.6.2-rc1"),
        release("v7.4.9"),  # still the pinned 7.4 line
        release("nightly"),
    ]
    picked = uv.releases_between(releases, (7, 4), (7, 6))
    assert [r["tag_name"] for r in picked] == ["v7.6.1", "v7.6.0"]


@pytest.mark.parametrize(
    "mode, expected",
    [
        ("code", "thanks `@alice` and `@org/team`, mail bob@example.org"),
        ("plain", "thanks alice and org/team, mail bob@example.org"),
        ("zwsp", "thanks @\u200balice and @\u200borg/team, mail bob@example.org"),
    ],
)
def test_neutralize_mentions(mode, expected):
    text = "thanks @alice and @org/team, mail bob@example.org"
    assert uv.neutralize_mentions(text, mode) == expected
    assert uv.neutralize_mentions("", mode) == ""


CHANGE = {"name": "redis", "old": "7.4-alpine", "new": "7.6-alpine", "kind": "external"}


def test_notes_for_internal_images_link_the_release():
    change = {**CHANGE, "kind": "internal", "notes_url": "https://x/rel"}
    assert uv.render_notes(change, {}).endswith("Release notes: https://x/rel")


def test_notes_without_a_notes_repo():
    assert "No `release_notes_repo` configured" in uv.render_notes(CHANGE, {})
    assert "Update type" not in uv.render_notes(CHANGE, {})


def test_notes_state_the_update_type():
    notes = uv.render_notes({**CHANGE, "update_type": "major"}, {})
    assert "\n\nUpdate type: **major**\n\n" in notes


def test_notes_when_github_fails(monkeypatch):
    def fail(repo):
        raise OSError("timed out")

    monkeypatch.setattr(uv, "github_releases", fail)
    notes = uv.render_notes(CHANGE, {"release_notes_repo": "redis/redis"})
    assert "_Could not fetch release notes from redis/redis: timed out_" in notes


def test_notes_without_matching_release(monkeypatch):
    monkeypatch.setattr(uv, "github_releases", lambda repo: [release("v7.4.1")])
    notes = uv.render_notes(CHANGE, {"release_notes_repo": "redis/redis"})
    assert "No matching releases found" in notes


def test_notes_list_releases_truncate_long_bodies_and_keep_credits(monkeypatch):
    long_body = "x" * (uv.MAX_NOTES_BODY + 100) + "\n## Contributors\n@alice"
    releases = [release(f"v7.6.{i}", body="fix by @bob") for i in range(uv.MAX_NOTES_RELEASES + 2)]
    releases[-1]["body"] = long_body  # the newest release is listed first
    releases[-2]["body"] = None
    monkeypatch.setattr(uv, "github_releases", lambda repo: releases)

    notes = uv.render_notes(CHANGE, {"release_notes_repo": "redis/redis"})

    assert notes.startswith("### `redis` `7.4-alpine` → `7.6-alpine`")
    assert notes.count("<details>") == uv.MAX_NOTES_RELEASES
    assert "_… truncated, see the release page._\n\n## Contributors\n`@alice`" in notes
    assert "_No release notes._" in notes
    assert "fix by `@bob`" in notes
    assert "Older releases in this range: [v7.6.1](" in notes


def test_long_body_without_credits_is_only_truncated(monkeypatch):
    releases = [release("v7.6.0", body="y" * (uv.MAX_NOTES_BODY + 10))]
    monkeypatch.setattr(uv, "github_releases", lambda repo: releases)
    notes = uv.render_notes(CHANGE, {"release_notes_repo": "redis/redis"})
    assert notes.rstrip().endswith("_… truncated, see the release page._\n\n</details>")


# --- applying a change --------------------------------------------------------------


def test_apply_change_keeps_quotes_comments_and_line_endings(tmp_path):
    stack = tmp_path / "stack.yml"
    stack.write_bytes(COMPOSE.replace("\n", "\r\n").encode())
    uv.apply_change(
        {
            "file": str(stack),
            "name": "ghcr.io/svalbard-watch/swi-metobs-backend",
            "old": "3.0.6",
            "new": "3.1.0",
        }
    )
    text = stack.read_bytes().decode()
    assert 'image: "ghcr.io/svalbard-watch/swi-metobs-backend:3.1.0"  # pinned by the updater\r\n' in text
    assert "image: redis:7.4-alpine\r\n" in text


def test_apply_change_refuses_when_the_line_is_gone(tmp_path):
    stack = tmp_path / "stack.yml"
    stack.write_text(COMPOSE)
    with pytest.raises(RuntimeError, match="could not find image line for redis:6.0"):
        uv.apply_change({"file": str(stack), "name": "redis", "old": "6.0", "new": "7.0"})


# --- config, check, summary, main ---------------------------------------------------


def test_load_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert uv.load_config() == {"ignore": [], "images": {}, "config_refs": {}, "holds": {}}
    (tmp_path / ".github").mkdir()
    (tmp_path / uv.CONFIG_PATH).write_text("ignore:\nimages:\n")
    assert uv.load_config() == {"ignore": [], "images": {}, "config_refs": {}, "holds": {}}
    (tmp_path / uv.CONFIG_PATH).write_text("ignore: [redis]\nimages:\n  traefik: {release_notes_repo: t/t}\n")
    assert uv.load_config() == {
        "ignore": ["redis"],
        "images": {"traefik": {"release_notes_repo": "t/t"}},
        "config_refs": {},
        "holds": {},
    }


def test_load_config_reads_the_holds_with_or_without_the_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".github").mkdir()
    held = {"redis": {"tag": "7.4-alpine", "reason": "cache bug", "by": "louis", "since": "2026-12-11"}}
    (tmp_path / uv.HOLDS_PATH).write_text(json.dumps(held))
    assert uv.load_config()["holds"] == held
    (tmp_path / uv.CONFIG_PATH).write_text("ignore: []\n")
    assert uv.load_config()["holds"] == held
    (tmp_path / uv.HOLDS_PATH).write_text("null")
    assert uv.load_config()["holds"] == {}


@pytest.mark.parametrize("actions, prefix", [("true", "::warning::"), (None, "WARNING: ")])
def test_warn(monkeypatch, capsys, actions, prefix):
    if actions:
        monkeypatch.setenv("GITHUB_ACTIONS", actions)
    else:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    uv.warn("careful")
    assert capsys.readouterr().err == f"{prefix}careful\n"


TAGS = {
    ("ghcr.io", "svalbard-watch/swi-metobs-backend"): ["3.0.6", "3.1.0", "latest"],
    ("registry-1.docker.io", "library/redis"): ["7.4-alpine", "7.6-alpine", "8.0"],
    ("registry-1.docker.io", "library/nginx"): ["1.27"],
}

IMAGES = [
    ("stack.yml", "ghcr.io/svalbard-watch/swi-metobs-backend:3.0.6"),
    ("stack.yml", "redis:7.4-alpine"),
    ("stack.yml", "traefik@sha256:abc"),
    ("stack.yml", "nginx:1.27"),
    ("stack.yml", "nginx:stable"),
    ("stack.yml", "ghcr.io/svalbard-watch/swi-gone:1.0.0"),
    ("stack.yml", "ghcr.io/svalbard-watch/swi-ignored:1.0.0"),
]


@pytest.fixture
def registry(monkeypatch):
    calls = []

    def list_tags(registry, repository):
        calls.append((registry, repository))
        if (registry, repository) not in TAGS:
            raise urllib.error.URLError("unknown image")
        return TAGS[(registry, repository)]

    monkeypatch.setattr(uv, "list_tags", list_tags)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return calls


CONFIG = {"ignore": ["ghcr.io/svalbard-watch/swi-ignored"], "images": {}}


def test_check_reports_every_image(registry):
    changes, rows = uv.check(IMAGES, CONFIG)

    assert [(c["name"], c["old"], c["new"], c["kind"]) for c in changes] == [
        ("ghcr.io/svalbard-watch/swi-metobs-backend", "3.0.6", "3.1.0", "internal"),
        ("redis", "7.4-alpine", "7.6-alpine", "external"),
    ]
    assert changes[0]["notes_url"] == (
        "https://github.com/svalbard-watch/swi-metobs-backend/releases/tag/3.1.0"
    )
    assert changes[1]["notes_url"] is None
    assert [c["update_type"] for c in changes] == ["minor", "minor"]
    assert [r[3] for r in rows] == [
        "→ 3.1.0 (minor, commit)",
        "→ 7.6-alpine (minor, PR)",
        "skipped: no plain tag",
        "up to date",
        "skipped: unrecognised tag",
        "error listing tags",
        "ignored (config)",
    ]
    assert registry.count(("registry-1.docker.io", "library/nginx")) == 1  # tags cached


def test_check_leaves_a_held_image_alone(registry):
    held = {"redis": {"tag": "7.4-alpine", "reason": "cache bug", "by": "louis", "since": "2026-12-11"}}
    changes, rows = uv.check(IMAGES[:2], {**CONFIG, "holds": held})
    assert [c["name"] for c in changes] == ["ghcr.io/svalbard-watch/swi-metobs-backend"]
    assert rows[1] == ("stack.yml", "redis", "7.4-alpine", "held at 7.4-alpine by @louis: cache bug")
    assert ("registry-1.docker.io", "library/redis") not in registry  # no registry call


@pytest.mark.parametrize(
    "only, image, names",
    [
        ("internal", None, ["ghcr.io/svalbard-watch/swi-metobs-backend"]),
        ("external", None, ["redis"]),
        (None, "swi-metobs-backend", ["ghcr.io/svalbard-watch/swi-metobs-backend"]),
        (None, "redis", ["redis"]),
    ],
)
def test_check_filters(registry, only, image, names):
    changes, _ = uv.check(IMAGES, CONFIG, only=only, image_filter=image)
    assert [c["name"] for c in changes] == names


def test_write_summary(tmp_path, monkeypatch):
    rows = [("stack.yml", "redis", "7.4", "→ 7.6 by @someone")]
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    uv.write_summary(rows, dry_run=False)  # no summary file: nothing happens
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    uv.write_summary(rows, dry_run=True)
    text = summary.read_text(encoding="utf-8")
    assert text.startswith("## Component versions (dry run)\n")
    assert "| `stack.yml` | `redis` | `7.4` | → 7.6 by @\u200bsomeone |" in text


@pytest.fixture
def repo(tmp_path, monkeypatch, registry):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "stack.yml").write_text(COMPOSE)
    (tmp_path / ".github").mkdir()
    (tmp_path / uv.CONFIG_PATH).write_text("images:\n  redis: {release_notes_repo: redis/redis}\n")
    monkeypatch.setattr(uv, "github_releases", lambda repo: [release("v7.6.0", "notes")])
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    return tmp_path


def test_main_applies_and_reports(repo, capsys):
    uv.main(["--json", "changes.json", "--notes", "notes.md", "--summary"])

    stack = (repo / "stack.yml").read_text()
    assert "swi-metobs-backend:3.1.0" in stack and "redis:7.6-alpine" in stack
    assert [c["new"] for c in json.loads((repo / "changes.json").read_text())] == ["3.1.0", "7.6-alpine"]
    notes = (repo / "notes.md").read_text(encoding="utf-8")
    assert "Release notes: https://github.com/svalbard-watch/swi-metobs-backend" in notes
    assert "<b>v7.6.0</b>" in notes
    assert "## Component versions\n" in (repo / "summary.md").read_text(encoding="utf-8")
    assert "stack.yml: redis:7.4-alpine → 7.6-alpine (minor, PR)" in capsys.readouterr().out


def test_main_dry_run_edits_nothing(repo):
    uv.main(["--dry-run", "--only", "external"])
    assert (repo / "stack.yml").read_text() == COMPOSE


def test_main_truncates_huge_notes(repo, monkeypatch):
    monkeypatch.setattr(uv, "MAX_NOTES_TOTAL", 50)
    uv.main(["--dry-run", "--notes", "notes.md"])
    notes = (repo / "notes.md").read_text(encoding="utf-8")
    assert notes.endswith("\n\n_… truncated._\n") and len(notes) < 80


def test_main_up_to_date(repo, capsys):
    uv.main(["--image", "nginx"])
    assert capsys.readouterr().out.endswith("Up-to-date - Nothing to change\n")


# --- pinned configuration commits ---------------------------------------------------------

OLD = "a" * 40
NEW = "b" * 40
CONFIG_REPO = "svalbard-watch/swi-mapproxy-configuration"
REF_CONFIG = {
    "ignore": [],
    "images": {},
    "config_refs": {"SWI_MAPPROXY_CONFIG_REF": {"repo": CONFIG_REPO, "branch": "main"}},
}
REF_STACK = f"""\
services:
  mapproxy:
    image: ghcr.io/svalbard-watch/swi-mapproxy:trixie-p3.13-mp8.1.1-0.0.30
    environment:
      # pinned, see the README
      - SWI_MAPPROXY_CONFIG_REF={OLD}
      - MAPPROXY_REDIS_HOST=redis
  other:
    environment:
      SWI_MAPPROXY_CONFIG_REF: "{OLD}"  # dict form
      UNRELATED: x
"""


@pytest.fixture
def github(monkeypatch):
    """github_api replaced: the branch head and the compare status; every path is recorded."""
    state = {"head": NEW, "status": "ahead", "error": None, "paths": []}

    def github_api(path):
        state["paths"].append(path)
        if state["error"]:
            raise state["error"]
        if "/commits/" in path:
            return {"sha": state["head"]}
        return {"status": state["status"]}

    monkeypatch.setattr(uv, "github_api", github_api)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return state


def test_service_environment_reads_both_forms():
    assert uv.service_environment({"environment": ["A=1", "B=x=y", "C"]}) == {"A": "1", "B": "x=y"}
    assert uv.service_environment({"environment": {"A": 1, "B": None}}) == {"A": "1", "B": ""}
    assert uv.service_environment({}) == {} and uv.service_environment(None) == {}


def test_find_config_refs(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "stack.yml").write_text(REF_STACK)
    (tmp_path / "compose.broken.yml").write_text("services: [unclosed\n")  # skipped
    assert uv.find_config_refs({"SWI_MAPPROXY_CONFIG_REF"}) == [
        ("stack.yml", "SWI_MAPPROXY_CONFIG_REF", OLD),
    ]


def test_github_api_reads_with_the_token(web, monkeypatch):
    answers, requests = web
    answers.append(FakeResponse({"sha": NEW}))
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    assert uv.github_api(f"repos/{CONFIG_REPO}/commits/main") == {"sha": NEW}
    assert requests[0].full_url == f"https://api.github.com/repos/{CONFIG_REPO}/commits/main"
    assert requests[0].get_header("Authorization") == "Bearer t0ken"


def test_a_pin_behind_main_moves_to_its_head(github):
    changes, rows = uv.check_config_refs([("stack.yml", "SWI_MAPPROXY_CONFIG_REF", OLD)], REF_CONFIG)
    assert changes == [
        {
            "file": "stack.yml",
            "name": "SWI_MAPPROXY_CONFIG_REF",
            "repo": "swi-mapproxy-configuration",
            "old": OLD,
            "new": NEW,
            "kind": "internal",
            "update_type": "patch",
            "notes_url": f"https://github.com/{CONFIG_REPO}/compare/{OLD}...{NEW}",
            "config_ref": True,
        }
    ]
    assert rows == [("stack.yml", "SWI_MAPPROXY_CONFIG_REF", OLD, f"→ {NEW} (main, commit)")]
    assert github["paths"] == [
        f"repos/{CONFIG_REPO}/commits/main",
        f"repos/{CONFIG_REPO}/compare/{OLD}...{NEW}",
    ]


def test_a_pin_at_the_head_is_up_to_date(github):
    github["head"] = OLD
    changes, rows = uv.check_config_refs([("stack.yml", "SWI_MAPPROXY_CONFIG_REF", OLD)], REF_CONFIG)
    assert changes == [] and rows[0][3] == "up to date"
    assert len(github["paths"]) == 1  # no compare needed


@pytest.mark.parametrize("status", ["behind", "diverged"])
def test_a_pin_never_moves_back_or_across_a_rewritten_branch(github, status, capsys):
    github["status"] = status
    changes, rows = uv.check_config_refs([("stack.yml", "SWI_MAPPROXY_CONFIG_REF", OLD)], REF_CONFIG)
    assert changes == [] and rows[0][3] == f"skipped: main is {status}"
    assert "check it by hand" in capsys.readouterr().err


def test_config_refs_skip_tags_ignored_names_errors_and_filters(github):
    refs = [("stack.yml", "SWI_MAPPROXY_CONFIG_REF", "v1.2.0")]
    assert uv.check_config_refs(refs, REF_CONFIG)[1][0][3] == "skipped: not a full commit id"

    refs = [("stack.yml", "SWI_MAPPROXY_CONFIG_REF", OLD)]
    ignored = {**REF_CONFIG, "ignore": ["SWI_MAPPROXY_CONFIG_REF"]}
    assert uv.check_config_refs(refs, ignored)[1][0][3] == "ignored (config)"
    assert uv.check_config_refs(refs, REF_CONFIG, only="external") == ([], [])
    assert uv.check_config_refs(refs, REF_CONFIG, image_filter="redis") == ([], [])
    assert len(uv.check_config_refs(refs, REF_CONFIG, image_filter="swi-mapproxy-configuration")[0]) == 1
    assert github["paths"][:1] == [f"repos/{CONFIG_REPO}/commits/main"]

    github["error"] = urllib.error.URLError("down")
    assert uv.check_config_refs(refs, REF_CONFIG)[1][0][3] == "error reading the repository"


def test_replace_env_keeps_quotes_and_comments():
    text, count = uv.replace_env(REF_STACK, "SWI_MAPPROXY_CONFIG_REF", OLD, NEW)
    assert count == 2
    assert f"      - SWI_MAPPROXY_CONFIG_REF={NEW}\n" in text
    assert f'      SWI_MAPPROXY_CONFIG_REF: "{NEW}"  # dict form\n' in text
    assert "# pinned, see the README" in text and OLD not in text


def test_notes_for_a_config_ref_link_the_changes():
    change = {"name": "SWI_MAPPROXY_CONFIG_REF", "old": OLD, "new": NEW, "kind": "internal",
              "update_type": "patch", "notes_url": "https://x/compare", "config_ref": True}
    assert uv.render_notes(change, {}).endswith("Changes: https://x/compare")


def test_main_bumps_the_config_ref_with_the_images(tmp_path, monkeypatch, registry, github):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "stack.yml").write_text(REF_STACK.replace("0.0.30", "0.0.29"), newline="")
    (tmp_path / ".github").mkdir()
    (tmp_path / uv.CONFIG_PATH).write_text(
        f"config_refs:\n  SWI_MAPPROXY_CONFIG_REF: {{repo: {CONFIG_REPO}}}\n"
    )
    TAGS[("ghcr.io", "svalbard-watch/swi-mapproxy")] = ["trixie-p3.13-mp8.1.1-0.0.29"]
    try:
        uv.main(["--only", "internal", "--json", "changes.json"])
    finally:
        del TAGS[("ghcr.io", "svalbard-watch/swi-mapproxy")]
    stack = (tmp_path / "stack.yml").read_text()
    assert f"SWI_MAPPROXY_CONFIG_REF={NEW}" in stack and OLD not in stack
    planned = json.loads((tmp_path / "changes.json").read_text())
    # Both services pin the same commit: one change, applied to both lines.
    assert [(c["repo"], c["new"]) for c in planned] == [("swi-mapproxy-configuration", NEW)]
