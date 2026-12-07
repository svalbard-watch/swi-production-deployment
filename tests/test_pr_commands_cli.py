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
