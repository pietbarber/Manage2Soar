"""Browser-level newsletter acceptance tests (issue #1235, PR review).

Extended for issue #1374's PR review: a narrow-viewport regression for the
masthead (a wide logo and a long unbroken display name must not force
horizontal scrolling on a phone).

The Django-client narrative in ``newsletters/tests/test_workflow_e2e.py``
covers the HTTP layer; this module adds the real-browser acceptance
coverage the issue asked for:

* the full editorial flow (upload a genuinely valid multipage PDF ->
  draft -> preview -> publish -> member reader view) driven through the
  management UI with Playwright, including the PDF viewer's fallback
  links;
* the real TinyMCE editor's image upload (issue #1374 review P1): the
  image dialog posts through the custom handler to the gated,
  CSRF-protected endpoint, and the delivered image renders on the issue
  page with no JavaScript errors;
* the publication-create form's editor with every upload path disabled
  (second P1 review round): the live editor options show no upload URL,
  no automatic uploads and no pasted data images, and a real drag-drop
  and paste of a local PNG insert no image and fire no upload request;
* the cutover redirect's cache behaviour under an *actual* service
  worker: neither the newsletter routes nor the legacy cutover URL may
  enter Cache Storage, and going offline on the legacy URL must surface
  the offline page instead of replaying revocable newsletter content.

The uploaded PDF is built byte-by-byte below (no PDF library is
installed in the test environment): a structurally valid two-page file
with rendered text on page one and a drawn rectangle standing in for an
image on page two.
"""

import base64
import io

from django.core.files.base import ContentFile
from django.urls import reverse

from cms.models import Page, PageMemberPermission
from e2e_tests.e2e.conftest import DjangoPlaywrightTestCase
from newsletters.models import NewsletterIssue, NewsletterPublication

LEGACY_SLUG = "legacy-newsletter-page"
HEADLINE = "November issue"


def _stream(content: bytes) -> bytes:
    """Wrap content bytes in a PDF indirect stream object body."""
    return b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content)


def build_multipage_pdf() -> bytes:
    """Build a minimal structurally valid two-page PDF, by hand.

    Page one carries rendered text; page two a filled rectangle used as
    the image stand-in. The xref offsets are computed from the assembled
    bytes so the file parses as a real PDF, not just a magic-header stub.
    """
    page_one = (
        b"BT /F1 24 Tf 72 700 Td (Skylines Newsletter E2E) Tj ET\n"
        b"BT /F1 12 Tf 72 660 Td (Page 1 - hand-crafted multipage PDF) Tj ET\n"
    )
    page_two = (
        b"BT /F1 24 Tf 72 700 Td (Page 2 - drawn image stand-in) Tj ET\n"
        b"0.20 0.40 0.80 rg 72 500 200 120 re f\n"
    )
    page_dict = (
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 7 0 R >> >> /Contents %d 0 R >>"
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 5 0 R] /Count 2 >>",
        page_dict % 4,
        _stream(page_one),
        page_dict % 6,
        _stream(page_two),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref_pos = len(out)
    out += b"xref\n0 %d\n" % (len(objects) + 1)
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref_pos,
    )
    return bytes(out)


# Runs in the page: fetches the PDF endpoint same-origin and reports the
# facts a browser can verify about the delivered bytes (headless Chromium
# cannot render <embed> PDFs inline, so the viewer itself is verified via
# its DOM/links and the payload via fetch).
PDF_FACTS_JS = r"""
async (url) => {
  const response = await fetch(url, { cache: "no-store" });
  const buffer = new Uint8Array(await response.arrayBuffer());
  let text = "";
  for (let i = 0; i < buffer.length; i++) {
    text += String.fromCharCode(buffer[i]);
  }
  return {
    status: response.status,
    contentType: response.headers.get("content-type") || "",
    magic: text.slice(0, 5),
    // "/Type /Page" but never "/Type /Pages" (excluded by the [^s]).
    pageCount: (text.match(/\/Type \/Page[^s]/g) || []).length,
    hasCountTwo: text.includes("/Count 2"),
  };
}
"""

# Runs in the page: collects every URL stored in every Cache Storage
# database, whatever cache name the served service worker baked in.
CACHE_URLS_JS = r"""
async () => {
  const urls = [];
  for (const name of await caches.keys()) {
    const cache = await caches.open(name);
    for (const request of await cache.keys()) {
      urls.push(request.url);
    }
  }
  return urls;
}
"""


