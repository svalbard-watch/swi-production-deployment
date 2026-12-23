#!/usr/bin/env python3
"""Roll production back: one service, several services, or the full deployment.

Used by .github/workflows/rollback-component.yml (prepare), rollback-merge.yml (merge-check)
and release-flow.yml (notes, realign). Every command works on the checkout in the current
directory.

  rollback.py prepare --service NAME [--version TAG] [--also "NAME[=TAG], ..."]
                      --reason TEXT --actor LOGIN --releases-dir DIR
                      [--today YYYY-MM-DD] [--dry-run] [--github-output FILE] [--body-file FILE]
      On a checkout of main: pin the service, and the ones in --also, at an older tag in
      stack.yml, refresh info/version.json, set its release to the next patch of main's, and
      append the rollback to info/rollbacks.json. Without a tag, a service goes back to the
      newest older tag it had in DIR, which holds one <release>.yml per release/* branch (its
      stack.yml). All or nothing: one refused service refuses the rollback.
      --dry-run checks everything and prints the change, but writes nothing.
  rollback.py prepare --service "full deployment" [--version X.Y.Z] ...
      The same, but the whole stack.yml (tags and settings) goes back to the one of release
      X.Y.Z. Without a release: the newest older one that differs from production and does not
      bring back a version that production was already rolled back from.
  rollback.py notes --version X.Y.Z
      The GitHub release notes of a rollback release, from info/rollbacks.json.
  rollback.py realign --rollback-release X.Y.Z [--github-output FILE]
      On a checkout of the active staging branch, after the rollback release: the cycle
      baseline now starts at X.Y.Z, and the placeholder release is the next patch, unless a
      component bump on the branch decides more. Prints the branch's new name.
  rollback.py merge-check PR_JSON REVIEWS_JSON PERMISSIONS_JSON CHECKS_JSON --author LOGIN
                          [--github-output FILE]
      For rollback-merge.yml: may this rollback PR be merged now? Prints what is missing,
      or "ready", and writes ready=true|false. The JSON files are the GitHub API answers
      (pull request, its reviews, {login: permission}, `gh pr checks --json name,bucket`).

A service rollback changes only the named services: another service that uses the same image
keeps its tag.

Exit status: 0 done, 3 the rollback is refused (the message says why), 1 anything else.
"""

import argparse
import datetime
import difflib
import importlib.util
import json
import re
import sys
import urllib.error
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))
import polar_voice  # noqa: E402
import update_versions  # noqa: E402
from pr_commands import TAG, set_service_tag  # noqa: E402
from scan_images import repository  # noqa: E402

_spec = importlib.util.spec_from_file_location("update_info", ROOT / "update-info.py")
update_info = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(update_info)

STACK_PATH = "stack.yml"
VERSION_PATH = "info/version.json"
ROLLBACKS_PATH = "info/rollbacks.json"
FULL = "full deployment"  # the --service value (a space: never a service name)
VARIABLE = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)")
RELEASE_NAME = re.compile(r"^v?(?P<num>\d+\.\d+\.\d+)(?P<qualifier>.*)$")


class RollbackError(Exception):
    """The rollback is refused; the message says why, for the person who asked."""


# ---- reading the stack -----------------------------------------------------------------


def service_images(stack_text):
    """Service name -> image reference as written (None when the service has no image)."""
    data = yaml.safe_load(stack_text) or {}
    return {name: (svc or {}).get("image") for name, svc in (data.get("services") or {}).items()}


def tag_of(image):
    """The tag of an image reference, or None if it is pinned by digest or has no tag."""
    parts = update_versions.split_image(image)
    return parts[3] if parts else None


def release_key(name):
    """Sort key of a release name: by X.Y.Z, and 2.0.8-alpha1 before 2.0.8."""
    match = RELEASE_NAME.match(name)
    if not match:
        return ((-1,), 0, name)
    numbers = tuple(int(x) for x in match["num"].split("."))
    return (numbers, 0 if match["qualifier"] else 1, match["qualifier"])


def is_older(candidate, current, pattern=None):
    """True when `candidate` is a tag of the same kind as `current` and strictly older."""
    if not pattern and not update_versions.is_same_shape(current, candidate):
        return False
    old, new = update_versions.tag_version(candidate, pattern), update_versions.tag_version(current, pattern)
    return old is not None and new is not None and old < new


