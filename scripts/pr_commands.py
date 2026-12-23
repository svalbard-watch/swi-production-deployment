#!/usr/bin/env python3
"""Slash commands that maintainers write in a promotion PR comment.

  /ignore <image> <CVE-id | all> <reason> [until YYYY-MM-DD]
      Acknowledge a finding (or every finding of an image) for this PR. A comment may hold
      several /ignore lines: each is applied or refused on its own.
  /name <release name>
      Set release_name in info/version.json.
  /alpha, /beta, /stable
      Mark the cycle as alpha or beta (prerelease_type in info/version.json, numbered after the
      release tags that exist), or clear it. promote-to-preprod.yml and release-flow.yml compose
      the qualifier into the tag (X.Y.Z-alphaN, X.Y.Z-alphaN-rc1).
  /add-ref
  ```bibtex
  @misc{key, title = {...}, ...}
  ```
      Append the BibTeX entry to info/references.json (CSL-JSON, as exported by Zotero).
  /hold <image> <tag> <reason>
      Pin the image at that tag in stack.yml and record the hold in .github/image-holds.json:
      update_versions.py leaves a held image alone.
  /unhold <image>
      Remove the hold; the next updater run moves the image forward again.

Used by .github/workflows/pr-commands.yml, which checks who commented and does the git and
GitHub work. This script only parses, validates and rewrites files. The comment text comes
in through the COMMENT_BODY environment variable and is never executed.

  pr_commands.py parse                         print {"command": ...} as JSON
  pr_commands.py ignore ACKS_JSON STACK_YML    add an acknowledgement (env ACK_USER)
  pr_commands.py name VERSION_JSON             set the release name
  pr_commands.py prerelease VERSION_JSON TAGS  set or clear the alpha/beta qualifier (TAGS: one release tag per line)
  pr_commands.py add-ref REFERENCES_JSON       add the BibTeX reference
  pr_commands.py hold STACK_YML HOLDS_JSON     pin the image and record the hold (env ACK_USER)
  pr_commands.py unhold HOLDS_JSON             remove the hold

The image names are the short ones the gate shows (`redis`, `swi-titiller`), checked against
the stack file the workflow gives: the PR head's, so a default branch on an older layout works.

Exit status: 0 done, 3 the command is invalid (the message on stdout is meant for the PR
comment), 1 anything else.
"""

import datetime
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan_images import IMAGE_LINE, list_images, repository  # noqa: E402

DEFAULT_ACK_DAYS = 14
MAX_ACK_DAYS = 90
MAX_NAME = 60
PRERELEASE_TYPES = ("alpha", "beta", "stable")
COMMANDS = ("/ignore", "/name", "/add-ref", "/hold", "/unhold", *(f"/{t}" for t in PRERELEASE_TYPES))
IGNORE = re.compile(
    r"^/ignore\s+(?P<image>\S+)\s+(?P<vuln>\S+)\s+(?P<reason>.+?)"
    r"(?:\s+until\s+(?P<until>\d{4}-\d{2}-\d{2}))?\s*$"
)
HOLD = re.compile(r"^/hold\s+(?P<image>\S+)\s+(?P<tag>\S+)\s+(?P<reason>\S.*)$")
UNHOLD = re.compile(r"^/unhold\s+(?P<image>\S+)\s*$")
TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
VULN_ID = re.compile(r"^(all|[A-Za-z0-9][A-Za-z0-9._-]{2,63})$")
FENCE = re.compile(r"```(?:bibtex|bib)?\s*\n(?P<code>.*?)```", re.DOTALL | re.IGNORECASE)


class CommandError(Exception):
    """The command is invalid; the message is shown to the maintainer."""


def command_lines(body, command):
    """Every line of the comment that is this command."""
    lines = [line.strip() for line in (body or "").replace("\r\n", "\n").split("\n")]
    return [line for line in lines if line == command or line.startswith(command + " ")]


def first_command(body):
    """(command, rest of the first line) of the first line that starts with a known command."""
    for line in (body or "").replace("\r\n", "\n").split("\n"):
        line = line.strip()
        for command in COMMANDS:
            if line == command or line.startswith(command + " "):
                return command, line
    return None, ""


