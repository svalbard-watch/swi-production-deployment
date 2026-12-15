"""The voice of polar-night-shift in the texts the bots write (promotion PRs, gate comment).

The facts, tables and commands stay plain. This only adds a short quote and a sign-off at the
end. Two moods: "playful" for good news and promotions, "steady" when something failed: a
failure gets a calm word, never a joke about the problem.

The quote is chosen from a key (a release number, a date), so a PR keeps the same quote while
its key does not change, and the next one gets another.
"""

QUOTES = {
    "playful": (
        "The sun is on holiday until February. The night shift is not.",
        "No polar bears were disturbed during this release.",
        "Night shift log: coffee hot, images pinned, aurora optional.",
        "Shipping software at 78°N: slightly colder, equally exciting.",
        "Fresh images, freshly scanned, served chilled.",
        "Somewhere a walrus reviewed this. He says it looks fine.",
        "Every tag pinned, every service fed. The reindeer approve.",
        "It is dark outside, but the dashboards are glowing.",
    ),
    "steady": (
        "No panic: we fix the ice before anyone walks on it.",
        "Better a red check here than a cold surprise in production.",
        "One finding at a time. The night is long, there is time.",
        "Upstream will patch it. Until then the door stays shut and the cocoa stays warm.",
        "A closed gate is the gate doing its job.",
        "It's dark outside and CVEs keep finding us.",
    ),
}
SIGNATURE = "polar-night-shift"


def pick(key, mood="playful"):
    """The quote for this key: the same key always gives the same quote."""
    quotes = QUOTES[mood]
    return quotes[sum(ord(c) for c in str(key)) % len(quotes)]


def footer(key, mood="playful"):
    """Markdown lines that end a bot text: a rule, then the quote signed by the night shift."""
    return ["", "---", f"<sub>🐻‍❄️ <i>{pick(key, mood)}</i> · {SIGNATURE}</sub>"]