def default_version(service, repo, current, releases, pattern=None):
    """Newest older tag of the service in the past releases ({release name: stack text}),
    walking back from the newest release: the last one that ran something older. Releases
    where the service did not exist, or used another image, are skipped."""
    for name in sorted(releases, key=release_key, reverse=True):
        try:
            image = service_images(releases[name]).get(service)
        except yaml.YAMLError:
            continue
        if not isinstance(image, str) or repository(image) != repo:
            continue
        tag = tag_of(image)
        if tag and is_older(tag, current, pattern):
            return tag
    return None


def read_releases(directory):
    """{release name: stack text} from a directory of <release>.yml files."""
    if not directory or not Path(directory).is_dir():
        return {}
    return {p.stem: p.read_text(encoding="utf-8") for p in sorted(Path(directory).glob("*.yml"))}


# ---- prepare ---------------------------------------------------------------------------


def write_text(path, text):
    """Write with LF line ends on every platform (the repository is LF)."""
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def read_json(path, default):
    p = Path(path)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def write_rollbacks(entries):
    write_text(ROLLBACKS_PATH, json.dumps(entries, indent=2) + "\n")


def _images(stack_text):
    """service_images, or None when the text is not YAML."""
    try:
        return service_images(stack_text)
    except yaml.YAMLError:
        return None


def parse_targets(service, version, also):
    """[(service, tag or "")] from the dispatch inputs; `also` is "name, name=tag"."""
    targets = [(service, version.strip())]
    for item in re.split(r"[,\s]+", also.strip()):
        if item:
            name, _, tag = item.partition("=")
            targets.append((name, tag))
    names = [name for name, _ in targets]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise RollbackError("Named more than once: " + ", ".join(f"`{n}`" for n in twice) + ".")
    return targets


def _check_exists(image, list_tags):
    registry, path, name, tag = update_versions.split_image(image)
    try:
        tags = list_tags(registry, path)
    except urllib.error.URLError as error:
        raise RollbackError(f"Could not check `{name}:{tag}` in the registry ({error}).") from error
    if tag not in tags:
        raise RollbackError(f"`{image}` does not exist in the registry.")


def _read_stack(reason):
    if not Path(STACK_PATH).exists():
        raise RollbackError(
            "There is no stack.yml on this branch: production still runs the 2.0.9 compose.yml. "
            "A rollback needs the 3.0.0 stack."
        )
    if not reason.strip():
        raise RollbackError("Give a reason: it goes into the PR, the release notes and info/rollbacks.json.")
    return Path(STACK_PATH).read_bytes().decode("utf-8")


def _result(old_text, new_text, changes, notes, reason, actor, today, deployment=None):
    current = read_json(VERSION_PATH, {}).get("release", "0.0.0")
    release = update_info.bump_release_version(current, "patch")
    event = {
        "release": release,
        "date": today.isoformat(),
        "reason": reason.strip(),
        "actor": actor,
        "deployment": deployment and {"from": current, "to": deployment},
        "services": changes,
    }
    if deployment:
        slug, what = f"deployment-{deployment}", f"the full deployment to {deployment}"
    elif len(changes) == 1:
        slug = f"{changes[0]['service']}-{changes[0]['to']}"
        what = f"{changes[0]['service']} to {changes[0]['to']}"
    else:
        slug, what = f"{release}-{len(changes)}-services", ", ".join(c["service"] for c in changes)
    diff = difflib.unified_diff(
        old_text.splitlines(keepends=True), new_text.splitlines(keepends=True), STACK_PATH, STACK_PATH
    )
    return {
        "event": event,
        "stack_text": new_text,
        "diff": "".join(diff),
        "notes": notes,
        "branch": f"rollback/{slug}",
        "title": f"Rollback {what} ({release})",
    }


