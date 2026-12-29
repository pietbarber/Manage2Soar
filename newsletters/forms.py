"""Forms for the newsletter management UI (issue #1235, PR 3/5).

These are the only write paths for editor input. Django's ``ModelForm``
runs ``instance.full_clean()`` (including uniqueness checks) in
``_post_clean``, and the model methods the views invoke
(``NewsletterIssue.apply_edits``, ``NewsletterPublication.save``) rely on
that having happened — views must never save user input directly, per the
"explicit full_clean on every write path" rule.
"""

from django import forms
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.urls import reverse
from tinymce.widgets import TinyMCE

from cms.models import Page
from newsletters.models import NewsletterIssue, NewsletterPublication

# Rich-text editor config for summaries and intros (issue #1374): the
# server-side bleach sanitizer (utils.security.sanitize_summary_html) strips
# everything outside its allowlist on save anyway, so the editor only offers
# what survives sanitization (paragraphs, headings, bold/italic, lists,
# links, images). PDF embedding stays out of this toolbar by design: the
# newsletter app's own PDF viewer is the only sanctioned way to read an
# issue (issue #1374 requirement 5).
NEWSLETTER_RICH_TINYMCE_MCE_ATTRS = {
    "menubar": False,
    "toolbar": "bold italic | bullist numlist | h2 h3 | link image",
    "plugins": "lists link image",
    "statusbar": False,
    "height": 300,
    "branding": False,
}


def newsletter_rich_mce_attrs(publication_pk=None):
    """Return a fresh mce_attrs dict for a newsletter rich-text widget.

    Editorial images must respect publication access, so uploads route to
    the gated, publication-scoped endpoint (``manage_image_upload``) that
    writes into the private newsletters storage alias — never to the
    generic public ``/members/tinymce-upload/`` endpoint that the global
    ``TINYMCE_DEFAULT_CONFIG`` points at. Widget attrs override the global
    defaults at render time (django-tinymce merges settings first, then
    ``mce_attrs``), so overriding ``images_upload_url`` here retargets
    uploads for this editor only.

    Without a ``publication_pk`` there is no scoped endpoint to target (the
    publication-create form runs before a pk exists), so the image button
    is removed from the toolbar AND every upload path is explicitly
    disabled: the inherited ``images_upload_url`` (the generic public
    ``/members/tinymce-upload/`` endpoint) is overridden with the empty
    string, and ``automatic_uploads``/``paste_data_images`` are turned
    off. Dropping the toolbar button alone is not enough — TinyMCE 7's
    core paste handling and drag-and-drop upload local images
    independently of the image dialog (PR #1376 review P1), so a pasted
    screenshot on the create form would otherwise leak to the ungated
    public endpoint before the publication exists. Every newsletter
    widget therefore either overrides ``images_upload_url`` with the
    gated endpoint or disables uploads entirely — no editor can fall
    back to the public upload path.
    """
    attrs = dict(NEWSLETTER_RICH_TINYMCE_MCE_ATTRS)
    if publication_pk is None:
        attrs["toolbar"] = "bold italic | bullist numlist | h2 h3 | link"
        attrs["plugins"] = "lists link"
        # Override the inherited public endpoint (global config) so paste
        # and drag-and-drop have nowhere to upload even if the core paste
        # handling tries; empty string = no upload URL configured.
        attrs["images_upload_url"] = ""
        # automatic_uploads=False also blocks dropping local images.
        attrs["automatic_uploads"] = False
        attrs["paste_data_images"] = False
    else:
        attrs["images_upload_url"] = reverse(
            "newsletters:manage_image_upload", args=[publication_pk]
        )
        # Resolved by django-tinymce's init script to the setup hook in
        # static/js/newsletters-tinymce-upload.js, which installs a
        # per-editor upload handler (CSRF header, JSON "location" reply).
        attrs["setup"] = "newsletterImageUploadSetup"
    return attrs


class NewsletterTinyMCE(TinyMCE):
    """TinyMCE widget that pulls in the newsletter image-upload setup script.

    ``form.media`` (rendered by the manage templates and the admin change
    form) then includes ``static/js/newsletters-tinymce-upload.js``, which
    defines the ``newsletterImageUploadSetup`` hook referenced by the
    widget's ``mce_attrs``. The script must load after the TinyMCE library
    and before ``DOMContentLoaded`` — the same contract as
    ``static/js/tinymce-youtube-fix.js``.
    """

    class Media:
        js = ("js/newsletters-tinymce-upload.js",)


