"""Find newer image tags for every image pinned in the compose files and apply them.

Replaces Renovate for this repo (see .github/workflows/update-versions.yml):
- images under ghcr.io/svalbard-watch/ are "internal" - the
  workflow commits their bumps straight onto the active staging/X.Y.Z branch;
- everything else (redis, traefik, ...) is "external" - the workflow opens one PR per
  image with the upstream release notes, and never commits those directly.

Tags are read from the registry itself (v2 tags/list, anonymous token), not from
GitHub releases: a release without a pushed image (seen for real with
swi-metobs-backend 3.0.5 and swi-mapcache-seaice 0.0.14) must never be picked.

Configuration repositories pinned to a commit in a service's environment (`config_refs` in
CONFIG_PATH, e.g. SWI_MAPPROXY_CONFIG_REF) move to the head of their branch the same way,
as internal bumps.
"""

import argparse
import base64
import glob
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

import yaml

CONFIG_PATH = ".github/version-updater.yml"
# Images pinned with /hold on a promotion PR (scripts/pr_commands.py): {repository: {"tag",
# "reason", "by", "since"}}. Kept apart from CONFIG_PATH so the bot never rewrites its comments.
HOLDS_PATH = ".github/image-holds.json"
ORG_PREFIX = "ghcr.io/svalbard-watch/"
ORG_URL = "https://github.com/svalbard-watch"
USER_AGENT = "swi-version-updater"
MAX_NOTES_RELEASES = 15
MAX_NOTES_BODY = 2000
MAX_NOTES_TOTAL = 60000

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
TAG_RE = re.compile(r"^(?P<prefix>\D*)(?P<num>\d+(?:\.\d+)*)(?P<suffix>.*)$")

