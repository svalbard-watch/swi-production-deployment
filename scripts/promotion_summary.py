"""Markdown body for the promotion PRs (staging -> pre-prod, and pre-prod -> main).

Usage: promotion_summary.py [--production] <base-version.json> <head-version.json> [<baseline.json>]
                            [--rollbacks <rollbacks.json> --prod-version <version.json>
                             --prod-stack <stack.yml> --head-stack <stack.yml>]

--production marks the pre-prod -> main PR, where /name and /add-ref are no longer available.
--rollbacks (main's info/rollbacks.json) with production's version.json and stack.yml and the
PR head's stack.yml adds a "Rolled back in production" warning: for each service that
production still runs below the rolled-back version while this PR brings that version, or a
newer one, back; and for a full deployment rollback until the next normal promotion.
The text is written by polar-night-shift (scripts/polar_voice.py): plain facts, a short quote.

Compares the component versions of main (base) with pre-prod (head) and prints a table, so
reviewers see what ships without reading a raw diff. When the cycle baseline is given, also
explains which component bump decided the release number (see update-info.py).
"""

import importlib.util
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import polar_voice  # noqa: E402
import rollback  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("update_info", ROOT / "update-info.py")
update_info = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(update_info)

LEVEL_LABEL = {"major": "**major**", "minor": "minor", "patch": "patch", None: ""}


def _components(data):
    return {k: v.get("version", "") for k, v in data.get("components", {}).items()}


def _link(name, data):
    url = data.get("components", {}).get(name, {}).get("url")
    return f"[{name}]({url})" if url else name


def _tick(value):
    return f"`{value}`" if value else "-"


def _cell(text):
    return rollback.update_versions.neutralize_mentions(str(text)).replace("|", "\\|").replace("\n", " ")


def warning_lines(rows, deployment=None):
    lines = ["### ⚠ Rolled back in production", ""]
    if deployment:
        d = deployment["deployment"]
        lines += [
            f"The **full deployment** was rolled back from {d['from']} to {d['to']} in {deployment['release']} "
            f"({deployment['date']}): {_cell(deployment['reason'])}",
            "",
            "This PR brings back a newer stack.yml, settings included. Check that the problem is fixed before merging.",
            "",
        ]
    if not rows:
        return lines
    lines += [
        "Production was rolled back for these services, and this PR brings the rolled-back version, "
        "or a newer one, back. Check that the problem is fixed before merging.",
        "",
        "| Service | Image | This PR brings | Rolled back | Reason |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        lines.append(
            f"| `{r['service']}` | `{r['repository']}` | `{r['head']}` | "
            f"`{r['from']}` -> {_tick(r['to'])} in {r['release']} ({r['date']}) | {_cell(r['reason'])} |"
        )
    lines.append("")
    for r in rows:
        hint = f"- To keep `{r['service']}` back: `/hold {r['image']} {r['prod']} <reason>`."
        if r["shared"]:
            hint += " `/hold` pins the image for every service, also " + ", ".join(f"`{s}`" for s in r["shared"]) + "."
        lines.append(hint)
    return lines + [""]


def build_summary(base, head, baseline=None, production=False, warnings=None, deployment=None):
    old, new = _components(base), _components(head)
    rows = []
    for name in sorted(set(old) | set(new)):
        before, after = old.get(name), new.get(name)
        if before == after:
            continue
        if before is None:
            level, note = None, "new"
        elif after is None:
            level, note = None, "removed"
        else:
            level = update_info.classify_bump(before, after)
            note = LEVEL_LABEL[level]
        rows.append((name, before, after, note, level))

    release, name = head.get("release"), head.get("release_name", "")
    target = "production" if production else "pre-prod"
    lines = [
        f"## 🧊 Release {release}" + (f" \"{name}\"" if name else ""),
        "",
        f"polar-night-shift is getting **{release}** ready for {target}. {target.capitalize()} runs "
        f"`{base.get('release')}` today; this brings `{release}` ({head.get('release_date', 'no date')}).",
        "",
    ]
    if warnings or deployment:
        lines += warning_lines(warnings or [], deployment)

    if baseline is not None:
        deciding = [
            (n, b, a)
            for n, b, a, _, lvl in rows
            if lvl == "major" and baseline.get("components", {}).get(n)
        ]
        if deciding:
            lines += [
                "> 📈 The release number was raised to a major version by: "
                + ", ".join(f"**{n}** ({b} -> {a})" for n, b, a in deciding)
                + ".",
                "",
            ]

    if not rows:
        lines.append("No component version changes. Nothing new on the sledge this time.")
    else:
        lines += [
            f"### On the sledge: {len(rows)} component change(s)",
            "",
            "| Component | From | To | Bump |",
            "| --- | --- | --- | --- |",
        ]
        for name, before, after, note, _ in rows:
            lines.append(f"| {_link(name, head)} | {_tick(before)} | {_tick(after)} | {note} |")
    lines += ["", maintainer_help(production)]
    lines += polar_voice.footer(release)
    return "\n".join(lines) + "\n"