def _service_change(service, version, images, config, releases, list_tags):
    """The checked change of one service: {service, image, repository, from, to}."""
    if service not in images:
        raise RollbackError(f"Unknown service `{service}`. Services in the stack: " + ", ".join(f"`{s}`" for s in images) + ".")
    image = images[service]
    if not isinstance(image, str):
        raise RollbackError(f"`{service}` has no image in the stack.")
    current = tag_of(image)
    if current is None:
        raise RollbackError(f"`{service}` runs `{image}`, which is pinned by digest or has no tag: change it by hand.")
    repo = repository(image)
    pattern = (config["images"].get(repo) or {}).get("tag_pattern")
    if version and not TAG.match(version):
        raise RollbackError(f"`{version}` is not an image tag.")
    target = version or default_version(service, repo, current, releases, pattern)
    if target is None:
        raise RollbackError(
            f"No release before this one ran an older `{repo}` for `{service}` (prod runs `{current}`). "
            "Give the tag to roll back to."
        )
    if not is_older(target, current, pattern):
        raise RollbackError(
            f"`{target}` is not older than production's `{current}` for `{service}` (same kind of tag, lower version). "
            "A rollback only goes back; a newer tag goes through the staging cycle."
        )
    _check_exists(f"{repo}:{target}", list_tags)
    return {"service": service, "image": repo.rsplit("/", 1)[-1], "repository": repo, "from": current, "to": target}


def plan(targets, reason, actor, today, releases, list_tags=update_versions.list_tags):
    """Check the rollback of these [(service, tag or "")] against the checkout and return what
    it changes (nothing written). One refused service refuses them all."""
    stack_text = _read_stack(reason)
    images = service_images(stack_text)
    config = update_versions.load_config()
    changes, refused = [], []
    for service, version in targets:
        try:
            changes.append(_service_change(service, version, images, config, releases, list_tags))
        except RollbackError as error:
            refused.append(str(error))
    if refused:
        raise RollbackError(" ".join(refused))

    new_text, expected = stack_text, dict(images)
    for c in changes:
        new_text, old = set_service_tag(new_text, c["service"], c["to"])
        expected[c["service"]] = f"{c['repository']}:{c['to']}"
        if old is None or _images(new_text) != expected:
            raise RollbackError(f"Could not find the image line of `{c['service']}` in stack.yml: change it by hand.")

    notes, named = [], {c["service"] for c in changes}
    for repo in dict.fromkeys(c["repository"] for c in changes):
        held = config["holds"].get(repo)
        if held:
            notes.append(
                f"`{repo.rsplit('/', 1)[-1]}` is held at `{held['tag']}` on the staging side ({held['reason']}). "
                "The hold is not changed by this rollback."
            )
        shared = sorted(s for s, i in images.items() if s not in named and isinstance(i, str) and repository(i) == repo)
        if shared:
            notes.append(
                f"Also uses `{repo}` and keeps its tag: " + ", ".join(f"`{s}`" for s in shared) + ". "
                "info/version.json keeps one version per image, so it may still show the other tag."
            )
    return _result(stack_text, new_text, changes, notes, reason, actor, today)


def _deployment_changes(before, after):
    """The services whose image differs between two stacks; None for a service not there."""

    def label(image, repo):
        if not isinstance(image, str):
            return None
        return (tag_of(image) if repository(image) == repo else None) or image

    changes = []
    for service in sorted(set(before) | set(after)):
        old, new = before.get(service), after.get(service)
        if old == new:
            continue
        repo = repository(old or new)
        changes.append({
            "service": service, "image": repo.rsplit("/", 1)[-1], "repository": repo,
            "from": label(old, repo), "to": label(new, repo),
        })
    return changes


