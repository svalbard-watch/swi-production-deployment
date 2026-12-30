"""pr_commands.py: the command line the pr-commands workflow calls, and the BibTeX
forms not covered by test_pr_commands.py."""

import datetime
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import pr_commands as pc  # noqa: E402

STACK = "services:\n  api:\n    image: ghcr.io/svalbard-watch/swi-metobs-backend:3.1.0\n"


# --- BibTeX -------------------------------------------------------------------------------


def test_quoted_and_bare_values_journal_publisher_and_place():
    csl = pc.bibtex_to_csl(
        '@article(key, title = "Sea ice and snow", journal = {The Cryosphere},'
        " publisher = {Copernicus}, address = {Göttingen}, year = 2025, month = mar,"
        " author = {Doe, Jane and Norwegian Polar Institute})"
    )
    assert csl == {
        "id": "key",
        "type": "article-journal",
        "publisher": "Copernicus",
        "title": "Sea ice and snow",
        "author": [{"family": "Doe", "given": "Jane"}, {"literal": "Norwegian Polar Institute"}],
        "container-title": "The Cryosphere",
        "publisher-place": "Göttingen",
        "issued": {"date-parts": [[2025, 3]]},
    }


def test_institution_is_author_and_publisher_without_dates():
    csl = pc.bibtex_to_csl("@techreport{r, title = {Report}, institution = {UNIS}, booktitle = {Series}}")
    assert csl["type"] == "report"
    assert csl["author"] == [{"literal": "UNIS"}]
    assert csl["publisher"] == "UNIS"
    assert csl["container-title"] == "Series"
    assert "issued" not in csl and "URL" not in csl and "note" not in csl


def test_full_date_and_unparseable_access_date():
    csl = pc.bibtex_to_csl("@online{o, title = {Page}, date = {2024-05-02}, urldate = {-}}")
    assert csl["type"] == "document"
    assert csl["issued"] == {"date-parts": [[2024, 5, 2]]}
    assert "accessed" not in csl


@pytest.mark.parametrize(
    "text, message",
    [
        ("@misc{k, title = {open", "Unbalanced braces in the `title` field."),
        ('@misc{k, title = "open', "Unterminated quote in the `title` field."),
        ("@misc{k, title = {T}, ??? }", "Cannot read the BibTeX near `??? }`."),
        ("@misc{k,", "needs a `title`"),
    ],
)
def test_bibtex_errors(text, message):
    with pytest.raises(pc.CommandError, match=message.replace("?", r"\?").replace("(", r"\(")):
        pc.bibtex_to_csl(text)


def test_add_ack_rejects_a_non_date():
    with pytest.raises(pc.CommandError, match="`2026-02-30` is not a valid date."):
        pc.add_ack([], "/ignore api CVE-2025-1 reason until 2026-02-30", ["api"], "u", datetime.date(2026, 1, 1))


# --- command line -------------------------------------------------------------------------


@pytest.fixture
def cli(tmp_path, monkeypatch):
    def run(body, *args, user="alice"):
        monkeypatch.setenv("COMMENT_BODY", body)
        monkeypatch.setenv("ACK_USER", user)
        return pc.main(["pr_commands.py", *map(str, args)])

    (tmp_path / "stack.yml").write_text(STACK)
    (tmp_path / "acks.json").write_text("[]")
    (tmp_path / "version.json").write_text('{"release": "3.0.0", "release_name": "Old"}\n')
    (tmp_path / "references.json").write_text("[]\n")
    return run


def test_cli_parse(cli, capsys):
    assert cli("LGTM\r\n/name Polar Night", "parse") == 0
    assert json.loads(capsys.readouterr().out) == {"command": "/name"}
    assert cli("just a comment", "parse") == 0
    assert json.loads(capsys.readouterr().out) == {"command": None}


def test_cli_ignore(cli, tmp_path, capsys):
    assert cli("/ignore swi-metobs-backend all base image, fix upstream", "ignore", tmp_path / "acks.json", tmp_path / "stack.yml") == 0
    (ack,) = json.loads((tmp_path / "acks.json").read_text())
    assert (ack["image"], ack["vuln"], ack["by"]) == ("swi-metobs-backend", "all", "alice")
    assert capsys.readouterr().out.startswith("Acknowledged `all` for `swi-metobs-backend` until ")


def test_cli_ignore_unknown_image_is_a_command_error(cli, tmp_path, capsys):
    assert cli("/ignore redis all r", "ignore", tmp_path / "acks.json", tmp_path / "stack.yml") == 3
    assert capsys.readouterr().out.startswith("Unknown image `redis`.")
    assert (tmp_path / "acks.json").read_text() == "[]"


def test_cli_name(cli, tmp_path, capsys):
    assert cli("/name Polar Night", "name", tmp_path / "version.json") == 0
    assert json.loads((tmp_path / "version.json").read_text())["release_name"] == "Polar Night"
    assert capsys.readouterr().out == "Release name set to **Polar Night** (was 'Old').\n"