class NewsletterPublicationConfigForm(forms.ModelForm):
    """Webmaster-only publication configuration.

    The anchor-page chooser excludes pages that already back a publication
    (``page`` is OneToOne); the database enforces this with a PROTECT FK.
    """

    class Meta:
        model = NewsletterPublication
        fields = ["page", "display_name", "intro_content", "logo", "enabled"]
        widgets = {
            # Class-level default; __init__ replaces it with a per-instance
            # widget carrying this publication's gated upload URL (or no
            # image button at all while creating).
            "intro_content": NewsletterTinyMCE(
                attrs={"class": "form-control"},
                mce_attrs=newsletter_rich_mce_attrs(),
            ),
            # Explicit widget: the logo lives in public media storage, so
            # ClearableFileInput's default "currently: <link>" rendering is
            # safe here (unlike the private newsletters PDF storage, whose
            # url() raises).
            "logo": forms.ClearableFileInput,
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Fresh widget per form instance: the upload URL is scoped to the
        # publication's pk, which only exists once the instance does.
        self.fields["intro_content"].widget = NewsletterTinyMCE(
            attrs={"class": "form-control"},
            mce_attrs=newsletter_rich_mce_attrs(self.instance.pk),
        )
        used = NewsletterPublication.objects.exclude(pk=self.instance.pk).values_list(
            "page_id", flat=True
        )
        self.fields["page"].queryset = Page.objects.exclude(pk__in=used).order_by(
            "title"
        )
        self.fields["page"].empty_label = "Choose an anchor page…"
        self.fields["page"].widget.attrs.setdefault("class", "form-select")
        self.fields["display_name"].widget.attrs.setdefault("class", "form-control")
        self.fields["enabled"].widget.attrs.setdefault("class", "form-check-input")


class NewsletterIssueForm(forms.ModelForm):
    """Add or edit a newsletter issue, including PDF upload/replacement.

    On the add path the view removes ``edition_order`` from the form (it is
    assigned under the publication-row lock); on the edit path it stays
    editable so import-time metadata can be corrected, with the per-month
    uniqueness constraint validated by ``ModelForm._post_clean``.

    The ``pdf`` field deliberately uses a plain ``FileInput``: the default
    ``ClearableFileInput`` probes ``value.url`` while rendering an existing
    file, and the private newsletter storage raises ``NotImplementedError``
    from ``url()``. The current PDF is offered through the authorized
    ``newsletters:issue_pdf`` endpoint in the edit template instead.
    """

    class Meta:
        model = NewsletterIssue
        fields = [
            "year",
            "month",
            "edition_order",
            "edition_label",
            "publication_day",
            "headline",
            "summary",
            "pdf",
        ]
        widgets = {
            # Class-level default; __init__ replaces it with a per-instance
            # widget targeting the issue's publication upload endpoint.
            "summary": NewsletterTinyMCE(
                attrs={"class": "form-control"},
                mce_attrs=newsletter_rich_mce_attrs(),
            ),
            # Never let the widget touch the private storage's url().
            "pdf": forms.FileInput,
        }

    def __init__(self, *args, publication_pk=None, **kwargs):
        super().__init__(*args, **kwargs)
        # The upload URL is publication-scoped. On the edit path the
        # instance carries it; on the add path the view passes it
        # explicitly, since the instance has no pk yet.
        if publication_pk is None:
            publication_pk = self.instance.publication_id
        self.fields["summary"].widget = NewsletterTinyMCE(
            attrs={"class": "form-control"},
            mce_attrs=newsletter_rich_mce_attrs(publication_pk),
        )
        for name in (
            "year",
            "month",
            "edition_order",
            "edition_label",
            "publication_day",
            "headline",
        ):
            self.fields[name].widget.attrs.setdefault("class", "form-control")
        # Editing an existing issue: a new upload is optional (it means
        # "replace the PDF"); Django keeps required=not-blank for FileFields
        # even when the instance already has a file, so relax it here. With
        # no file submitted, the stored PDF simply stays in effect.
        if self.instance.pk and self.instance.pdf:
            self.fields["pdf"].required = False

    def clean_pdf(self):
        """Reject freshly uploaded files without the ``%PDF-`` magic header.

        Stored files are not re-checked here: they were validated on upload,
        and ``NewsletterIssue.clean()`` re-checks the magic header before an
        issue may be published. Seeking back to 0 is essential — the file
        object goes on to be saved.
        """
        pdf = self.cleaned_data.get("pdf")
        if not isinstance(pdf, UploadedFile):
            return pdf
        pdf.seek(0)
        header = pdf.read(5)
        pdf.seek(0)
        if header != b"%PDF-":
            raise ValidationError("This file is not a PDF (missing the %PDF- header).")
        return pdf