def plan_deployment(version, reason, actor, today, releases, list_tags=update_versions.list_tags):
    """Like plan, for the whole stack.yml of a past release."""
    stack_text = _read_stack(reason)
    data = read_json(VERSION_PATH, {})
    current = data.get("release", "0.0.0") + (f"-{data['prerelease_type']}" if data.get("prerelease_type") else "")
    patterns = update_versions.load_config()["images"]
    events = read_json(ROLLBACKS_PATH, [])
    older = [
        name for name in sorted(releases, key=release_key, reverse=True)
        if release_key(name) < release_key(current) and _images(releases[name])
    ]
    if version:
        if version not in older:
            raise RollbackError(
                f"`{version}` is not a past release with a stack.yml. Available: "
                + (", ".join(f"`{n}`" for n in older) or "none") + ". "
                "A release on the old compose.yml layout (2.0.9 and before) cannot be restored by a PR: "
                "Dokploy has to be pointed at its release/* branch by hand."
            )
        target = version
    else:
        # After a full rollback, go further back than where it went: the releases above that
        # one are what production was taken off, even when only their settings differ.
        active = active_deployment_rollback(events, data.get("release"))
        below = [n for n in older if not active or release_key(n) < release_key(active["deployment"]["to"])]
        target = next(
            (n for n in below if releases[n] != stack_text and not rollback_warnings(events, stack_text, releases[n], patterns)),
            None,
        )
        if target is None:
            raise RollbackError("No earlier release has a different stack.yml that is safe to go back to. Give the release in `version`.")
    new_text = releases[target]
    if new_text == stack_text:
        raise RollbackError(f"Production already runs the stack.yml of `{target}`: nothing to roll back.")

    before, after = service_images(stack_text), service_images(new_text)
    for image in dict.fromkeys(i for s, i in after.items() if i != before.get(s) and isinstance(i, str) and tag_of(i)):
        _check_exists(image, list_tags)

    notes = [
        f"The whole stack.yml goes back to {target}: image tags and settings. The environment variables in "
        "Dokploy and the data in the volumes are not rolled back."
    ]
    missing = sorted(set(VARIABLE.findall(new_text)) - set(VARIABLE.findall(stack_text)))
    if missing:
        notes.append(
            f"{target} uses variables that production's stack does not: " + ", ".join(f"`{v}`" for v in missing)
            + ". Check that they are still set in Dokploy before merging."
        )
    again = rollback_warnings(events, stack_text, new_text, patterns)
    if again:
        notes.append(
            f"{target} brings back a version that production was rolled back from: "
            + ", ".join(f"`{r['service']}` `{r['head']}`" for r in again) + "."
        )
    return _result(stack_text, new_text, _deployment_changes(before, after), notes, reason, actor, today, target)


def apply(result, today):
    """Write the rollback into the checkout: stack.yml, info/version.json, info/rollbacks.json."""
    Path(STACK_PATH).write_bytes(result["stack_text"].encode("utf-8"))
    update_info.update_version_json(update_info.extract_versions_from_compose())
    data = read_json(VERSION_PATH, {})
    data.update(release=result["event"]["release"], release_date=today.isoformat(), prerelease_type=None)
    write_text(VERSION_PATH, json.dumps(data, indent=2))  # same format as update-info.py
    write_rollbacks(read_json(ROLLBACKS_PATH, []) + [result["event"]])


def _scope(event):
    """What an event rolled back, for a sentence or a heading."""
    if event["deployment"]:
        return "the full deployment"
    if len(event["services"]) == 1:
        return f"`{event['services'][0]['service']}`"
    return f"{len(event['services'])} services"


def pr_body(result):
    e = result["event"]
    reason = update_versions.neutralize_mentions(e["reason"])
    lines = [
        f"## ⏪ Rollback of {_scope(e)} in production",
        "",
        f"polar-night-shift prepared this rollback for @{e['actor']}.",
        "",
    ]
    if e["deployment"]:
        lines += [f"Production goes from **{e['deployment']['from']}** back to the stack of **{e['deployment']['to']}**.", ""]
    if e["services"]:
        lines += ["| Service | Image | Production now | Rolls back to |", "| --- | --- | --- | --- |"]
        for c in e["services"]:
            now, to = (f"`{v}`" if v else "not deployed" for v in (c["from"], c["to"]))
            lines.append(f"| `{c['service']}` | `{c['repository']}` | {now} | {to} |")
    else:
        lines.append("No image changes: only settings in stack.yml go back.")
    lines += [
        "",
        f"**Reason:** {reason}",
        "",
        f"Merging this releases **{e['release']}** straight from `main`, without a staging cycle.",
    ]
    for note in result["notes"]:
        lines += ["", f"> {note}"]
    lines += [
        "",
        "### Fast lane",
        "",
        "- The smoke test, `run-script` and the **Image security gate** still run. An older image may carry "
        "known CVEs: acknowledge them with `/ignore` when the rollback is still the safer choice.",
        "- One approval from a maintainer is enough: polar-night-shift merges once every required check is green.",
        f"- After the merge, the active staging branch moves to the next patch after {e['release']}. "
        "The promotion PRs warn while it still carries what was rolled back.",
    ]
    lines += polar_voice.footer(e["release"], mood="steady")
    return "\n".join(lines) + "\n"