# Matches @username or @org/team when not preceded by word/email/backtick characters
MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9_`./-])@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))(?:/([A-Za-z0-9._-]+))?"
)


# --------------------------------------------------------------------------- tags


def parse_tag(tag):
    """Split a tag into (prefix, numeric tuple, suffix), or None if it has no number.

    'v3.6' -> ('v', (3, 6), ''), '7.4-alpine' -> ('', (7, 4), '-alpine'),
    'latest' -> None."""
    m = TAG_RE.match(tag)
    if not m:
        return None
    return m["prefix"], tuple(int(x) for x in m["num"].split(".")), m["suffix"]


def tag_version(tag, pattern=None):
    """Comparable version tuple for a tag, or None if the tag isn't a candidate.

    With a custom pattern (named group 'version'), only that group is compared - used
    for swi-mapproxy's 'trixie-p3.13-mp6.0.1-0.0.12' scheme."""
    if pattern:
        m = re.match(pattern, tag)
        if not m:
            return None
        return tuple(int(x) for x in m["version"].split("."))
    parsed = parse_tag(tag)
    return parsed[1] if parsed else None


def is_same_shape(current, candidate):
    """Default rule: same prefix, same suffix and same count of numeric parts. This
    alone rejects floating tags ('latest', '3', '3.1' next to '3.0.6'), '-DEV' /
    '-devNN' builds and variant changes ('7.4-alpine' vs '7.4-bookworm')."""
    a, b = parse_tag(current), parse_tag(candidate)
    if a is None or b is None:
        return False
    return a[0] == b[0] and a[2] == b[2] and len(a[1]) == len(b[1])


def pick_latest(current, tags, pattern=None):
    """Newest tag strictly above `current`, or None if `current` is already newest
    (or isn't itself a recognisable version)."""
    current_version = tag_version(current, pattern)
    if current_version is None:
        return None

    best, best_version = None, current_version
    for tag in tags:
        if not pattern and not is_same_shape(current, tag):
            continue
        version = tag_version(tag, pattern)
        if version is None:
            continue
        # tag string as tie-break keeps the result deterministic when two tags share
        # a version (e.g. mapproxy rebuilt on a new base image).
        if version > best_version or (
            best is not None and version == best_version and tag > best
        ):
            best, best_version = tag, version
    return best


def update_type(old, new, pattern=None):
    """'major', 'minor' or 'patch': where the first differing numeric part is.

    '7.4-alpine' -> '8.10-alpine' is major, 'v3.7' -> 'v3.8' minor, '3.0.6' -> '3.0.7'
    patch. A fourth part, or the same version on a new tag (a rebuild), is a patch. A
    tag that isn't a recognisable version counts as major: it gets the most care."""
    a, b = tag_version(old, pattern), tag_version(new, pattern)
    if a is None or b is None:
        return "major"
    for index, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return ("major", "minor")[index] if index < 2 else "patch"
    return "patch"


# ------------------------------------------------------------------------- images


def split_image(image):
    """'redis:7.4-alpine' -> ('registry-1.docker.io', 'library/redis', 'redis', '7.4-alpine').

    Returns (registry host, repository path, name as written without tag, tag), or
    None for references this script doesn't handle (no tag, digest-pinned)."""
    if "@" in image:
        return None
    name, sep, tag = image.rpartition(":")
    if not sep or "/" in tag:
        return None  # no tag at all, or the ':' belonged to a registry port

    first, _, rest = name.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, repository = first, rest
    else:
        registry = "registry-1.docker.io"
        repository = name if "/" in name else f"library/{name}"
    return registry, repository, name, tag


def find_images():
    """Every (compose or stack file, image) pair, using the same globs as update-info.py."""
    found = []
    files = glob.glob("**/[cd]ompose*.yml", recursive=True) + glob.glob("**/stack*.yml", recursive=True)
    for compose_file in sorted(files):
        with open(compose_file, encoding="utf-8") as f:
            try:
                data = yaml.safe_load(f)
            except yaml.YAMLError as e:
                print(f"Error parsing {compose_file}: {e}", file=sys.stderr)
                continue
        for service in (data or {}).get("services", {}).values():
            image = (service or {}).get("image")
            if isinstance(image, str) and (compose_file, image) not in found:
                found.append((compose_file, image))
    return found


def is_internal(name):
    return name.startswith(ORG_PREFIX)


# ----------------------------------------------------------------------- registry


def _get(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp), resp.headers


def _bearer_token(www_authenticate):
    """Pull token from a 'Bearer realm=...,service=...,scope=...' challenge. Anonymous
    unless GITHUB_TOKEN is set: ghcr.io only lists the tags of a private package for an
    authenticated token whose repo was granted access to that package."""
    params = dict(re.findall(r'(\w+)="([^"]*)"', www_authenticate))
    query = {k: params[k] for k in ("service", "scope") if k in params}
    headers = {}
    if os.environ.get("GITHUB_TOKEN") and urllib.parse.urlparse(params["realm"]).hostname == "ghcr.io":
        basic = base64.b64encode(f"github-actions:{os.environ['GITHUB_TOKEN']}".encode()).decode()
        headers["Authorization"] = f"Basic {basic}"
    data, _ = _get(f"{params['realm']}?{urllib.parse.urlencode(query)}", headers)
    return data.get("token") or data.get("access_token")


def list_tags(registry, repository):
    """All tags of an image, following the registry's Link pagination."""
    base = f"https://{registry}"
    url = f"{base}/v2/{repository}/tags/list?n=1000"
    headers, tags = {}, []
    while url:
        try:
            data, resp_headers = _get(url, headers)
        except urllib.error.HTTPError as e:
            if e.code != 401 or headers:
                raise
            headers = {"Authorization": f"Bearer {_bearer_token(e.headers['WWW-Authenticate'])}"}
            continue
        tags.extend(data.get("tags") or [])
        m = re.search(r'<([^>]+)>;\s*rel="next"', resp_headers.get("Link", ""))
        url = urllib.parse.urljoin(base, m.group(1)) if m else None
    return tags


# -------------------------------------------------------------------------- notes


def github_releases(repo):
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    releases = []
    for page in (1, 2, 3):
        data, _ = _get(f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}", headers)
        releases.extend(data)
        if len(data) < 100:
            break
    return releases


def releases_between(releases, old_version, new_version):
    """Stable upstream releases in (old, new], newest first. Release versions are
    truncated to the pinned tag's precision, so pinning '7.4' and moving to '7.6'
    lists 7.6.x but not the 7.4.x patches we were already floating on."""
    width = len(old_version)
    picked = []
    for release in releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        parsed = parse_tag(release["tag_name"])
        if parsed is None or parsed[2]:  # skip '-rc1' style suffixes
            continue
        truncated = parsed[1][:width]
        if old_version < truncated <= new_version:
            picked.append((parsed[1], release))
    picked.sort(key=lambda p: p[0], reverse=True)
    return [r for _, r in picked]


def neutralize_mentions(text: str, mode: str = "code") -> str:
    """Prevent GitHub from pinging/notifying @users or @orgs/teams in Markdown text."""
    if not text:
        return text

    def _replace(match: re.Match) -> str:
        user = match.group(1)
        team = match.group(2)
        handle = f"@{user}/{team}" if team else f"@{user}"
        if mode == "zwsp":
            return f"@\u200b{user}/{team}" if team else f"@\u200b{user}"
        if mode == "plain":
            return f"{user}/{team}" if team else user
        # Default "code": prevents GitHub notifications and keeps formatting clean
        return f"`{handle}`"

    return MENTION_RE.sub(_replace, text)


def render_notes(change, config):
    """Markdown 'What changed' block for one change (PR body / commit summary)."""
    neutralize_mode = config.get("mention_neutralize_mode", "code")
    lines = [f"### `{change['name']}` `{change['old']}` → `{change['new']}`", ""]
    if change.get("update_type"):
        lines += [f"Update type: **{change['update_type']}**", ""]
    if change.get("config_ref"):
        lines.append(f"Changes: {change['notes_url']}")
        return "\n".join(lines)
    if change["kind"] == "internal":
        lines.append(f"Release notes: {change['notes_url']}")
        return "\n".join(lines)

    repo = config.get("release_notes_repo")
    if not repo:
        lines.append("_No `release_notes_repo` configured in `.github/version-updater.yml` for this image._")
        return "\n".join(lines)

    try:
        releases = releases_between(
            github_releases(repo),
            tag_version(change["old"], config.get("tag_pattern")),
            tag_version(change["new"], config.get("tag_pattern")),
        )
    except (OSError, KeyError, ValueError) as e:
        lines.append(f"_Could not fetch release notes from {repo}: {e}_")
        return "\n".join(lines)

    if not releases:
        lines.append(f"No matching releases found in https://github.com/{repo}/releases.")
        return "\n".join(lines)

    lines.append(f"Upstream releases from https://github.com/{repo}/releases:")
    for release in releases[:MAX_NOTES_RELEASES]:
        body = neutralize_mentions((release.get("body") or "").strip(), neutralize_mode)
        if len(body) > MAX_NOTES_BODY:
            truncated = body[:MAX_NOTES_BODY].rstrip()
            tail_match = re.search(
                r"(?is)(?:^|\n)#+\s*(?:contributors|thanks|authors|acknowledgements?)\b.*",
                body[MAX_NOTES_BODY:],
            )
            tail = f"\n\n{neutralize_mentions(tail_match.group(0).strip(), neutralize_mode)}" if tail_match else ""
            body = f"{truncated}\n\n_… truncated, see the release page._{tail}"
        lines += [
            "",
            f"<details><summary><b>{release['tag_name']}</b> ({release.get('published_at', '')[:10]})</summary>",
            "",
            f"{release['html_url']}",
            "",
            body or "_No release notes._",
            "",
            "</details>",
        ]
    if len(releases) > MAX_NOTES_RELEASES:
        rest = ", ".join(f"[{r['tag_name']}]({r['html_url']})" for r in releases[MAX_NOTES_RELEASES:])
        lines += ["", f"Older releases in this range: {neutralize_mentions(rest, neutralize_mode)}"]
    return "\n".join(lines)


# -------------------------------------------------------------------- config refs


def service_environment(service):
    """A service's environment as {name: value}, from either compose form."""
    environment = (service or {}).get("environment") or {}
    if isinstance(environment, dict):
        return {str(k): "" if v is None else str(v) for k, v in environment.items()}
    pairs = (str(item).split("=", 1) for item in environment)
    return {pair[0]: pair[1] for pair in pairs if len(pair) == 2}


def find_config_refs(names):
    """Every (compose or stack file, variable, value) where a service sets one of `names`."""
    found = []
    files = glob.glob("**/[cd]ompose*.yml", recursive=True) + glob.glob("**/stack*.yml", recursive=True)
    for compose_file in sorted(files):
        with open(compose_file, encoding="utf-8") as f:
            try:
                data = yaml.safe_load(f)
            except yaml.YAMLError:
                continue  # find_images() already reported it
        for service in (data or {}).get("services", {}).values():
            for name, value in service_environment(service).items():
                if name in names and (compose_file, name, value) not in found:
                    found.append((compose_file, name, value))
    return found


def github_api(path):
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    data, _ = _get(f"https://api.github.com/{path}", headers)
    return data


def check_config_refs(refs, config, only=None, image_filter=None):
    """Return (changes, rows) for the pinned configuration commits, as check() does for images.

    A pin moves only to a head it is an ancestor of (`compare` says "ahead"): never back, and
    never across a rewritten branch, which a person has to look at."""
    changes, rows = [], []
    if only == "external":
        return changes, rows
    for compose_file, name, value in refs:
        settings = config["config_refs"][name]
        repo = settings["repo"]
        repo_name = repo.rsplit("/", 1)[-1]
        if image_filter and image_filter not in (name, repo, repo_name):
            continue
        if name in config["ignore"]:
            rows.append((compose_file, name, value, "ignored (config)"))
            continue
        if not COMMIT_RE.match(value):
            rows.append((compose_file, name, value, "skipped: not a full commit id"))
            continue
        branch = settings.get("branch", "main")
        try:
            head = github_api(f"repos/{repo}/commits/{urllib.parse.quote(branch, safe='')}")["sha"]
            status = "identical" if head == value else github_api(
                f"repos/{repo}/compare/{value}...{head}"
            )["status"]
        except (OSError, KeyError, ValueError) as e:
            warn(f"{name}: could not read {repo}@{branch}: {e}")
            rows.append((compose_file, name, value, "error reading the repository"))
            continue
        if status == "identical":
            rows.append((compose_file, name, value, "up to date"))
            continue
        if status != "ahead":
            warn(f"{name}: {repo}@{branch} is {status} of {value[:12]} - not moved, check it by hand")
            rows.append((compose_file, name, value, f"skipped: {branch} is {status}"))
            continue
        changes.append({
            "file": compose_file,
            "name": name,
            "repo": repo_name,
            "old": value,
            "new": head,
            "kind": "internal",
            "update_type": "patch",
            "notes_url": f"https://github.com/{repo}/compare/{value}...{head}",
            "config_ref": True,
        })
        rows.append((compose_file, name, value, f"→ {head} ({branch}, commit)"))
    return changes, rows


# -------------------------------------------------------------------------- apply


def replace_image(text, old_image, new_image):
    """Swap one image reference in compose text, keeping quotes and comments intact.
    Never round-trips the YAML, which would lose every comment in compose.yml."""
    pattern = re.compile(
        r"^(\s*image:\s*[\"']?)" + re.escape(old_image) + r"([\"']?\s*(?:#.*)?)$",
        re.MULTILINE,
    )
    return pattern.subn(lambda m: f"{m[1]}{new_image}{m[2]}", text)


def replace_env(text, name, old, new):
    """Swap one environment value (`- NAME=old` or `NAME: old`), keeping quotes and comments."""
    pattern = re.compile(
        r"^(\s*(?:-\s*)?[\"']?" + re.escape(name) + r"(?:=|:\s*[\"']?))" + re.escape(old)
        + r"([\"']?\s*(?:#.*)?)$",
        re.MULTILINE,
    )
    return pattern.subn(lambda m: f"{m[1]}{new}{m[2]}", text)


def apply_change(change):
    with open(change["file"], newline="", encoding="utf-8") as f:
        text = f.read()
    if change.get("config_ref"):
        text, count = replace_env(text, change["name"], change["old"], change["new"])
        what = f"{change['name']}={change['old']}"
    else:
        text, count = replace_image(
            text, f"{change['name']}:{change['old']}", f"{change['name']}:{change['new']}"
        )
        what = f"image line for {change['name']}:{change['old']}"
    if not count:
        raise RuntimeError(f"{change['file']}: could not find {what}")
    with open(change["file"], "w", newline="", encoding="utf-8") as f:
        f.write(text)


# --------------------------------------------------------------------------- main


def load_holds():
    if not os.path.exists(HOLDS_PATH):
        return {}
    with open(HOLDS_PATH, encoding="utf-8") as f:
        return json.load(f) or {}


def load_config():
    holds = load_holds()
    if not os.path.exists(CONFIG_PATH):
        return {"ignore": [], "images": {}, "config_refs": {}, "holds": holds}
    with open(CONFIG_PATH, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return {
        "ignore": data.get("ignore") or [],
        "images": data.get("images") or {},
        "config_refs": data.get("config_refs") or {},
        "holds": holds,
    }


def warn(message):
    prefix = "::warning::" if os.environ.get("GITHUB_ACTIONS") else "WARNING: "
    print(f"{prefix}{message}", file=sys.stderr)


def check(images, config, only=None, image_filter=None):
    """Return (changes, rows): the bumps to make, and one summary row per image."""
    tag_cache, changes, rows = {}, [], []
    for compose_file, image in images:
        ref = split_image(image)
        if ref is None:
            rows.append((compose_file, image, "-", "skipped: no plain tag"))
            continue
        registry, repository, name, tag = ref
        kind = "internal" if is_internal(name) else "external"
        if only and kind != only:
            continue
        if image_filter and image_filter not in (name, name.rsplit("/", 1)[-1]):
            continue
        if name in config["ignore"]:
            rows.append((compose_file, name, tag, "ignored (config)"))
            continue
        held = config.get("holds", {}).get(name)
        if held:
            rows.append((compose_file, name, tag, f"held at {held['tag']} by @{held['by']}: {held['reason']}"))
            continue

        image_config = config["images"].get(name) or {}
        try:
            if (registry, repository) not in tag_cache:
                tag_cache[(registry, repository)] = list_tags(registry, repository)
        except (OSError, KeyError, ValueError) as e:
            warn(f"{name}: could not list tags: {e}")
            rows.append((compose_file, name, tag, "error listing tags"))
            continue

        pattern = image_config.get("tag_pattern")
        if tag_version(tag, pattern) is None:
            warn(f"{name}:{tag} is not a recognisable version - add a tag_pattern in {CONFIG_PATH}")
            rows.append((compose_file, name, tag, "skipped: unrecognised tag"))
            continue

        new = pick_latest(tag, tag_cache[(registry, repository)], pattern)
        if new is None:
            rows.append((compose_file, name, tag, "up to date"))
            continue

        repo_name = name.rsplit("/", 1)[-1]
        kind_of_update = update_type(tag, new, pattern)
        changes.append({
            "file": compose_file,
            "name": name,
            "repo": repo_name,
            "old": tag,
            "new": new,
            "kind": kind,
            "update_type": kind_of_update,
            "notes_url": f"{ORG_URL}/{repo_name}/releases/tag/{new}" if kind == "internal" else None,
        })
        rows.append((compose_file, name, tag, f"→ {new} ({kind_of_update}, {'commit' if kind == 'internal' else 'PR'})"))
    return changes, rows


def write_summary(rows, dry_run):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"## Component versions{' (dry run)' if dry_run else ''}\n\n")
        f.write("| File | Image | Current | Result |\n|---|---|---|---|\n")
        for compose_file, name, tag, result in rows:
            safe_file = neutralize_mentions(compose_file, "zwsp")
            safe_name = neutralize_mentions(name, "zwsp")
            safe_tag = neutralize_mentions(tag, "zwsp")
            safe_result = neutralize_mentions(result, "zwsp")
            f.write(f"| `{safe_file}` | `{safe_name}` | `{safe_tag}` | {safe_result} |\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="report only, don't edit compose files")
    parser.add_argument("--only", choices=("internal", "external"), help="limit to one kind of image")
    parser.add_argument("--image", help="limit to one image (e.g. 'redis' or 'swi-titiller')")
    parser.add_argument("--json", help="write the list of changes to this file")
    parser.add_argument("--notes", help="write the markdown 'What changed' for the changes to this file")
    parser.add_argument("--summary", action="store_true", help="append a table to $GITHUB_STEP_SUMMARY")
    args = parser.parse_args(argv)

    config = load_config()
    changes, rows = check(find_images(), config, args.only, args.image)
    if config["config_refs"]:
        ref_changes, ref_rows = check_config_refs(
            find_config_refs(config["config_refs"]), config, args.only, args.image
        )
        changes, rows = changes + ref_changes, rows + ref_rows

    for compose_file, name, tag, result in rows:
        print(f"{compose_file}: {name}:{tag} {result}")

    if not args.dry_run:
        for change in changes:
            apply_change(change)

    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(changes, f, indent=2)
    if args.notes:
        notes = "\n\n".join(render_notes(c, config["images"].get(c["name"]) or {}) for c in changes)
        if len(notes) > MAX_NOTES_TOTAL:  # GitHub rejects PR bodies over 65536 chars
            notes = notes[:MAX_NOTES_TOTAL] + "\n\n_… truncated._"
        with open(args.notes, "w", encoding="utf-8") as f:
            f.write(notes + "\n")
    if args.summary:
        write_summary(rows, args.dry_run)

    if not changes:
        print("Up-to-date - Nothing to change")


if __name__ == "__main__":
    main()