@pytest.mark.parametrize("command", ["/alpha", "/beta", "/stable"])
def test_cli_parse_knows_the_prerelease_commands(cli, capsys, command):
    assert cli(f"Looks good\n{command}\nthanks", "parse") == 0
    assert json.loads(capsys.readouterr().out) == {"command": command}


def test_cli_prerelease(cli, tmp_path, capsys):
    (tmp_path / "tags.txt").write_text("3.0.0-alpha1\n3.0.0-alpha1-rc1\n")
    assert cli("/alpha", "prerelease", tmp_path / "version.json", tmp_path / "tags.txt") == 0
    assert capsys.readouterr().out == "Set to `3.0.0-alpha2`.\n"
    assert json.loads((tmp_path / "version.json").read_text())["prerelease_type"] == "alpha2"
    assert cli("/stable", "prerelease", tmp_path / "version.json", tmp_path / "tags.txt") == 0
    assert capsys.readouterr().out == "Cleared - this cycle will ship as a stable release.\n"
    assert json.loads((tmp_path / "version.json").read_text())["prerelease_type"] is None


def test_cli_prerelease_with_trailing_text_is_a_command_error(cli, tmp_path, capsys):
    (tmp_path / "tags.txt").write_text("")
    assert cli("/beta soon", "prerelease", tmp_path / "version.json", tmp_path / "tags.txt") == 3
    assert capsys.readouterr().out == "Usage: `/beta`, without anything after it.\n"
    assert "prerelease_type" not in (tmp_path / "version.json").read_text()


@pytest.mark.parametrize(
    "body",
    [
        "/add-ref\n```bibtex\n@misc{npi, title = {NPI data}}\n```\nthanks",
        "please add\n/add-ref\n@misc{npi, title = {NPI data}}",
    ],
    ids=["fenced", "plain"],
)
def test_cli_add_ref(cli, tmp_path, capsys, body):
    assert cli(body, "add-ref", tmp_path / "references.json") == 0
    assert [r["id"] for r in json.loads((tmp_path / "references.json").read_text())] == ["npi"]
    assert capsys.readouterr().out == "Reference `npi` added: NPI data\n"


def test_cli_add_ref_needs_the_entry_below_the_command(cli, tmp_path, capsys):
    assert cli("/add-ref @misc{npi, title = {NPI}}", "add-ref", tmp_path / "references.json") == 3
    assert capsys.readouterr().out.startswith("No BibTeX entry found.")


@pytest.mark.parametrize(
    "body, args",
    [
        ("/name x", ["ignore", "a", "b"]),  # the subcommand does not match the comment
        ("/name x", ["unknown"]),
        ("nothing", ["name", "v.json"]),
    ],
)
def test_cli_usage(cli, capsys, body, args):
    assert cli(body, *args) == 1
    assert "Slash commands" in capsys.readouterr().err


# --- /hold and /unhold --------------------------------------------------------------------

HOLD_STACK = (
    "services:\n"
    "  api:\n"
    "    image: ghcr.io/svalbard-watch/swi-metobs-backend:3.1.0  # the API\n"
    "  cache:\n"
    '    image: "redis:8.12-alpine"\r\n'
    "  worker:\n"
    "    image: ghcr.io/svalbard-watch/swi-metobs-backend:3.1.0\n"
    "  pinned:\n"
    "    image: traefik@sha256:abc\n"
)


def test_set_tag_keeps_quotes_comments_line_endings_and_other_images():
    text, old = pc.set_tag(HOLD_STACK, "redis", "8.10-alpine")
    assert old == ["8.12-alpine"]
    assert '    image: "redis:8.10-alpine"\r\n' in text
    assert text.replace('"redis:8.10-alpine"', '"redis:8.12-alpine"') == HOLD_STACK


def test_cli_hold_pins_every_line_of_the_image_and_records_the_hold(cli, tmp_path, capsys):
    stack, holds = tmp_path / "hold-stack.yml", tmp_path / "holds.json"
    stack.write_bytes(HOLD_STACK.encode())
    body = "/hold swi-metobs-backend 3.0.6 the 3.1 resample breaks the dashboard"
    assert cli(body, "hold", stack, holds, user="bob") == 0
    text = stack.read_bytes().decode()
    assert text.count("swi-metobs-backend:3.0.6") == 2 and "3.1.0" not in text
    assert "swi-metobs-backend:3.0.6  # the API\n" in text
    today = datetime.date.today().isoformat()
    assert json.loads(holds.read_text()) == {
        "ghcr.io/svalbard-watch/swi-metobs-backend": {
            "tag": "3.0.6",
            "reason": "the 3.1 resample breaks the dashboard",
            "by": "bob",
            "since": today,
        }
    }
    assert capsys.readouterr().out == (
        "Held `swi-metobs-backend` at `3.0.6` (was `3.1.0`). "
        "The updater leaves it alone until `/unhold swi-metobs-backend`.\n"
    )
    # a second hold of another image keeps the first one
    assert cli("/hold redis 8.10-alpine busybox CVE", "hold", stack, holds) == 0
    assert sorted(json.loads(holds.read_text())) == ["ghcr.io/svalbard-watch/swi-metobs-backend", "redis"]