def write_outputs(path, values):
    if not path:
        return
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        for key, value in values.items():
            f.write(f"{key}={value}\n")


# ---- notes and realign -----------------------------------------------------------------


def release_notes(events, version):
    """Release notes for a rollback release, or None if no rollback has that release."""
    for e in reversed(events):
        if e["release"] != version:
            continue
        signed = f"{e['reason']} (by {e['actor']}, {e['date']})."
        changes = [
            f"{c['service']} ({c['repository']}) {c['from'] or 'not deployed'} -> {c['to'] or 'not deployed'}"
            for c in e["services"]
        ]
        if e["deployment"]:
            head = f"Rollback of the full deployment {e['deployment']['from']} -> {e['deployment']['to']}: {signed}"
        elif len(changes) == 1:
            return f"Rollback of {changes[0]}: {signed}"
        else:
            head = f"Rollback of {len(changes)} services: {signed}"
        return "\n".join([head] + ([""] if changes else []) + [f"- {c}" for c in changes])
    return None


# ---- what a promotion would undo (promotion_summary.py) --------------------------------


def _at_or_above(tag, ref, pattern=None):
    """True when `tag` is the same kind of tag as `ref` and not older."""
    return tag == ref or is_older(ref, tag, pattern)


def rollback_warnings(events, prod_stack, head_stack, patterns):
    """One row per service whose rollback the head would undo: production still runs below
    the version that was rolled back, and the head brings it (or newer) back. Only the
    latest rollback of each service counts."""
    prod, head = service_images(prod_stack), service_images(head_stack)
    latest = {}
    for event in events:
        for change in event["services"]:
            latest[change["service"]] = dict(change, **{k: event[k] for k in ("release", "date", "reason")})
    rows = []
    for service, c in latest.items():
        images = (head.get(service), prod.get(service))
        repo = c["repository"]
        if c["from"] is None or any(not isinstance(i, str) or repository(i) != repo for i in images):
            continue
        head_tag, prod_tag = map(tag_of, images)
        if head_tag is None or prod_tag is None:
            continue
        pattern = (patterns.get(repo) or {}).get("tag_pattern")
        if _at_or_above(head_tag, c["from"], pattern) and is_older(prod_tag, c["from"], pattern):
            shared = sorted(s for s, i in head.items() if s != service and isinstance(i, str) and repository(i) == repo)
            rows.append(dict(c, head=head_tag, prod=prod_tag, shared=shared))
    return rows


def active_deployment_rollback(events, prod_release):
    """The full rollback production still runs on, or None: the latest one with nothing but
    rollbacks released since. A normal promotion ends it."""
    by_release = {e["release"]: e for e in events}
    release = prod_release
    while release in by_release:
        if by_release[release]["deployment"]:
            return by_release[release]
        major, minor, patch = update_info.parse_semver(release)
        release = f"{major}.{minor}.{patch - 1}"
    return None


def realign(rollback_release):
    """Re-anchor the active staging branch after a rollback release; returns its new name."""
    version_data = read_json(VERSION_PATH, None)
    if version_data is None:
        raise RollbackError(f"No {VERSION_PATH} on this branch.")
    if update_info.load_baseline() is None:
        update_info.write_baseline(version_data)
    baseline = update_info.load_baseline()
    baseline["release"] = rollback_release
    baseline.pop("prerelease", None)  # the rollback release has a number of its own
    write_text(update_info.BASELINE_PATH, json.dumps(baseline, indent=2))  # as update-info.py writes it
    placeholder = update_info.bump_release_version(rollback_release, "patch")
    version_data["release"] = placeholder
    write_text(VERSION_PATH, json.dumps(version_data, indent=2))
    update_info.update_version_json(update_info.extract_versions_from_compose())
    return f"staging/{placeholder}"


# ---- merge-check (rollback-merge.yml) --------------------------------------------------

REQUIRED_CHECKS = ("smoke-test", "run-script", "Image security gate")  # the Main ruleset's
MERGERS = ("admin", "maintain")  # the devops-team's access, as for /ignore


