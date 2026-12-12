# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Anchor test for the guided tour. Run: ``uv run src/test_tour_anchors.py``.

tour.js spotlights elements by CSS selector (``qs(".rcp-asof")``, ``openDetails(".toc")``...).
If a template, build.py or rcp-semsearch.js renames one of those classes or ids, the tour
silently loses a step. This test extracts every selector tour.js uses and checks each class
and id still appears in the code that produces the markup. Static on purpose: it needs no
built site, no corpus and no browser. Written with Claude Code.
"""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parent

# Files that emit the markup the tour points at.
PRODUCERS = ["index.html", "rcp.html", "build.py", "rcp-semsearch.js", "app-init.js"]

# Selector arguments of the DOM helpers tour.js calls.
SELECTOR_CALL = re.compile(
    r"\b(?:qs|openDetails|querySelector|querySelectorAll|closest|getElementById)\(\s*\"([^\"]+)\""
)


def tour_selectors(js: str) -> set[str]:
    return set(SELECTOR_CALL.findall(js))


def anchors(selector: str) -> list[tuple[str, str]]:
    """Return [("class"|"id", name)] for a selector, e.g. "main.rcp[data-cis]" -> [("class", "rcp")]."""
    out = [("class", m) for m in re.findall(r"\.([A-Za-z_][\w-]*)", selector)]
    out += [("id", m) for m in re.findall(r"#([A-Za-z_][\w-]*)", selector)]
    return out


def missing_anchors(js: str, producer_text: str) -> list[str]:
    missing = []
    for sel in sorted(tour_selectors(js)):
        for kind, name in anchors(sel):
            if name.startswith("tour-"):
                continue  # added by tour.js itself (e.g. .tour-pulse)
            if kind == "id":
                found = re.search(rf"id=[\"']{re.escape(name)}[\"']", producer_text)
            else:
                found = re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", producer_text)
            if not found:
                missing.append(f"{sel} ({kind} {name})")
    return missing


def test_selector_extraction():
    js = 'qs("#q"); openDetails(".toc"); x.closest(".semsearch-hit-link"); qs("main.rcp[data-cis]")'
    assert tour_selectors(js) == {"#q", ".toc", ".semsearch-hit-link", "main.rcp[data-cis]"}
    assert anchors("main.rcp[data-cis]") == [("class", "rcp")]
    assert anchors("#results a") == [("id", "results")]
    print("ok  test_selector_extraction")


def test_detects_renamed_anchor():
    js = 'qs(".rcp-asof"); qs("#q")'
    assert missing_anchors(js, '<p class="rcp-asof"></p><input id="q">') == []
    # a near-miss name must not count as present
    assert missing_anchors(js, '<p class="rcp-asof-old"></p><input id="query">') == [
        "#q (id q)",
        ".rcp-asof (class rcp-asof)",
    ]
    print("ok  test_detects_renamed_anchor")


def test_every_tour_anchor_exists():
    js = (SRC / "tour.js").read_text(encoding="utf-8")
    producer_text = "\n".join((SRC / f).read_text(encoding="utf-8") for f in PRODUCERS)
    assert len(tour_selectors(js)) >= 10, "selector extraction found too little, regex out of date?"
    missing = missing_anchors(js, producer_text)
    assert not missing, "tour.js points at anchors nothing produces: " + ", ".join(missing)
    print("ok  test_every_tour_anchor_exists")


if __name__ == "__main__":
    test_selector_extraction()
    test_detects_renamed_anchor()
    test_every_tour_anchor_exists()
    print("\nAll tests passed.")