@pytest.mark.parametrize(
    "body, message",
    [
        ("/hold redis 8.10-alpine", "Usage: `/hold <image> <tag> <reason>`"),
        ("/hold nginx 1.27 reason", "Unknown image `nginx`. Images in the stack: `swi-metobs-backend`, `redis`, `traefik`."),
        ("/hold redis bad/tag reason", "`bad/tag` is not an image tag."),
        ("/hold traefik v3 reason", "`traefik` is pinned by digest in the stack: change it by hand."),
    ],
)
def test_cli_hold_refuses(cli, tmp_path, capsys, body, message):
    stack, holds = tmp_path / "hold-stack.yml", tmp_path / "holds.json"
    stack.write_bytes(HOLD_STACK.encode())
    assert cli(body, "hold", stack, holds) == 3
    assert capsys.readouterr().out.startswith(message)
    assert stack.read_bytes().decode() == HOLD_STACK
    assert not holds.exists()


def test_cli_unhold(cli, tmp_path, capsys):
    holds = tmp_path / "holds.json"
    holds.write_text(json.dumps({
        "redis": {"tag": "8.10-alpine", "reason": "r", "by": "bob", "since": "2026-12-11"},
        "ghcr.io/svalbard-watch/swi-titiller": {"tag": "0.1.5", "reason": "r", "by": "bob", "since": "2026-12-11"},
    }))
    assert cli("/unhold redis", "unhold", holds) == 0
    assert list(json.loads(holds.read_text())) == ["ghcr.io/svalbard-watch/swi-titiller"]
    assert capsys.readouterr().out == (
        "`redis` is no longer held (was `8.10-alpine` since 2026-12-11, by @bob): "
        "the next updater run moves it forward.\n"
    )
    assert cli("/unhold redis", "unhold", holds) == 3
    assert capsys.readouterr().out == "`redis` is not held. Held images: `swi-titiller`.\n"
    assert cli("/unhold swi-titiller", "unhold", holds) == 0
    capsys.readouterr()
    assert cli("/unhold redis now", "unhold", holds) == 3
    assert capsys.readouterr().out == "Usage: `/unhold <image>`.\n"
    assert cli("/unhold redis", "unhold", holds) == 3
    assert capsys.readouterr().out == "`redis` is not held. Held images: none.\n"
    assert cli("/unhold redis", "unhold", tmp_path / "missing.json") == 3


# --- several /ignore lines in one comment -------------------------------------------------

MULTI_STACK = STACK + "  cache:\n    image: redis:8.12-alpine\n"


def test_cli_ignore_applies_every_line_of_the_comment(cli, tmp_path, capsys):
    (tmp_path / "multi.yml").write_text(MULTI_STACK)
    until = (datetime.date.today() + datetime.timedelta(days=7)).isoformat()
    body = f"Both are upstream:\r\n/ignore redis all busybox\n  /ignore swi-metobs-backend CVE-2026-1 base image until {until}\nthanks"
    assert cli(body, "ignore", tmp_path / "acks.json", tmp_path / "multi.yml") == 0
    acks = json.loads((tmp_path / "acks.json").read_text())
    assert [(a["image"], a["vuln"]) for a in acks] == [("redis", "all"), ("swi-metobs-backend", "CVE-2026-1")]
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("Acknowledged `all` for `redis` until ")
    assert out[1] == f"Acknowledged `CVE-2026-1` for `swi-metobs-backend` until {until}: base image"


def test_cli_ignore_keeps_the_good_lines_and_reports_the_bad_ones(cli, tmp_path, capsys):
    (tmp_path / "multi.yml").write_text(MULTI_STACK)
    body = "/ignore nginx all r\n/ignore redis all busybox"
    assert cli(body, "ignore", tmp_path / "acks.json", tmp_path / "multi.yml") == 0
    assert [a["image"] for a in json.loads((tmp_path / "acks.json").read_text())] == ["redis"]
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("Acknowledged `all` for `redis`")
    assert out[1].startswith("Not done: `/ignore nginx all r`: Unknown image `nginx`.")


def test_cli_ignore_with_every_line_refused_writes_nothing(cli, tmp_path, capsys):
    body = "/ignore nginx all r\n/ignore"
    assert cli(body, "ignore", tmp_path / "acks.json", tmp_path / "stack.yml") == 3
    assert (tmp_path / "acks.json").read_text() == "[]"
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("Not done: `/ignore nginx all r`: Unknown image")
    assert out[1].startswith("Not done: `/ignore`: Usage:")