def merge_problems(pr, reviews, permissions, checks, author):
    """What stops the App from merging this rollback PR now; empty when it may merge."""
    head = pr.get("head") or {}
    if not str(head.get("ref", "")).startswith("rollback/"):
        return ["not a rollback/* branch"]
    if (head.get("repo") or {}).get("full_name") != ((pr.get("base") or {}).get("repo") or {}).get("full_name"):
        return ["the branch is not in this repository"]
    problems = []
    if pr.get("state") != "open" or pr.get("draft"):
        problems.append("the PR is not open and ready for review")
    if (pr.get("base") or {}).get("ref") != "main":
        problems.append("the PR does not target main")
    if (pr.get("user") or {}).get("login") != author:
        problems.append(f"the PR was not opened by {author}")
    if "rollback" not in [label.get("name") for label in pr.get("labels") or []]:
        problems.append("the PR has no `rollback` label")

    latest = {}
    for review in reviews:  # in API order: oldest first; a later verdict replaces an earlier one
        if review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[(review.get("user") or {}).get("login")] = review
    if any(r["state"] == "CHANGES_REQUESTED" for r in latest.values()):
        problems.append("changes were requested")
    approvers = [
        login for login, r in latest.items()
        if r["state"] == "APPROVED" and r.get("commit_id") == head.get("sha") and permissions.get(login) in MERGERS
    ]
    if not approvers:
        problems.append("no approval on the latest commit from a maintainer")

    buckets = {}
    for check in checks:
        buckets.setdefault(check.get("name"), []).append(check.get("bucket"))
    for name in REQUIRED_CHECKS:
        if "pass" not in buckets.get(name, []):
            problems.append(f"`{name}` has not passed")
    failed = sorted(n for n, b in buckets.items() if "fail" in b or "cancel" in b)
    if failed:
        problems.append("failed checks: " + ", ".join(f"`{n}`" for n in failed))
    return problems


# ---- command line ----------------------------------------------------------------------


def main(argv=None, list_tags=update_versions.list_tags):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--service", required=True)
    p.add_argument("--version", default="")
    p.add_argument("--also", default="")
    p.add_argument("--reason", required=True)
    p.add_argument("--actor", required=True)
    p.add_argument("--releases-dir", default="")
    p.add_argument("--today", type=datetime.date.fromisoformat, default=datetime.date.today())
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--github-output", default="")
    p.add_argument("--body-file", default="")
    n = sub.add_parser("notes")
    n.add_argument("--version", required=True)
    r = sub.add_parser("realign")
    r.add_argument("--rollback-release", required=True)
    r.add_argument("--github-output", default="")
    m = sub.add_parser("merge-check")
    for name in ("pr", "reviews", "permissions", "checks"):
        m.add_argument(name)
    m.add_argument("--author", required=True)
    m.add_argument("--github-output", default="")
    args = parser.parse_args(argv)

    try:
        if args.command == "prepare":
            rest = (args.reason, args.actor, args.today, read_releases(args.releases_dir), list_tags)
            if args.service == FULL:
                if args.also.strip():
                    raise RollbackError("A full deployment rollback takes no other services: leave `also` empty.")
                result = plan_deployment(args.version.strip(), *rest)
            else:
                result = plan(parse_targets(args.service, args.version, args.also), *rest)
            body = pr_body(result)
            if args.body_file:
                write_text(args.body_file, body)
            if not args.dry_run:
                apply(result, args.today)
            print(("Dry run: nothing written.\n\n" if args.dry_run else "") + result["diff"])
            print(body)
            write_outputs(
                args.github_output,
                {"branch": result["branch"], "release": result["event"]["release"], "title": result["title"]},
            )
            return 0
        if args.command == "notes":
            text = release_notes(read_json(ROLLBACKS_PATH, []), args.version)
            if text is None:
                raise RollbackError(f"No rollback recorded for release {args.version} in {ROLLBACKS_PATH}.")
            print(text)
            return 0
        if args.command == "merge-check":
            loaded = [json.loads(Path(f).read_text(encoding="utf-8")) for f in (args.pr, args.reviews, args.permissions, args.checks)]
            problems = merge_problems(*loaded, author=args.author)
            print("ready" if not problems else "Not merged yet: " + "; ".join(problems) + ".")
            write_outputs(args.github_output, {"ready": "false" if problems else "true"})
            return 0
        name = realign(args.rollback_release)
        print(name)
        write_outputs(args.github_output, {"branch": name})
        return 0
    except RollbackError as error:
        print(f"Refused: {error}")
        return 3


if __name__ == "__main__":
    sys.exit(main())
