#!/usr/bin/env python3
"""Roll back one service of production to an older image tag.

Used by .github/workflows/rollback-component.yml (prepare) and release-flow.yml (notes,
realign). Every command works on the checkout in the current directory.

  rollback.py prepare --service NAME [--version TAG] --reason TEXT --actor LOGIN
                      --releases-dir DIR [--today YYYY-MM-DD] [--dry-run]
                      [--github-output FILE] [--body-file FILE]
      On a checkout of main: pin the service's image at TAG in stack.yml, refresh
      info/version.json, set its release to the next patch of main's, and append the entry
      to info/rollbacks.json. Without --version, TAG is the newest older tag of the service
      found in DIR, which holds one <release>.yml per release/* branch (its stack.yml).
      --dry-run checks everything and prints the change, but writes nothing.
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

Only the given service changes: another service that uses the same image keeps its tag.

Exit status: 0 done, 3 the rollback is refused (the message says why), 1 anything else.
"""

import argparse
import datetime
import difflib
import importlib.util
import json
import re
import sys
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


def plan(service, version, reason, actor, today, releases, list_tags=update_versions.list_tags):
    """Check the rollback against the checkout and return what it changes (nothing written)."""
    if not Path(STACK_PATH).exists():
        raise RollbackError(
            "There is no stack.yml on this branch: production still runs the 2.0.9 compose.yml. "
            "Rolling back one service needs the 3.0.0 stack."
        )
    if not reason.strip():
        raise RollbackError("Give a reason: it goes into the PR, the release notes and info/rollbacks.json.")
    stack_text = Path(STACK_PATH).read_bytes().decode("utf-8")
    images = service_images(stack_text)
    if service not in images:
        raise RollbackError(f"Unknown service `{service}`. Services in the stack: " + ", ".join(f"`{s}`" for s in images) + ".")
    image = images[service]
    if not isinstance(image, str):
        raise RollbackError(f"`{service}` has no image in the stack.")
    current = tag_of(image)
    if current is None:
        raise RollbackError(f"`{service}` runs `{image}`, which is pinned by digest or has no tag: change it by hand.")
    repo = repository(image)
    config = update_versions.load_config()
    pattern = (config["images"].get(repo) or {}).get("tag_pattern")

    if version:
        if not TAG.match(version):
            raise RollbackError(f"`{version}` is not an image tag.")
        target = version
    else:
        target = default_version(service, repo, current, releases, pattern)
        if target is None:
            raise RollbackError(
                f"No release before this one ran an older `{repo}` for `{service}` (prod runs `{current}`). "
                "Give the tag to roll back to in `version`."
            )
    if not is_older(target, current, pattern):
        raise RollbackError(
            f"`{target}` is not older than production's `{current}` for `{service}` (same kind of tag, lower version). "
            "A rollback only goes back; a newer tag goes through the staging cycle."
        )
    registry, path, _, _ = update_versions.split_image(image)
    if target not in list_tags(registry, path):
        raise RollbackError(f"`{repo}:{target}` does not exist in the registry.")

    new_text, old = set_service_tag(stack_text, service, target)
    after = service_images(new_text)
    expected = dict(images, **{service: f"{repo}:{target}"})
    if old is None or after != expected:
        raise RollbackError(f"Could not find the image line of `{service}` in stack.yml: change it by hand.")

    notes = []
    held = config["holds"].get(repo)
    if held:
        notes.append(
            f"`{repo.rsplit('/', 1)[-1]}` is held at `{held['tag']}` on the staging side ({held['reason']}). "
            "The hold is not changed by this rollback."
        )
    shared = sorted(s for s, i in images.items() if s != service and isinstance(i, str) and repository(i) == repo)
    if shared:
        notes.append(
            "Also uses this image and keeps its tag: " + ", ".join(f"`{s}`" for s in shared) + ". "
            "info/version.json keeps one version per image, so it may still show the other tag."
        )

    release = update_info.bump_release_version(read_json(VERSION_PATH, {}).get("release", "0.0.0"), "patch")
    entry = {
        "service": service,
        "image": repo.rsplit("/", 1)[-1],
        "repository": repo,
        "from": current,
        "to": target,
        "release": release,
        "date": today.isoformat(),
        "reason": reason.strip(),
        "actor": actor,
    }
    diff = "".join(
        difflib.unified_diff(
            stack_text.splitlines(keepends=True), new_text.splitlines(keepends=True), STACK_PATH, STACK_PATH
        )
    )
    return {
        "entry": entry,
        "stack_text": new_text,
        "diff": diff,
        "notes": notes,
        "branch": f"rollback/{service}-{target}",
        "title": f"Rollback {service} to {target} ({release})",
    }


def apply(result, today):
    """Write the rollback into the checkout: stack.yml, info/version.json, info/rollbacks.json."""
    Path(STACK_PATH).write_bytes(result["stack_text"].encode("utf-8"))
    update_info.update_version_json(update_info.extract_versions_from_compose())
    data = read_json(VERSION_PATH, {})
    data.update(release=result["entry"]["release"], release_date=today.isoformat(), prerelease_type=None)
    write_text(VERSION_PATH, json.dumps(data, indent=2))  # same format as update-info.py
    write_rollbacks(read_json(ROLLBACKS_PATH, []) + [result["entry"]])


def pr_body(result):
    e = result["entry"]
    reason = update_versions.neutralize_mentions(e["reason"])
    lines = [
        f"## ⏪ Rollback of `{e['service']}` in production",
        "",
        f"polar-night-shift prepared this rollback for @{e['actor']}.",
        "",
        "| Service | Image | Production now | Rolls back to |",
        "| --- | --- | --- | --- |",
        f"| `{e['service']}` | `{e['repository']}` | `{e['from']}` | `{e['to']}` |",
        "",
        f"**Reason:** {reason}",
        "",
        f"Merging this releases **{e['release']}** straight from `main`, without a staging cycle.",
    ]
    if result["notes"]:
        lines += [""] + [f"> {n}" for n in result["notes"]]
    lines += [
        "",
        "### Fast lane",
        "",
        "- The smoke test, `run-script` and the **Image security gate** still run. An older image may carry "
        "known CVEs: acknowledge them with `/ignore` when the rollback is still the safer choice.",
        "- One approval from a maintainer is enough: polar-night-shift merges once every required check is green.",
        f"- After the merge, the active staging branch moves to the next patch after {e['release']}. "
        "The promotion PRs warn while it still carries the rolled-back tag.",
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


def release_notes(entries, version):
    """Release notes for a rollback release, or None if no entry has that release."""
    for e in reversed(entries):
        if e.get("release") == version:
            return (
                f"Rollback of {e['service']} ({e['repository']}) {e['from']} -> {e['to']}: {e['reason']} "
                f"(by {e['actor']}, {e['date']})."
            )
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
            result = plan(
                args.service, args.version.strip(), args.reason, args.actor, args.today,
                read_releases(args.releases_dir), list_tags,
            )
            body = pr_body(result)
            if args.body_file:
                write_text(args.body_file, body)
            if not args.dry_run:
                apply(result, args.today)
            print(("Dry run: nothing written.\n\n" if args.dry_run else "") + result["diff"])
            print(body)
            write_outputs(
                args.github_output,
                {"branch": result["branch"], "release": result["entry"]["release"], "title": result["title"]},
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
