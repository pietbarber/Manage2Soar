"""Playwright/PDF verification for Issue #1191: CMS print column width.

The complaint is that CMS documents print in a narrow centered column. The
root cause is Bootstrap's responsive ``max-width`` on ``.container`` (plus the
``!important`` mobile padding) firing at the printed page width. The fix resets
only the outer page container (``body > .container``) inside ``print_cms.css``.

This test drives a real Chromium print pipeline (``page.pdf()``) and measures
the *rendered* horizontal position of the article text, so it validates the
actual printed layout rather than merely searching the CSS source.

Geometry (Letter portrait):
  browser (96 px/in): printable width = 8.5in*96 - 2*(0.75in*96) = 672 px
  PDF     (72 pt/in): page width = 612 pt, side margin = 54 pt each side
Pre-fix the container is clamped to the 576px-breakpoint max-width (540 px) and
centered in the printable area, so the article text is pushed in from the page
margin. Post-fix the article begins at the 0.75in page margin (54 pt in the
PDF), i.e. it fills the printable width.
"""

import os
import re
import shutil
import subprocess

import pytest

from cms.models import Page

# Playwright's ``page`` fixture installs an event loop in this thread; allow the
# synchronous Django ORM / test-DB setup to run alongside it (same workaround the
# e2e conftest applies in DjangoPlaywrightTestCase).
os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")

pytestmark = [pytest.mark.e2e, pytest.mark.django_db]

MARKER = "VERIFIXMARKER"
SLUG = "club-history-verify"

# Browser / CSS pixels (96 px per inch) — viewport + computed-style checks.
PRINTABLE_W = 672  # Letter 8.5in minus 0.75in side margins

# PDF points (72 pt per inch) — measured from the rendered PDF.
PAGE_W_PT = 612  # 8.5in
SIDE_MARGIN_PT = 54  # 0.75in

# The rendered-PDF measurement needs poppler's ``pdftotext``; the computed-style
# check does not. Skip only the PDF part where poppler is unavailable so the
# test stays portable (the browser layout check still runs and guards the fix).
HAS_PDFTOTEXT = shutil.which("pdftotext") is not None


@pytest.fixture
def cms_page(db):
    content = (
        f"<p>{MARKER} The Skyline Soaring Club was founded in 1962 in Tulsa, "
        "Oklahoma. Over the decades it has grown into one of the most active "
        "soaring clubs in the United States, with a fleet of high-performance "
        "gliders and sailplanes.</p>"
        "<table class='table'>"
        "<tr><th>Year</th><th>Milestone</th></tr>"
        "<tr><td>1962</td><td>Club founded</td></tr>"
        "<tr><td>1985</td><td>New hangar built</td></tr>"
        "<tr><td>2010</td><td>Added ASK 21 glider</td></tr>"
        "</table>"
    )
    page = Page.objects.create(
        title="Club History",
        slug=SLUG,
        content=content,
        is_public=True,
    )
    return page


def _word_bboxes(pdf_path):
    """Return [(xMin, yMin, xMax, yMax, text)] for every word in the PDF.

    Uses poppler's ``pdftotext -bbox`` (XHTML output).
    """
    out = subprocess.run(
        ["pdftotext", "-bbox", pdf_path, "-"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    pattern = re.compile(
        r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)"[^>]*>(.*?)</word>',
        re.S,
    )
    return [
        (float(x0), float(y0), float(x1), float(y1), text)
        for x0, y0, x1, y1, text in pattern.findall(out)
    ]


def test_cms_article_fills_printable_width(live_server, page, cms_page):  # noqa: ARG001
    url = f"{live_server.url}/cms/{SLUG}/"

    # Simulate the printed page width (Letter minus @page side margins).
    page.set_viewport_size({"width": PRINTABLE_W, "height": 900})
    page.goto(url)
    page.emulate_media(media="print")

    # 1) Computed layout of the outer container in print media.
    style = page.evaluate(
        """() => {
            const el = document.querySelector('body > .container');
            if (!el) return null;
            const cs = getComputedStyle(el);
            const r = el.getBoundingClientRect();
            return {
                width: cs.width, maxWidth: cs.maxWidth,
                marginLeft: cs.marginLeft, marginRight: cs.marginRight,
                paddingLeft: cs.paddingLeft, paddingRight: cs.paddingRight,
                rectLeft: r.left, rectWidth: r.width,
            };
        }"""
    )
    assert style is not None, "outer .container not found"
    print(f"\n[verify] print-media container: {style}")
    assert style["maxWidth"] == "none", f"container still clamped: {style}"
    assert style["width"] == f"{PRINTABLE_W}px", f"container not full width: {style}"
    assert style["marginLeft"] == "0px" and style["marginRight"] == "0px", style
    assert style["paddingLeft"] == "0px" and style["paddingRight"] == "0px", style

    # 2) Real Chromium print pipeline -> PDF; measure the article text inset.
    #    PDF coordinates are in *points* (72 pt/in), not CSS px (96 px/in).
    if not HAS_PDFTOTEXT:
        pytest.skip("poppler-utils (pdftotext) not available for PDF measurement")

    pdf_bytes = page.pdf(
        format="Letter",
        margin={"top": "1in", "bottom": "1in", "left": "0.75in", "right": "0.75in"},
        print_background=False,
    )
    pdf_path = "/tmp/cms_print_verify.pdf"
    with open(pdf_path, "wb") as fh:
        fh.write(pdf_bytes)

    words = _word_bboxes(pdf_path)
    marker_words = [w for w in words if MARKER in w[4]]
    assert marker_words, f"marker text {MARKER!r} not found in PDF"
    marker_left = min(w[0] for w in marker_words)
    print(
        f"[verify] article left inset = {marker_left:.1f}pt "
        f"(expect ~{SIDE_MARGIN_PT} post-fix, ~115 pre-fix)"
    )

    # The article must begin at the page margin, not an extra centered inset.
    # Post-fix the left inset is the 0.75in page margin (~54pt); pre-fix the
    # 540px-max-width container centered in the 504pt printable area pushes the
    # text out to ~115pt. A threshold of 90pt sits cleanly between the two.
    assert marker_left < 90, (
        f"article is still inset into a narrow centered column: "
        f"left={marker_left:.1f}pt (expected ~{SIDE_MARGIN_PT}pt)"
    )

    # Page geometry is preserved: content stays inside the side margins.
    all_left = min(w[0] for w in words)
    all_right = max(w[2] for w in words)
    right_bound = PAGE_W_PT - SIDE_MARGIN_PT
    print(
        f"[verify] content bbox x=[{all_left:.1f}, {all_right:.1f}]pt "
        f"within page margins [{SIDE_MARGIN_PT}, {right_bound}]pt"
    )
    assert all_left >= SIDE_MARGIN_PT - 2, f"content overflows left margin: {all_left}"
    assert all_right <= right_bound + 2, f"content overflows right margin: {all_right}"
