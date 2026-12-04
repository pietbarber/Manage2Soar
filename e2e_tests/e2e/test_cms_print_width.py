"""Playwright/PDF verification for Issue #1191: CMS print column width.

Verify that the outer CMS container fills the printable area instead of
being constrained by Bootstrap's responsive max-width and mobile padding.

Django database setup and fixture creation finish before Playwright starts.
Playwright stops before Django fixture teardown, avoiding the need for
DJANGO_ALLOW_ASYNC_UNSAFE.

Geometry (Letter portrait):
  CSS: printable width = 8.5in * 96 - 2 * (0.75in * 96) = 672 px
  PDF: page width = 612 pt; side margins = 54 pt
"""

import re
import shutil
import subprocess

import pytest
from playwright.sync_api import sync_playwright

from cms.models import Page

pytestmark = [pytest.mark.e2e, pytest.mark.django_db]

MARKER = "VERIFIXMARKER"
SLUG = "club-history-verify"

# CSS pixels: 96 px per inch.
PRINTABLE_W = 672

# PDF points: 72 pt per inch.
PAGE_W_PT = 612
SIDE_MARGIN_PT = 54

HAS_PDFTOTEXT = shutil.which("pdftotext") is not None


@pytest.fixture
def cms_page(db):
    """Create clearly fictional content for print-layout verification."""
    content = (
        f"<p>{MARKER} This fictional club history is sample content for "
        "print-layout testing. The article includes enough text to wrap "
        "across several lines, allowing the test to check the horizontal "
        "position of printed content. The milestones below are synthetic "
        "test data and do not describe Skyline Soaring Club.</p>"
        "<table class='table'>"
        "<tr><th>Year</th><th>Sample milestone</th></tr>"
        "<tr><td>2000</td><td>First fictional milestone</td></tr>"
        "<tr><td>2010</td><td>Second fictional milestone</td></tr>"
        "<tr><td>2020</td><td>Third fictional milestone</td></tr>"
        "</table>"
    )
    return Page.objects.create(
        title="Fictional Club History — Print Test",
        slug=SLUG,
        content=content,
        is_public=True,
    )


def _word_bboxes(pdf_path):
    """Return [(xMin, yMin, xMax, yMax, text)] from pdftotext XHTML."""
    out = subprocess.run(
        ["pdftotext", "-bbox", str(pdf_path), "-"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    pattern = re.compile(
        r'<word xMin="([\d.]+)" yMin="([\d.]+)" '
        r'xMax="([\d.]+)" yMax="([\d.]+)"[^>]*>(.*?)</word>',
        re.S,
    )
    return [
        (float(x0), float(y0), float(x1), float(y1), text)
        for x0, y0, x1, y1, text in pattern.findall(out)
    ]


def test_cms_article_fills_printable_width(
    live_server,
    cms_page,
    tmp_path,
):
    """Start Playwright only after Django and test data are ready."""
    url = f"{live_server.url}/cms/{cms_page.slug}/"

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            _verify_cms_print_width(page, url, tmp_path)
        finally:
            browser.close()

    # Playwright has stopped before Django fixtures are torn down.


def _verify_cms_print_width(page, url, tmp_path):
    """Check computed print styles and the actual rendered PDF."""
    page.set_viewport_size({"width": PRINTABLE_W, "height": 900})
    page.goto(url)
    page.emulate_media(media="print")

    # 1. Computed layout of the outer container in print media.
    style = page.evaluate(
        """() => {
            const el = document.querySelector('body > .container');
            if (!el) return null;
            const cs = getComputedStyle(el);
            const r = el.getBoundingClientRect();
            return {
                width: cs.width,
                maxWidth: cs.maxWidth,
                marginLeft: cs.marginLeft,
                marginRight: cs.marginRight,
                paddingLeft: cs.paddingLeft,
                paddingRight: cs.paddingRight,
                rectLeft: r.left,
                rectWidth: r.width,
            };
        }"""
    )

    assert style is not None, "outer .container not found"
    print(f"\n[verify] print-media container: {style}")

    assert style["maxWidth"] == "none", f"container still clamped: {style}"
    assert style["width"] == f"{PRINTABLE_W}px", f"container not full width: {style}"
    assert style["marginLeft"] == "0px" and style["marginRight"] == "0px", style
    assert style["paddingLeft"] == "0px" and style["paddingRight"] == "0px", style

    # 2. Real Chromium print pipeline and rendered text positions.
    # If unavailable, pytest reports the whole test as skipped even
    # though the computed-style assertions above have already run.
    if not HAS_PDFTOTEXT:
        pytest.skip(
            "Computed-style checks passed; poppler-utils (pdftotext) "
            "is unavailable for PDF measurement"
        )

    pdf_bytes = page.pdf(
        format="Letter",
        margin={
            "top": "1in",
            "bottom": "1in",
            "left": "0.75in",
            "right": "0.75in",
        },
        print_background=False,
    )

    pdf_path = tmp_path / "cms_print_verify.pdf"
    pdf_path.write_bytes(pdf_bytes)

    words = _word_bboxes(pdf_path)
    marker_words = [word for word in words if MARKER in word[4]]
    assert marker_words, f"marker text {MARKER!r} not found in PDF"

    marker_left = min(word[0] for word in marker_words)
    print(
        f"[verify] article left inset = {marker_left:.1f}pt "
        f"(expect ~{SIDE_MARGIN_PT} post-fix, ~115 pre-fix)"
    )

    # The first word must sit at the intended page margin (±2 pt absorbs
    # font side-bearing rounding), not in the extra centered inset
    # (pre-fix the column started at ~115 pt).
    assert abs(marker_left - SIDE_MARGIN_PT) <= 2, (
        f"article left inset is {marker_left:.1f}pt; expected "
        f"~{SIDE_MARGIN_PT}pt (±2pt): content is inset into a narrow "
        "centered column or pushed outside the margin"
    )

    # Content must remain inside the intended side margins.
    all_left = min(word[0] for word in words)
    all_right = max(word[2] for word in words)
    right_bound = PAGE_W_PT - SIDE_MARGIN_PT

    print(
        f"[verify] content bbox x=[{all_left:.1f}, {all_right:.1f}]pt "
        f"within page margins [{SIDE_MARGIN_PT}, {right_bound}]pt"
    )

    assert all_left >= SIDE_MARGIN_PT - 2, f"content overflows left margin: {all_left}"
    assert all_right <= right_bound + 2, f"content overflows right margin: {all_right}"
