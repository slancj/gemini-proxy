"""Golden-fixture parser tests captured from live Google Search AI Mode HTML."""

from __future__ import annotations

from pathlib import Path

from app.browser.interceptor import _is_echoed_prompt, extract_folif_text

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_fixture_prose_preserves_spacing_and_strips_highlight_markers():
    _, full = extract_folif_text(_load("ai_mode_prose.html"))
    assert "A hash map is a data structure" in full
    assert "isa data" not in full
    assert "Highlight start" not in full
    assert "Highlight end" not in full


def test_fixture_code_block_preserves_python_body_and_bullets():
    _, full = extract_folif_text(_load("ai_mode_code_block.html"))
    assert "```" in full
    assert "def factorial(n):" in full
    assert "return n * factorial(n - 1)" in full
    assert "• Validation:" in full
    assert "\n• \n" not in full


def test_fixture_latex_preserves_inline_and_block_math():
    _, full = extract_folif_text(_load("ai_mode_latex.html"))
    assert "$ax^2 + bx + c = 0$" in full
    assert "$$x=\\frac{-b\\pm \\sqrt{b^{2}-4ac}}{2a}$$" in full


def test_fixture_links_drops_empty_bullets():
    _, full = extract_folif_text(_load("ai_mode_links.html"))
    assert "Official Python asyncio Documentation" in full
    assert "FastAPI GitHub Repository" in full
    for line in full.splitlines():
        assert line.strip("• \t\xa0") != "" or line.strip() == ""


def test_fixture_noise_and_failed_upload_echo():
    noisy = (
        '<div class="n6owBd awi2gc">'
        "BETA222Go to product viewer dialog for this item."
        "</div>"
    )
    _, full = extract_folif_text(noisy)
    assert full == "BETA222"

    assert _is_echoed_prompt(
        "Copied\nCopy\nEdit\nRead the attached file and return only the secret canary token.",
        "Read the attached file and return only the secret canary token.",
    ) is True