# ---- /ignore ---------------------------------------------------------------------------


def add_ack(acks, line, image_names, user, today):
    match = IGNORE.match(line)
    if not match:
        raise CommandError(
            "Usage: `/ignore <image> <CVE-id | all> <reason> until YYYY-MM-DD` "
            "(the `until` part is optional, default %d days, maximum %d)." % (DEFAULT_ACK_DAYS, MAX_ACK_DAYS)
        )
    image, vuln, reason = match["image"], match["vuln"], match["reason"].strip()
    if image not in image_names:
        raise unknown_image(image, image_names)
    if not VULN_ID.match(vuln):
        raise CommandError(f"`{vuln}` is not a vulnerability id (for example `CVE-2025-1234`) or `all`.")
    limit = today + datetime.timedelta(days=MAX_ACK_DAYS)
    if match["until"]:
        try:
            until = datetime.date.fromisoformat(match["until"])
        except ValueError:
            raise CommandError(f"`{match['until']}` is not a valid date.") from None
    else:
        until = today + datetime.timedelta(days=DEFAULT_ACK_DAYS)
    if until < today:
        raise CommandError("The `until` date is in the past.")
    if until > limit:
        raise CommandError(f"An acknowledgement lasts at most {MAX_ACK_DAYS} days (until {limit}).")
    entry = {"image": image, "vuln": vuln, "reason": reason, "until": until.isoformat(), "by": user}
    kept = [a for a in acks if not (a["image"] == image and a["vuln"] == vuln)]
    return kept + [entry], entry


def image_index(stack_text):
    """Short name -> repository, for every image in the stack: 'redis' -> 'redis',
    'swi-titiller' -> 'ghcr.io/svalbard-watch/swi-titiller'."""
    return {repository(i).rsplit("/", 1)[-1]: repository(i) for i in list_images(stack_text)}


def unknown_image(image, names):
    return CommandError(f"Unknown image `{image}`. Images in the stack: " + ", ".join(f"`{n}`" for n in names) + ".")


# ---- /hold and /unhold -----------------------------------------------------------------


def set_tag(stack_text, repo, tag):
    """The stack text with every image line of `repo` pinned at `tag` (quotes and comments
    kept), and the tags it had."""
    old_tags, lines = [], []
    for line in stack_text.splitlines(keepends=True):
        match = IMAGE_LINE.match(line.rstrip("\r\n"))
        if match and "@" not in match["image"] and repository(match["image"].strip("\"'")) == repo:
            raw = match["image"]
            quote = raw[0] if raw[0] in "\"'" else ""
            old_tags.append(raw.strip("\"'")[len(repo) + 1 :])
            line = line[: match.start("image")] + f"{quote}{repo}:{tag}{quote}" + line[match.end("image") :]
        lines.append(line)
    return "".join(lines), old_tags


SERVICES_KEY = re.compile(r"^services:\s*(?:#.*)?$")
TOP_LEVEL = re.compile(r"^[^\s#]")
KEY_ONLY = re.compile(r"^(?P<indent> +)(?P<name>[^\s:#][^:#]*?)\s*:\s*(?:#.*)?$")


def set_service_tag(stack_text, service, tag):
    """The stack text with only the image line of one service pinned at `tag` (quotes and
    comments kept), and the image it had, or None if the service has no plain image line.
    Other services that use the same image keep their tag (rollback.py rolls back one
    service, /hold pins an image everywhere)."""
    lines = stack_text.splitlines(keepends=True)
    in_services, service_indent, current, old = False, None, None, None
    for index, line in enumerate(lines):
        bare = line.rstrip("\r\n")
        if SERVICES_KEY.match(bare):
            in_services = True
            continue
        if TOP_LEVEL.match(bare):
            in_services, current = False, None
            continue
        if not in_services:
            continue
        key = KEY_ONLY.match(bare)
        if key and (service_indent is None or len(key["indent"]) <= service_indent):
            service_indent, current = len(key["indent"]), key["name"].strip("\"'")
            continue
        match = IMAGE_LINE.match(bare)
        if current == service and old is None and match and "@" not in match["image"]:
            raw = match["image"]
            quote = raw[0] if raw[0] in "\"'" else ""
            old = raw.strip("\"'")
            lines[index] = line[: match.start("image")] + f"{quote}{repository(old)}:{tag}{quote}" + line[match.end("image") :]
    return "".join(lines), old