def maintainer_help(production):
    """Collapsed list of the PR comment commands (scripts/pr_commands.py), for maintainers."""
    where = "staging PR only" if production else "this PR"
    hold_where = "this PR (pushes to pre-prod)" if production else "this PR"
    lines = [
        "<details><summary><b>Maintainer commands</b> (devops-team: one command per comment on this PR, except `/ignore`)</summary>",
        "",
        "| Command | What it does | Works on |",
        "| --- | --- | --- |",
        "| `/ignore <image> <CVE-id or all> <reason> until YYYY-MM-DD` | Acknowledges a finding of the "
        "**Image security gate** (or every finding of the image with `all`) for this PR and re-runs the gate. "
        "`until` is optional (default 14 days, maximum 90). The gate comment shows the exact command for "
        "each finding. Several `/ignore` lines may go in one comment. | this PR |",
        f"| `/name <release name>` | Sets the release name (`release_name` in `info/version.json`), "
        f"used in the GitHub release title. | {where} |",
        f"| `/alpha` or `/beta` | Marks the cycle as a pre-release (`prerelease_type` in `info/version.json`, "
        f"for example `3.0.0-alpha2`: the next number not yet used by a release). | {where} |",
        f"| `/stable` | Clears `/alpha` or `/beta`: the cycle ships as a plain release. | {where} |",
        f"| `/add-ref` followed by a bibtex code block | Adds the BibTeX entry to `info/references.json`; "
        f"the BibTeX `note` field becomes the tag shown in the app. | {where} |",
        f"| `/hold <image> <tag> <reason>` | Pins the image at that tag in `stack.yml`; the version "
        f"updater leaves it alone. | {hold_where} |",
        f"| `/unhold <image>` | Removes the hold; the next updater run moves the image forward. | {hold_where} |",
        "",
        "Example:",
        "",
        "````",
        "/add-ref",
        "```bibtex",
        "@misc{npi_geodata,",
        "  title = {Norwegian Polar Institute Map Data and Services},",
        "  author = {Norwegian Polar Institute},",
        "  year = {2024},",
        "  url = {https://geodata.npolar.no/},",
        "  note = {map-layer}",
        "}",
        "```",
        "````",
    ]
    if production:
        lines += [
            "",
            "`/name`, `/alpha`, `/beta`, `/stable` and `/add-ref` change files on the PR branch. "
            "`pre-prod` is frozen at this stage, "
            "so run them on the `staging/*` PR instead.",
        ]
    lines += ["", "</details>"]
    return "\n".join(lines)


VALUE_FLAGS = ("--rollbacks", "--prod-version", "--prod-stack", "--head-stack")


def main(argv):
    args, options, production = [], {}, False
    rest = iter(argv[1:])
    for arg in rest:
        if arg == "--production":
            production = True
        elif arg in VALUE_FLAGS:
            options[arg] = next(rest, None)
        else:
            args.append(arg)
    if len(args) not in (2, 3) or None in options.values():
        print(__doc__, file=sys.stderr)
        return 2
    base, head = (json.loads(Path(p).read_text(encoding="utf-8")) for p in args[:2])
    baseline = json.loads(Path(args[2]).read_text(encoding="utf-8")) if len(args) == 3 else None
    warnings = deployment = None
    if len(options) == len(VALUE_FLAGS):
        texts = {flag: Path(path).read_text(encoding="utf-8") for flag, path in options.items()}
        events, prod, new = json.loads(texts["--rollbacks"]), texts["--prod-stack"], texts["--head-stack"]
        warnings = rollback.rollback_warnings(events, prod, new, rollback.update_versions.load_config()["images"])
        if new != prod:
            deployment = rollback.active_deployment_rollback(events, json.loads(texts["--prod-version"])["release"])
    sys.stdout.write(build_summary(base, head, baseline, production, warnings, deployment))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