class NewsletterWorkflowE2E(DjangoPlaywrightTestCase):
    """Browser workflow: upload -> draft -> preview -> publish -> read."""

    def setUp(self):
        super().setUp()
        self.pdf_bytes = build_multipage_pdf()
        self.editor = self.create_test_member(username="nl-editor")
        self.member = self.create_test_member(username="nl-reader")
        anchor = Page.objects.create(title="Newsletter HQ", slug="newsletter-hq")
        self.publication = NewsletterPublication.objects.create(
            page=anchor, enabled=True, display_name="Skylines"
        )
        # An editor is a per-page grant, nothing more.
        PageMemberPermission.objects.create(page=anchor, member=self.editor)
        # Deliberately divergent PK sequences: the throwaway publication and
        # issue consume pk 2 and 1 respectively, so the managed publication's
        # pk (1) and the issue uploaded in the flow test below (2) can never
        # coincide. A reverse that passes the issue pk where the view wants
        # the publication pk would then load the throwaway publication --
        # whose list the editor has no grant for -- and fail loudly instead
        # of passing accidentally on a clean one-issue fixture.
        throwaway_page = Page.objects.create(
            title="Throwaway Publication", slug="throwaway-publication"
        )
        throwaway_publication = NewsletterPublication.objects.create(
            page=throwaway_page, enabled=True, display_name="Throwaway"
        )
        NewsletterIssue.objects.create(
            publication=throwaway_publication,
            year=2001,
            month=1,
            edition_order=1,
            headline="Throwaway",
            pdf=ContentFile(self.pdf_bytes, name="throwaway.pdf"),
            status=NewsletterIssue.STATUS_DRAFT,
        )

    def build_test_png(self) -> bytes:
        """A small valid PNG for the real-editor upload test."""
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (120, 80), "seagreen").save(buffer, format="PNG")
        return buffer.getvalue()

    def insert_image_via_editor(self, png_bytes: bytes) -> str:
        """Upload an image through the real TinyMCE dialog.

        Waits for the editor to initialise, opens the image dialog and
        selects the file on its Upload tab — the same path an editor
        takes. The custom handler (installed through the TinyMCE 6+
        Options API) posts to the gated endpoint with the CSRF header and
        replaces the blob with the returned delivery URL, so the img that
        lands in the content carries the gated src. Returns that src.
        """
        editor_frame = self.page.frame_locator(".tox-edit-area iframe")
        editor_frame.locator("body").click()
        self.page.click('button[aria-label="Insert/edit image"]')
        dialog = self.page.locator(".tox-dialog")
        dialog.wait_for()
        # The Upload tab exists because the widget configures an
        # images_upload_handler; its pane (and the dropzone's file
        # input) mounts lazily when the tab is activated.
        dialog.locator(".tox-tab:has-text('Upload')").click()
        # With automatic uploads the file posts the moment it is
        # selected; capture the gated endpoint's reply, which is the
        # delivery URL the handler resolves to.
        with self.page.expect_response(
            lambda res: "/manage/media/upload/" in res.url, timeout=15000
        ) as response_info:
            dialog.locator("input[type='file']").set_input_files(
                files=[
                    {
                        "name": "photo.png",
                        "mimeType": "image/png",
                        "buffer": png_bytes,
                    }
                ]
            )
        location = response_info.value.json()["location"]
        # Give the dialog a beat to adopt the returned URL, then insert.
        self.page.wait_for_timeout(500)
        dialog.locator("button:has-text('Save')").click()
        gated_img = editor_frame.locator('img[src*="/newsletters/media/"]')
        gated_img.wait_for(timeout=15000)
        self.assertEqual(gated_img.get_attribute("src"), location)
        return location

    def upload_draft_issue(self, insert_image=False):
        """Drive the management UI: hub -> add issue -> upload -> draft."""
        self.login("nl-editor")
        self.page.goto(f"{self.live_server_url}{reverse('newsletters:manage_hub')}")
        self.page.click('.list-group-item:has-text("Skylines")')
        self.page.wait_for_selector("text=No issues yet")

        self.page.click('a:has-text("Add issue")')
        self.page.wait_for_selector("form input#id_year")
        self.page.fill("#id_year", "2025")
        self.page.fill("#id_month", "11")
        self.page.fill("#id_headline", HEADLINE)
        self.page.set_input_files(
            "#id_pdf",
            files=[
                {
                    "name": "newsletter.pdf",
                    "mimeType": "application/pdf",
                    "buffer": self.pdf_bytes,
                }
            ],
        )
        if insert_image:
            self.insert_image_via_editor(self.build_test_png())
        self.page.click('button:has-text("Add as draft")')
        self.page.wait_for_selector('.badge:text-is("Draft")')

    def assert_pdf_delivers_valid_bytes(self, pdf_url):
        """The endpoint serves the exact multipage PDF we uploaded."""
        facts = self.page.evaluate(PDF_FACTS_JS, pdf_url)
        self.assertEqual(facts["status"], 200)
        self.assertIn("application/pdf", facts["contentType"])
        self.assertEqual(facts["magic"], "%PDF-")
        self.assertEqual(facts["pageCount"], 2, "PDF must have two pages")
        self.assertTrue(facts["hasCountTwo"], "PDF page tree must count 2")

    def test_upload_draft_preview_publish_read_flow(self):
        """The whole journey in a real browser, ending at the reader view."""
        self.upload_draft_issue()

        # --- Draft: the editor previews it; the reader is refused. ---
        self.page.click('a:has-text("Preview")')
        self.page.wait_for_selector("text=Draft preview")
        issue_url = self.page.url
        issue = NewsletterIssue.objects.get(publication=self.publication)
        # The rendered URLs are site-relative; fetch() accepts either.
        pdf_path = reverse("newsletters:issue_pdf", args=[issue.pk])
        pdf_url = f"{self.live_server_url}{pdf_path}"

        # The viewer container points at the access-controlled endpoint,
        # never a storage URL, and both fallback links resolve there.
        viewer = self.page.locator("#newsletterIssueViewer")
        self.assertTrue(viewer.is_visible())
        self.assertEqual(viewer.get_attribute("data-pdf-url"), pdf_path)
        open_link = self.page.locator('a[title="Open PDF in new tab"]')
        self.assertEqual(open_link.get_attribute("href"), pdf_path)
        download_link = self.page.locator("#newsletterIssueViewer_fallback a")
        self.assertEqual(download_link.first.get_attribute("href"), pdf_path)

        # The editor can fetch the delivered PDF: valid multipage bytes.
        self.assert_pdf_delivers_valid_bytes(pdf_url)

        # --- Publish through the issue list. ---
        # The list view takes the *publication* pk, not the issue pk; the
        # setUp throwaway keeps the two sequences deliberately apart so the
        # distinction is load-bearing.
        self.page.goto(
            f"{self.live_server_url}"
            f"{reverse('newsletters:manage_issue_list', args=[self.publication.pk])}"
        )
        self.page.click("button.btn-success")  # the draft row's Publish
        self.page.wait_for_selector('.badge:text-is("Published")')

        # --- Reader view in a fresh session. ---
        self.context.clear_cookies()
        self.login("nl-reader")
        self.page.goto(
            f"{self.live_server_url}"
            f"{reverse('newsletters:publication_landing', args=[self.publication.pk])}"
        )
        self.page.wait_for_selector(f"text={HEADLINE}")
        self.page.click('a:has-text("Read this issue")')
        self.page.wait_for_selector(f"h2:has-text('{HEADLINE}')")
        self.assertEqual(self.page.url, issue_url)

        # The reader sees the same viewer and can fetch the same PDF.
        viewer = self.page.locator("#newsletterIssueViewer")
        self.assertEqual(viewer.get_attribute("data-pdf-url"), pdf_path)
        self.assert_pdf_delivers_valid_bytes(pdf_url)

        # A plain member has no newsletter rights: the management
        # screen is refused in the browser itself.
        response = self.page.goto(
            f"{self.live_server_url}"
            f"{reverse('newsletters:manage_issue_list', args=[self.publication.pk])}"
        )
        self.assertEqual(response.status, 403)

    def test_editor_uploads_image_through_gated_endpoint(self):
        """P1 review: the real editor posts to the gated endpoint.

        TinyMCE 6+ removed the legacy ``editor.settings`` write path, so
        the setup hook installs its handler through the Options API
        (``editor.options.get``/``set``). This drives the actual image
        dialog upload and proves the round trip: handler registration,
        the CSRF'd POST to the gated endpoint, the saved issue, and the
        gated ``<img>`` rendering on the issue page — with no JavaScript
        errors along the way.
        """
        js_errors = []
        self.page.on("pageerror", lambda exc: js_errors.append(f"pageerror: {exc}"))

        def record_console_error(msg):
            if msg.type == "error" and "favicon" not in msg.text:
                js_errors.append(f"console: {msg.text}")

        self.page.on("console", record_console_error)

        self.upload_draft_issue(insert_image=True)

        # The summary was saved with the gated delivery URL, not a blob.
        issue = NewsletterIssue.objects.get(publication=self.publication)
        self.assertIn("/newsletters/media/", issue.summary)

        # The gated image renders for the editor on the issue page: a
        # naturalWidth above zero proves the browser fetched the
        # access-controlled URL and decoded the delivered bytes.
        self.page.click('a:has-text("Preview")')
        self.page.wait_for_selector("text=Draft preview")
        img = self.page.locator(".newsletter-issue-detail-summary img")
        img.wait_for()
        self.assertIn("/newsletters/media/", img.get_attribute("src"))
        self.assertGreater(img.evaluate("el => el.naturalWidth"), 0)

        self.assertEqual(js_errors, [], f"JavaScript errors on the page: {js_errors}")

    def test_create_form_editor_blocks_uploads(self):
        """P1 review regression: the create form's editor has no upload path.

        Dropping the image toolbar button is not enough: the global
        TINYMCE_DEFAULT_CONFIG still supplies an upload URL and automatic
        uploads, and TinyMCE 7's core paste/drag-drop handling would post
        pasted or dropped local images on their own. The create form (no
        publication pk yet) must override those options to off, and a
        real drop and paste of a local PNG must produce neither an img
        nor any upload request.
        """
        webmaster = self.create_test_member(username="nl-webmaster")
        webmaster.webmaster = True
        webmaster.save()
        self.login("nl-webmaster")
        self.page.goto(
            f"{self.live_server_url}{reverse('newsletters:configure_create')}"
        )
        editor_frame = self.page.frame_locator(".tox-edit-area iframe")
        editor_frame.locator("body").click()

        # The live editor options (TinyMCE 6+ exposes config only through
        # the Options API) must show every upload path disabled.
        options = self.page.evaluate(
            """() => {
                const ed = window.tinymce.activeEditor;
                return {
                    upload_url: ed.options.get('images_upload_url'),
                    automatic_uploads: ed.options.get('automatic_uploads'),
                    paste_data_images: ed.options.get('paste_data_images'),
                };
            }"""
        )
        self.assertEqual(options["upload_url"], "")
        self.assertIs(options["automatic_uploads"], False)
        self.assertIs(options["paste_data_images"], False)

        # Any upload attempt would show up as a request to either the
        # public members endpoint or the (absent) publication endpoint.
        upload_requests = []

        def record_upload(req):
            if "tinymce-upload" in req.url or "/manage/media/upload/" in req.url:
                upload_requests.append(req.url)

        self.page.on("request", record_upload)

        png_b64 = base64.b64encode(self.build_test_png()).decode("ascii")
        frame = self.page.query_selector(".tox-edit-area iframe").content_frame()
        frame.evaluate(
            """(b64) => {
                const bin = atob(b64);
                const bytes = new Uint8Array(bin.length);
                for (let i = 0; i < bin.length; i += 1) {
                    bytes[i] = bin.charCodeAt(i);
                }
                const file = new File([bytes], 'photo.png', { type: 'image/png' });
                const dt = new DataTransfer();
                dt.items.add(file);
                const body = document.body;
                body.dispatchEvent(new DragEvent('dragover',
                    { dataTransfer: dt, bubbles: true, cancelable: true }));
                body.dispatchEvent(new DragEvent('drop',
                    { dataTransfer: dt, bubbles: true, cancelable: true }));
                const paste = { clipboardData: dt, bubbles: true, cancelable: true };
                body.dispatchEvent(new ClipboardEvent('paste', paste));
                document.dispatchEvent(new ClipboardEvent('paste', paste));
            }""",
            png_b64,
        )

        # Give any (forbidden) upload attempt time to fire, then assert
        # neither an inserted image nor a request to an upload endpoint.
        self.page.wait_for_timeout(1500)
        html = frame.evaluate("() => document.body.innerHTML")
        self.assertNotIn("<img", html)
        self.assertEqual(
            upload_requests, [], f"Upload requests fired: {upload_requests}"
        )

    def test_masthead_fits_narrow_viewport(self):
        """Issue #1374 review (P3): no horizontal scroll on a phone.

        The two worst cases together: a logo much wider than any viewport
        and a display name with no breakable characters. The logo must
        shrink (keeping its aspect ratio) and the title must wrap or
        break, never widen the page.
        """
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (1600, 300), "navy").save(buffer, format="PNG")
        self.publication.logo.save(
            "wide-logo.png",
            ContentFile(buffer.getvalue(), name="wide-logo.png"),
            save=True,
        )
        self.publication.display_name = "SkylinesNewsletterOfUnbrokenLength"
        self.publication.save()

        self.page.set_viewport_size({"width": 375, "height": 800})
        self.page.goto(
            f"{self.live_server_url}"
            f"{reverse('newsletters:publication_landing', args=[self.publication.pk])}"
        )
        self.page.wait_for_selector(".newsletter-masthead")

        facts = self.page.evaluate(
            r"""
            () => {
              const doc = document.documentElement;
              const logo = document.querySelector(".newsletter-masthead-logo");
              const box = logo ? logo.getBoundingClientRect() : null;
              return {
                scrollWidth: doc.scrollWidth,
                clientWidth: doc.clientWidth,
                logoWidth: box ? box.width : null,
                logoHeight: box ? box.height : null,
              };
            }
            """
        )
        self.assertLessEqual(
            facts["scrollWidth"],
            facts["clientWidth"],
            f"page scrolls horizontally at 375px: {facts}",
        )
        self.assertIsNotNone(facts["logoWidth"], "masthead logo must be rendered")
        # A 1600x300 source shrunk into the viewport keeps its aspect ratio
        # (width/height ~ 5.33) and never exceeds the viewport width.
        self.assertLessEqual(facts["logoWidth"], facts["clientWidth"])
        ratio = facts["logoWidth"] / facts["logoHeight"]
        self.assertAlmostEqual(ratio, 1600 / 300, delta=0.25)

    def test_cutover_redirect_never_reaches_cache_storage(self):
        """Cutover + service worker: no newsletter bytes survive offline."""
        Page.objects.create(title="Club Gazette", slug=LEGACY_SLUG)
        issue = NewsletterIssue.objects.create(
            publication=self.publication,
            year=2025,
            month=11,
            edition_label="",
            headline=HEADLINE,
            pdf=ContentFile(self.pdf_bytes, name="newsletter.pdf"),
        )
        issue.publish(self.editor)
        landing_url = reverse(
            "newsletters:publication_landing", args=[self.publication.pk]
        )
        legacy_url = f"/cms/{LEGACY_SLUG}/"
        config = {
            LEGACY_SLUG: {"publication": self.publication.pk, "target": "landing"}
        }

        with self.settings(NEWSLETTER_CUTOVER_REDIRECTS=config):
            self.login("nl-reader")

            # A real service worker registers and activates on a normal
            # page; its install pass proves Cache Storage is in play, so
            # the empty-newsletter assertions below are not vacuous.
            self.page.goto(self.live_server_url)
            self.page.evaluate(
                "() => navigator.serviceWorker.ready.then("
                "(reg) => { if (!reg.active) throw new Error('no active SW'); })"
            )
            cached = self.page.evaluate(CACHE_URLS_JS)
            self.assertTrue(
                any("manifest.json" in url for url in cached),
                f"service worker install did not populate Cache Storage: {cached}",
            )

            # Visit the newsletter routes directly...
            self.page.goto(f"{self.live_server_url}{landing_url}")
            self.page.wait_for_selector(f"text={HEADLINE}")

            # ...then arrive via the legacy cutover URL: the browser
            # follows the 302 to the landing page.
            response = self.page.goto(f"{self.live_server_url}{legacy_url}")
            self.assertEqual(response.status, 200)
            self.assertTrue(self.page.url.endswith(landing_url))

            # Neither the newsletter routes nor the legacy URL may enter
            # Cache Storage under any cache name.
            cached = self.page.evaluate(CACHE_URLS_JS)
            self.assertFalse(
                [url for url in cached if "newsletters" in url],
                f"newsletter content leaked into Cache Storage: {cached}",
            )
            self.assertFalse(
                [url for url in cached if LEGACY_SLUG in url],
                f"legacy cutover URL leaked into Cache Storage: {cached}",
            )

            # Offline, the legacy URL must surface the offline page --
            # never a replayed (and potentially revoked) newsletter.
            self.context.set_offline(True)
            self.page.goto(f"{self.live_server_url}{legacy_url}")
            self.page.wait_for_selector('h1:has-text("You\'re Offline")')
            body = self.page.text_content("body")
            self.assertNotIn(HEADLINE, body)
            self.context.set_offline(False)