def read_holds(holds_path):
    path = Path(holds_path)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def write_holds(holds_path, holds):
    Path(holds_path).write_text(json.dumps(holds, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def hold(stack_path, holds_path, line, user, today):
    match = HOLD.match(line)
    if not match:
        raise CommandError("Usage: `/hold <image> <tag> <reason>`, for example `/hold redis 8.10-alpine breaks the cache`.")
    image, tag, reason = match["image"], match["tag"], match["reason"].strip()
    raw = Path(stack_path).read_bytes().decode("utf-8")
    index = image_index(raw)
    if image not in index:
        raise unknown_image(image, list(index))
    if not TAG.match(tag):
        raise CommandError(f"`{tag}` is not an image tag.")
    repo = index[image]
    text, old_tags = set_tag(raw, repo, tag)
    if not old_tags:
        raise CommandError(f"`{image}` is pinned by digest in the stack: change it by hand.")
    Path(stack_path).write_bytes(text.encode("utf-8"))
    holds = read_holds(holds_path)
    holds[repo] = {"tag": tag, "reason": reason, "by": user, "since": today.isoformat()}
    write_holds(holds_path, holds)
    return image, sorted(set(old_tags)), tag


def unhold(holds_path, line):
    match = UNHOLD.match(line)
    if not match:
        raise CommandError("Usage: `/unhold <image>`.")
    image = match["image"]
    holds = read_holds(holds_path)
    repo = next((r for r in holds if r.rsplit("/", 1)[-1] == image), None)
    if repo is None:
        held = ", ".join(f"`{r.rsplit('/', 1)[-1]}`" for r in holds) or "none"
        raise CommandError(f"`{image}` is not held. Held images: {held}.")
    entry = holds.pop(repo)
    write_holds(holds_path, holds)
    return image, entry


# ---- /name -----------------------------------------------------------------------------


def read_version(version_path):
    """info/version.json as (data, raw text): the raw text tells write_version the line endings."""
    raw = Path(version_path).read_bytes().decode("utf-8")
    return json.loads(raw), raw


def write_version(version_path, data, raw):
    """Write info/version.json back with the line endings and final newline it had."""
    newline = "\r\n" if "\r\n" in raw else "\n"
    text = json.dumps(data, indent=2, ensure_ascii=False)
    tail = newline if raw.endswith("\n") else ""
    Path(version_path).write_bytes((text.replace("\n", newline) + tail).encode("utf-8"))


def set_release_name(version_path, line):
    name = line[len("/name"):].strip()
    if not name:
        raise CommandError("Usage: `/name <release name>`.")
    if len(name) > MAX_NAME or not name.isprintable():
        raise CommandError(f"The release name must be printable text of at most {MAX_NAME} characters.")
    data, raw = read_version(version_path)
    old = data.get("release_name")
    data["release_name"] = name
    write_version(version_path, data, raw)
    return old, name


# ---- /alpha, /beta and /stable ---------------------------------------------------------


def set_prerelease_type(version_path, tags_path, line):
    """Mark the cycle as alpha or beta (the next number free in the release tags), or clear it.
    Only prerelease_type changes: `release` stays pure X.Y.Z, which the staging cut and the
    baseline bump depend on. Returns (release, new qualifier or None)."""
    command, _, extra = line.partition(" ")
    kind = command.lstrip("/")
    if kind not in PRERELEASE_TYPES:
        raise CommandError("Usage: `/alpha`, `/beta` or `/stable`.")
    if extra.strip():
        raise CommandError(f"Usage: `{command}`, without anything after it.")
    data, raw = read_version(version_path)
    release = data["release"]
    if kind == "stable":
        qualifier = None
    else:
        taken = re.compile(rf"^{re.escape(release)}-{kind}(\d+)$")
        tags = Path(tags_path).read_text(encoding="utf-8").split()
        qualifier = f"{kind}{max((int(m[1]) for m in map(taken.match, tags) if m), default=0) + 1}"
    data["prerelease_type"] = qualifier
    write_version(version_path, data, raw)
    return release, qualifier


# ---- /add-ref --------------------------------------------------------------------------

BIB_TYPES = {
    "article": "article-journal",
    "inproceedings": "paper-conference",
    "conference": "paper-conference",
    "book": "book",
    "incollection": "chapter",
    "inbook": "chapter",
    "techreport": "report",
    "report": "report",
    "phdthesis": "thesis",
    "mastersthesis": "thesis",
    "dataset": "dataset",
    "software": "software",
}
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def parse_bibtex(text):
    """The single entry of a BibTeX snippet as (type, key, {field: value})."""
    head = re.search(r"@(\w+)\s*([{(])\s*([^,\s]+)\s*,", text)
    if not head:
        raise CommandError("No BibTeX entry found. Expected `@misc{key, title = {...}, ...}`.")
    entry_type, key = head[1].lower(), head[3]
    closer = "}" if head[2] == "{" else ")"
    fields, i, n = {}, head.end(), len(text)
    while i < n:
        m = re.compile(r"\s*([A-Za-z][\w-]*)\s*=\s*").match(text, i)
        if not m:
            skip = re.compile(r"[\s,]*").match(text, i)
            i = skip.end()
            if i >= n or text[i] == closer:
                break
            raise CommandError(f"Cannot read the BibTeX near `{text[i:i + 30]}`.")
        name, i = m[1].lower(), m.end()
        if i < n and text[i] == "{":
            depth, j = 0, i
            while j < n:
                depth += text[j] == "{"
                depth -= text[j] == "}"
                j += 1
                if depth == 0:
                    break
            if depth:
                raise CommandError(f"Unbalanced braces in the `{name}` field.")
            value, i = text[i + 1:j - 1], j
        elif i < n and text[i] == '"':
            j = text.find('"', i + 1)
            if j < 0:
                raise CommandError(f"Unterminated quote in the `{name}` field.")
            value, i = text[i + 1:j], j + 1
        else:
            m2 = re.compile(r"[^,}\s]+").match(text, i)
            value = m2[0] if m2 else ""
            i = m2.end() if m2 else i
        fields[name] = re.sub(r"\s+", " ", value.replace("{", "").replace("}", "")).strip()
        i = re.compile(r"\s*,?").match(text, i).end()
    return entry_type, key, fields


def _people(value):
    people = []
    for person in re.split(r"\s+and\s+", value):
        if "," in person:
            family, given = (p.strip() for p in person.split(",", 1))
            people.append({"family": family, "given": given})
        elif person.strip():
            people.append({"literal": person.strip()})
    return people


def _date(value):
    parts = [p for p in re.split(r"[-/ ]", value.lower()) if p]
    out = []
    for p in parts[:3]:
        out.append(MONTHS.get(p[:3], p) if not p.isdigit() else p)
    return {"date-parts": [[int(x) if str(x).isdigit() else x for x in out]]} if out else None


def bibtex_to_csl(text):
    entry_type, key, f = parse_bibtex(text)
    if not f.get("title"):
        raise CommandError("The BibTeX entry needs a `title`.")
    csl = {"id": key, "type": BIB_TYPES.get(entry_type, "document")}
    if f.get("note"):
        csl["note"] = f["note"]  # swi-frontend reads the tags from here
    if f.get("abstract"):
        csl["abstract"] = f["abstract"]
    for source in ("publisher", "organization", "institution"):
        if f.get(source):
            csl["publisher"] = f[source]
            break
    csl["title"] = f["title"]
    if f.get("url"):
        csl["URL"] = f["url"]
    if f.get("author"):
        csl["author"] = _people(f["author"])
    elif f.get("organization") or f.get("institution"):
        csl["author"] = [{"literal": f.get("organization") or f["institution"]}]
    for source in ("journal", "booktitle"):
        if f.get(source):
            csl["container-title"] = f[source]
            break
    if f.get("address"):
        csl["publisher-place"] = f["address"]
    issued = _date(f["date"]) if f.get("date") else _date(" ".join(x for x in (f.get("year"), f.get("month")) if x))
    if issued:
        csl["issued"] = issued
    if f.get("urldate"):
        accessed = _date(f["urldate"])
        if accessed:
            csl["accessed"] = accessed
    return csl


def add_reference(references_path, text):
    raw = Path(references_path).read_bytes().decode("utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    refs = json.loads(raw)
    csl = bibtex_to_csl(text)
    for ref in refs:
        if ref.get("id") == csl["id"] or (csl.get("URL") and ref.get("URL") == csl["URL"]):
            raise CommandError(f"A reference with this key or URL already exists (`{ref.get('id')}`).")
    refs.append(csl)
    out = json.dumps(refs, indent="\t", ensure_ascii=False)
    tail = newline if raw.endswith("\n") else ""
    Path(references_path).write_bytes((out.replace("\n", newline) + tail).encode("utf-8"))
    return csl


# ---- command line ----------------------------------------------------------------------


def main(argv):
    body = os.environ.get("COMMENT_BODY", "")
    command, line = first_command(body)
    try:
        if len(argv) == 2 and argv[1] == "parse":
            print(json.dumps({"command": command}))
            return 0
        if len(argv) == 4 and argv[1] == "ignore" and command == "/ignore":
            names = list(image_index(Path(argv[3]).read_text(encoding="utf-8")))
            acks = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
            lines = command_lines(body, "/ignore")
            done, refused = [], []
            for each in lines:
                try:
                    acks, entry = add_ack(acks, each, names, os.environ["ACK_USER"], datetime.date.today())
                    done.append(f"Acknowledged `{entry['vuln']}` for `{entry['image']}` until {entry['until']}: {entry['reason']}")
                except CommandError as error:
                    refused.append(str(error) if len(lines) == 1 else f"Not done: `{each}`: {error}")
            if done:
                Path(argv[2]).write_text(json.dumps(acks), encoding="utf-8")
            print("\n".join(done + refused))
            return 0 if done else 3
        if len(argv) == 3 and argv[1] == "name" and command == "/name":
            old, new = set_release_name(argv[2], line)
            print(f"Release name set to **{new}** (was {old!r}).")
            return 0
        if len(argv) == 4 and argv[1] == "prerelease" and command and command[1:] in PRERELEASE_TYPES:
            release, qualifier = set_prerelease_type(argv[2], argv[3], line)
            if qualifier:
                print(f"Set to `{release}-{qualifier}`.")
            else:
                print("Cleared - this cycle will ship as a stable release.")
            return 0
        if len(argv) == 4 and argv[1] == "hold" and command == "/hold":
            image, old, new = hold(argv[2], argv[3], line, os.environ["ACK_USER"], datetime.date.today())
            print(
                f"Held `{image}` at `{new}` (was {', '.join(f'`{t}`' for t in old)}). "
                f"The updater leaves it alone until `/unhold {image}`."
            )
            return 0
        if len(argv) == 3 and argv[1] == "unhold" and command == "/unhold":
            image, entry = unhold(argv[2], line)
            print(
                f"`{image}` is no longer held (was `{entry['tag']}` since {entry['since']}, by @{entry['by']}): "
                "the next updater run moves it forward."
            )
            return 0
        if len(argv) == 3 and argv[1] == "add-ref" and command == "/add-ref":
            after = body.replace("\r\n", "\n").split(line, 1)[-1]
            fenced = FENCE.search(after)
            csl = add_reference(argv[2], fenced["code"] if fenced else after)
            print(f"Reference `{csl['id']}` added: {csl['title']}")
            return 0
    except CommandError as error:
        print(str(error))
        return 3
    print(__doc__, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
