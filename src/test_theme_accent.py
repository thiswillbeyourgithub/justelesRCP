# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Theme test: dark keeps the light accent. Run: ``uv run src/test_theme_accent.py``.

House rule since 2026-12-14: the dark theme uses the SAME #8a5cf0 violet as the light
one (the old paler #b48bff read as pink on the dark ground). So ``:root`` is the single
source of ``--accent`` / ``--accent-rgb``, and no dark trigger may redefine them. Static
on purpose: reads src/style.css, no build and no browser. Written with Claude Code.
"""

import re
from pathlib import Path

CSS = (Path(__file__).resolve().parent / "style.css").read_text(encoding="utf-8")


def _block(selector_re: str) -> str:
    """Body of the first rule whose selector matches ``selector_re`` (no nested braces)."""
    m = re.search(selector_re + r"\s*\{([^{}]*)\}", CSS)
    assert m, f"rule {selector_re!r} not found in style.css"
    return m.group(1)


def test_root_accent_is_the_house_violet():
    root = _block(r"(?m)^:root")
    assert re.search(r"--accent:\s*#8a5cf0\s*;", root), "--accent in :root is not #8a5cf0"
    assert re.search(r"--accent-rgb:\s*138 92 240\s*;", root), "--accent-rgb out of sync with #8a5cf0"
    print("ok  test_root_accent_is_the_house_violet")


def test_dark_does_not_override_accent():
    for sel in (r':root:not\(\[data-theme="light"\]\)', r':root\[data-theme="dark"\]'):
        assert not re.search(r"--accent(-rgb)?\s*:", _block(sel)), f"{sel} redefines the accent"
    assert "--d-accent" not in CSS and "b48bff" not in CSS.lower(), "pale dark accent is back"
    print("ok  test_dark_does_not_override_accent")


if __name__ == "__main__":
    test_root_accent_is_the_house_violet()
    test_dark_does_not_override_accent()
    print("\nAll tests passed.")
