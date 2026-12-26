"""Models for CMS pages, documents, home page content and site messages.

``Page`` is a tree of pages (``parent``), each with attached ``Document``
files. ``PageRolePermission`` and ``PageMemberPermission`` hold a page's
view restrictions and per-member edit grants; the decisions themselves
are made by ``Page.can_user_access`` and ``Page.can_user_edit`` together
with ``cms.permissions``. ``HomePageContent`` and ``HomePageImage`` hold
the home page and footer blocks, ``ExternalPdfCache`` is the store used
by ``cms.pdf_proxy``, and ``SiteFeedback`` and ``VisitorContact`` record
feedback from members and messages from the public contact form.

Things to know before changing it:

- ``Page.save`` calls ``full_clean`` and ``PageRolePermission.save`` calls
  ``clean``, so both can raise ``ValidationError`` from ``save``. The
  other models here do not validate in ``save``.
- ``cms.views.cms_page`` and ``document_pdf`` call
  ``Page.can_user_access`` for each page from the root down.
- ``Page.get_absolute_url`` builds the path by hand with a ``/cms/``
  prefix instead of reversing a URL name, and follows ``parent`` links to
  do it.
- ``upload_document_to`` picks the storage path from the page's
  ``is_public`` value: a name from ``utils.upload_document_obfuscated``
  for a private page, otherwise a path under ``cms-pdfs/`` or ``cms/``
  using the page slug.
- ``Page.save`` and ``HomePageContent.save`` rewrite YouTube iframes in
  ``content`` through ``cms.utils.fix_youtube_embeds`` for a new row or
  when the content has changed.
"""

import logging
import threading

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils.text import slugify
from tinymce.models import HTMLField

from utils.upload_document_obfuscated import upload_document_obfuscated
from utils.upload_entropy import upload_cms_banner, upload_homepage_gallery

# Thread-local storage for recursion guards
_thread_locals = threading.local()
NAVBAR_RANK_MIN = 1
NAVBAR_RANK_MAX = 100
logger = logging.getLogger(__name__)

# --- CMS Arbitrary Page and Document Models ---


class PageRolePermission(models.Model):
    """
    Defines role-based access control for CMS pages.

    This model creates a Many-to-Many relationship between Pages and member roles,
    allowing fine-grained access control for sensitive content.

    Business Rules:
    - Only applies to private pages (is_public=False)
    - Uses OR logic: users need ANY of the assigned roles (not ALL)
    - Role choices map to Member model boolean fields
    - Public pages cannot have role restrictions (enforced by validation)

    Examples:
    - Board meeting minutes: directors only
    - Financial reports: directors AND treasurers (separate permissions)
    - Instructor resources: instructors, duty_officers, directors

    Attributes:
        page: Foreign key to the Page this permission applies to
        role_name: The specific member role required (from ROLE_CHOICES)
    """

    # Role choices based on Member model boolean fields
    ROLE_CHOICES = [
        # Special case for any logged-in active member
        ("active_member", "Any Active Member"),
        ("instructor", "Instructor"),
        ("towpilot", "Towpilot"),
        ("duty_officer", "Duty Officer"),
        ("assistant_duty_officer", "Assistant Duty Officer"),
        ("secretary", "Secretary"),
        ("treasurer", "Treasurer"),
        ("webmaster", "Webmaster"),
        ("director", "Director"),
        ("member_manager", "Member Manager"),
        ("rostermeister", "Rostermeister"),
    ]

    page = models.ForeignKey(
        "Page", on_delete=models.CASCADE, related_name="role_permissions"
    )
    role_name = models.CharField(
        max_length=30,
        choices=ROLE_CHOICES,
        help_text="Member role required to access this page",
    )

    class Meta:
        unique_together = ("page", "role_name")
        verbose_name = "Page Role Permission"
        verbose_name_plural = "Page Role Permissions"

    def clean(self):
        """
        Validate business rules for role permissions.

        Ensures that role permissions can only be added to private pages,
        preventing invalid configurations where public pages have role restrictions.

        Raises:
            ValidationError: If attempting to add role permissions to a public page

        Note:
            This validation is called automatically during save() and in Django admin
            when full_clean() is invoked.
        """
        from django.core.exceptions import ValidationError

        if self.page_id and self.page.is_public:
            raise ValidationError(
                "Role permissions cannot be added to public pages. "
                "Set the page to private (uncheck 'is_public') first."
            )

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.page.title} - {self.get_role_name_display()}"


class PageMemberPermission(models.Model):
    """
    Allows assigning specific members EDIT permissions for specific CMS pages or folders.

    This model enables fine-grained EDIT access control, allowing individual members
    to be granted editing rights, separate from VIEW permissions.

    IMPORTANT: This permission grants EDIT access to both PUBLIC and PRIVATE pages.
    The is_public flag controls VIEW access (who can see the page), not EDIT access.

    - For PUBLIC pages: This permission grants EDIT rights while the page remains
      publicly viewable. Editors see the Edit button on public pages.
    - For PRIVATE pages: This permission grants EDIT access plus implicit VIEW access
      (editors can see pages they're assigned to edit, even if role-restricted).

    Note: This behavior was clarified in Issue #549 to ensure that assigning a member
    as an editor does not require making the page private.

    Use Cases:
    - Assign content editor for public documentation (page stays public)
    - Aircraft manager who manages documentation for a specific aircraft folder
    - Committee chair who maintains a committee-specific folder
    - Event coordinator who updates event pages

    Business Rules:
    - Can be applied to both public and private pages
    - Grants EDIT rights (via Django admin) in addition to officers
    - For private pages, EDIT permission also grants VIEW access
    - Applies to the page and all documents attached to it

    Example Workflows:
    1. Public page with editor:
       - Director creates "Club Bylaws" (public)
       - Director adds Secretary via PageMemberPermission
       - Everyone can VIEW the bylaws (public)
       - Only officers + Secretary can EDIT in admin

    2. Private page with editor:
       - Director creates "PW5 Aircraft" folder (private, no role restrictions)
       - Director adds Kevin Barrett via PageMemberPermission
       - All active members can VIEW the folder (no role restrictions)
       - Only officers + Kevin Barrett can EDIT the folder

    Attributes:
        page: Foreign key to the Page this permission applies to
        member: Foreign key to the Member granted EDIT access
    """

    page = models.ForeignKey(
        "Page", on_delete=models.CASCADE, related_name="member_permissions"
    )
    member = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="cms_page_permissions",
        help_text=(
            "Member granted EDIT access to this page. Applies in Django admin and "
            "the CMS UI (site editor) for both public and private pages. "
            "The Edit button will appear for this member on pages they're assigned to. "
            "For private pages, this also grants VIEW access wherever "
            "Page.can_user_access() is used."
        ),
    )

    class Meta:
        unique_together = ("page", "member")
        verbose_name = "Page Member Permission"
        verbose_name_plural = "Page Member Permissions"

    def __str__(self):
        return f"{self.page.title} - {self.member.full_display_name}"


class Page(models.Model):
    """
    CMS Page model supporting hierarchical content with role-based access control.

    Provides a flexible content management system with two independent access controls:
    1. VIEW permissions (is_public flag and PageRolePermission)
    2. EDIT permissions (PageMemberPermission - affects Django admin for all pages,
       and site editor for private pages only; public pages remain webmaster-only
       in site editor)

    Features:
    - Hierarchical page structure with parent-child relationships
    - Rich HTML content via TinyMCE integration
    - Automatic slug generation from titles
    - Role-based VIEW access control via PageRolePermission
    - Member-based EDIT access control via PageMemberPermission
    - File attachments via Document model

    View Access Control Logic:
    - Public pages (is_public=True): No VIEW restrictions (everyone can view)
    - Private pages (is_public=False, no roles): Active members only (VIEW restricted)
    - Role-restricted pages (is_public=False, with roles): Specific roles only (VIEW restricted)

    Edit Access Control Logic (Django Admin):
    - Officers (directors, secretaries, webmasters) can always edit
    - Members assigned via PageMemberPermission can edit
    - Edit permissions work independently of VIEW permissions:
      * Public pages can have assigned editors (page stays public)
      * Private pages can have assigned editors (member also gains VIEW access)

    Examples:
    1. Public page with editor: "Club Bylaws" (is_public=True, member=Secretary)
       - Everyone can VIEW the bylaws
       - Only officers + Secretary can EDIT in admin

    2. Private member-only page with editor: "Instructor Resources" (is_public=False, no roles, member=Chief Instructor)
       - All active members can VIEW
       - Only officers + Chief Instructor can EDIT in admin

    3. Private role-restricted page with editor: "Board Minutes" (is_public=False, roles=[director], member=Secretary)
       - Only directors can VIEW (due to role restriction)
       - Only officers + Secretary can EDIT in admin (Secretary also gains VIEW access)

    Attributes:
        title: Display name for the page
        slug: URL-friendly identifier (auto-generated if not provided)
        parent: Optional parent page for hierarchical structure
        content: Rich HTML content (TinyMCE field)
        is_public: Controls VIEW access level (public vs. private)
        role_permissions: Related PageRolePermission objects for VIEW access control
        member_permissions: Related PageMemberPermission objects for EDIT access control
    """

    title = models.CharField(max_length=200)
    slug = models.SlugField(
        max_length=100,
        unique=True,
        help_text="URL path for this page, e.g. 'club-documents', 'bylaws', etc.",
    )
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        related_name="children",
        on_delete=models.CASCADE,
        help_text="Parent directory (for subdirectories)",
    )
    content = HTMLField(blank=True)
    is_public = models.BooleanField(default=True)
    promote_to_navbar = models.BooleanField(
        default=False,
        help_text=(
            "Promote this page into the top navbar Resources drawer. "
            "Only webmasters and superusers may change this setting."
        ),
    )
    navbar_title = models.CharField(
        max_length=120,
        blank=True,
        help_text=(
            "Optional display title in the Resources drawer. "
            "If blank, page title is used."
        ),
    )
    navbar_rank = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[
            MinValueValidator(NAVBAR_RANK_MIN),
            MaxValueValidator(NAVBAR_RANK_MAX),
        ],
        help_text=(
            "Order in the Resources drawer when promoted. "
            "Lower ranks appear first (1-100)."
        ),
    )
    banner_image = models.ImageField(
        upload_to=upload_cms_banner,
        blank=True,
        null=True,
        help_text="Banner image displayed at top of the page with a parallax effect. "
        "The image is scaled to fit within the banner area to minimize cropping; slight "
        "vertical clipping may still occur due to the parallax implementation and fixed "
        "banner height. Depending on screen size and aspect ratio, empty space "
        "(letterboxing) may appear above/below or to the sides. Recommended source size "
        "is at least 1920x300px (desktop) or any wide panoramic image around a 6:1–5:1 "
        "aspect ratio. Approximate maximum banner height: 300px desktop, 200px tablet, "
        "150px mobile (very tall or narrow images will have more of their height hidden "
        "outside the visible banner area).",
    )
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "CMS Page"
        verbose_name_plural = "CMS Pages"
        unique_together = ("parent", "slug")

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        """
        Return the absolute URL path for this CMS page.

        For top-level pages: /cms/{slug}/
        For nested pages: /cms/{parent_slug}/{slug}/
        For multi-level nested pages: /cms/{grandparent_slug}/{parent_slug}/{slug}/

        Returns:
            str: The URL path for accessing this page
        """
        path_parts = [self.slug]
        current = self.parent
        while current:
            path_parts.insert(0, current.slug)
            current = current.parent
        return f"/cms/{'/'.join(path_parts)}/"

    def clean(self):
        """
        Validate business rules for CMS pages.

        Ensures that pages with role restrictions cannot be made public,
        maintaining security by preventing accidental exposure of restricted content.

        Also enforces MAX_CMS_DEPTH nesting limit (Issue #596).

        Raises:
            ValidationError: If attempting to make a page with role restrictions public,
                           or if nesting depth exceeds MAX_CMS_DEPTH

        Note:
            The public+role_permissions check is only applied to existing pages
            (with pk) since Many-to-Many relationships don't exist during initial
            creation. Other validations (e.g., navbar promotion rank and depth)
            run on both creates and updates.
        """
        from django.core.exceptions import ValidationError

        from cms.constants import MAX_CMS_DEPTH

        # Only check if this is an update (has pk) since M2M relations don't exist on create
        if self.pk and self.is_public and self.role_permissions.exists():
            raise ValidationError(
                "Public pages cannot have role restrictions. "
                "Set 'is_public' to False to enable role-based access control."
            )

        if self.promote_to_navbar and self.navbar_rank is None:
            raise ValidationError(
                {
                    "navbar_rank": (
                        "Navbar rank is required when 'Promote to navbar' is enabled."
                    )
                }
            )

        # Enforce maximum nesting depth (Issue #596)
        self._validate_depth()

    def effective_navbar_title(self):
        """Return the Resources drawer label for this page."""
        title = (self.navbar_title or "").strip()
        return title or self.title

    def _validate_depth(self):
        """Validate that page depth doesn't exceed MAX_CMS_DEPTH.

        Raises:
            ValidationError: If nesting depth exceeds MAX_CMS_DEPTH
        """
        from django.core.exceptions import ValidationError

        from cms.constants import MAX_CMS_DEPTH

        depth = 1  # Current page counts as depth 1
        current = self.parent
        while current:
            depth += 1
            if depth > MAX_CMS_DEPTH:
                raise ValidationError(
                    f"Cannot create page: maximum nesting depth of {MAX_CMS_DEPTH} levels would be exceeded. "
                    f"This page would be at level {depth}."
                )
            current = current.parent

    def save(self, *args, **kwargs):
        """
        Save the page with automatic slug generation and validation.

        Automatically generates a URL-friendly slug from the title if none provided,
        runs model validation, and fixes YouTube embeds to prevent Error 153.

        Args:
            *args, **kwargs: Standard Django save() parameters
        """
        if not self.slug:
            self.slug = slugify(self.title)

        # Run field validators and model clean() on all saves.
        self.full_clean()

        if self.pk:
            # Only fix YouTube embeds if content has changed
            old_content = Page.objects.get(pk=self.pk).content
            if old_content != self.content:
                self._fix_youtube_embeds()
        else:
            # New object, always check
            self._fix_youtube_embeds()

        super().save(*args, **kwargs)

    def _fix_youtube_embeds(self):
        """
        Automatically fix YouTube iframe embeds to prevent Error 153.

        Uses shared utility function to add referrerpolicy="strict-origin-when-cross-origin"
        to YouTube iframes for proper domain verification.
        """
        from .utils import fix_youtube_embeds

        fixed_content = fix_youtube_embeds(self.content)
        if fixed_content != self.content:
            self.content = fixed_content

    def has_role_restrictions(self):
        """
        Check if this page has any role-based access restrictions.

        Returns:
            bool: True if the page has role restrictions, False otherwise.
                 Public pages and pages without role permissions return False.
        """
        # Try to use prefetched data first to avoid extra queries
        if (
            hasattr(self, "_prefetched_objects_cache")
            and "role_permissions" in self._prefetched_objects_cache
        ):
            return len(self.role_permissions.all()) > 0
        return self.role_permissions.exists()

    def get_required_roles(self):
        """
        Get the list of member roles required to access this page.

        Returns:
            list[str]: List of role names (e.g., ['director', 'treasurer'])
                      required for access. Empty list if no role restrictions.

        Note:
            This method can cause database queries. For performance-sensitive
            code, use prefetch_related('role_permissions') on the queryset.
        """
        return list(self.role_permissions.values_list("role_name", flat=True))

    def can_user_access(self, user, request=None):
        """
        Check if a user can VIEW this page based on role-based access control.

        Access is granted using a four-tier system:
        1. Public pages: Accessible to everyone (including anonymous users)
        2. Private pages without restrictions: Accessible to all active members
        3. Role-restricted pages: Only accessible to members with required roles
        4. Users with EDIT permission: Can also VIEW (editors need to see content)

        Args:
            user: Django User instance (can be anonymous)
            request: Optional HttpRequest object (needed for kiosk session detection)

        Returns:
            bool: True if the user can access this page, False otherwise

        Access Logic:
            - Public pages (is_public=True): Always accessible
            - Private pages: Requires active membership status
            - Role restrictions: Uses OR logic - user needs ANY of the required roles
            - EDIT permission: Users who can edit can also view

        Note:
            This method controls VIEW access. For EDIT-only permission checks,
            see can_user_edit() and PageMemberPermission model.

        Examples:
            >>> page.is_public = True
            >>> page.can_user_access(anonymous_user)  # True

            >>> page.is_public = False  # No role restrictions
            >>> page.can_user_access(active_member)  # True

            >>> page.is_public = False
            >>> page.role_permissions.add(director_role)
            >>> page.can_user_access(director)  # True
            >>> page.can_user_access(regular_member)  # False

            >>> # User with EDIT permission can VIEW
            >>> page.member_permissions.create(member=aircraft_manager)
            >>> page.can_user_access(aircraft_manager)  # True (via EDIT permission)
        """
        if self.is_public:
            return True

        # Explicit page editors retain editor-implied view access, including
        # for private pages and inactive memberships. Kiosk sessions remain
        # the explicit exception for the ordinary membership gate below.
        from members.utils import is_active_member, is_kiosk_session

        kiosk_access = bool(request and is_kiosk_session(request))
        # Users with EDIT permission should also be able to VIEW
        # (editors need to see what they're editing)
        # Use thread-local storage to guard against recursion in a thread-safe manner
        checking_access_via_edit = getattr(
            _thread_locals, "checking_access_via_edit", None
        )
        if checking_access_via_edit is None:
            checking_access_via_edit = set()
            _thread_locals.checking_access_via_edit = checking_access_via_edit

        page_key = (
            self.pk,
            user.pk if user and getattr(user, "pk", None) is not None else None,
        )
        if page_key not in checking_access_via_edit:
            checking_access_via_edit.add(page_key)
            try:
                if self.can_user_edit(user):
                    return True
            finally:
                checking_access_via_edit.discard(page_key)

        if not kiosk_access and not is_active_member(user):
            return False

        # If no role restrictions, any active member can access
        if not self.has_role_restrictions():
            return True

        # Check if user has any of the required roles
        required_roles = self.get_required_roles()

        # Special case: if "active_member" is in required roles, any active member can access
        if "active_member" in required_roles:
            return True  # User already passed is_active_member check above

        # A global CMS view capability is intentionally not enough here: a
        # page's stored role restrictions must remain an independent boundary.
        # Officer compatibility is retained through the legacy helper, while
        # explicit page editors are handled above via can_user_edit().
        from .permissions import has_legacy_cms_officer_access

        return any(
            (
                has_legacy_cms_officer_access(user)
                if role in {"director", "secretary", "webmaster"}
                else getattr(user, role, False)
            )
            for role in required_roles
        )

    def can_user_edit(self, user):
        """
        Check if a user can EDIT this page.

        Edit permissions are granted to:
        1. Superusers
        2. Directors, Secretaries, and Webmasters (club officers)
        3. Members with explicit edit permission via PageMemberPermission

        Args:
            user: Django User instance

        Returns:
            bool: True if user can edit this page, False otherwise

        Note:
            Users with EDIT permission can also VIEW the page (see can_user_access).
            PageMemberPermission grants EDIT rights, and editors can see their content.

        Examples:
            >>> # Officer can always edit
            >>> page.can_user_edit(director)  # True

            >>> # Aircraft manager granted edit permission
            >>> page.member_permissions.create(member=aircraft_manager)
            >>> page.can_user_edit(aircraft_manager)  # True
            >>> page.can_user_access(aircraft_manager)  # True (via EDIT permission)
        """
        if not user or not user.is_authenticated:
            return False
        if not getattr(user, "is_active", False):
            return False

        # Check superuser first (cheap attribute check, avoids DB queries)
        if getattr(user, "is_superuser", False):
            return True

        # Check if user has explicit member permission for this page (may require DB query)
        if self.has_member_permission(user):
            return True

        from .permissions import has_cms_edit_access, has_legacy_cms_officer_access

        if has_cms_edit_access(user) or has_legacy_cms_officer_access(user):
            return True

        return False

    def has_member_permission(self, user):
        """
        Check if a specific member has explicit EDIT permission for this page.

        Args:
            user: Django User instance

        Returns:
            bool: True if user has explicit member permission

        Note:
            Uses prefetched data if available to avoid extra queries.
            This method checks EDIT permissions, not VIEW permissions.
        """
        if not user or not user.is_authenticated:
            return False

        # Try to use prefetched data first to avoid extra queries
        if (
            hasattr(self, "_prefetched_objects_cache")
            and "member_permissions" in self._prefetched_objects_cache
        ):
            return any(mp.member_id == user.id for mp in self.member_permissions.all())
        return self.member_permissions.filter(member=user).exists()

    def get_permitted_members(self):
        """
        Get the list of members with explicit access to this page.

        Returns:
            QuerySet: Members with explicit page access
        """
        from members.models import Member

        member_ids = self.member_permissions.values_list("member_id", flat=True)
        return Member.objects.filter(id__in=member_ids)


def upload_document_to(instance, filename):
    # Store files under cms/<page-slug>/<filename> for public, obfuscated for private
    page_slug = instance.page.slug if instance.page else "uncategorized"
    if instance.page and not instance.page.is_public:
        # Use obfuscated filename for restricted/private documents
        return upload_document_obfuscated(instance, filename)
    if filename.lower().endswith(".pdf"):
        return f"cms-pdfs/{page_slug}/{filename}"
    return f"cms/{page_slug}/{filename}"


class Document(models.Model):
    """A file attached to a CMS ``Page``.

    ``title`` is optional; the default ordering is by title (untitled first)
    and then by stored file path. ``file_size_bytes`` caches the file's size
    so that rendering a page does not have to ask storage for it, and
    ``save`` keeps it current.
    """

    page = models.ForeignKey(Page, related_name="documents", on_delete=models.CASCADE)
    file = models.FileField(upload_to=upload_document_to)
    title = models.CharField(max_length=255, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    file_size_bytes = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="Cached document size in bytes to avoid storage metadata lookups during page render.",
    )

    class Meta:
        verbose_name = "CMS Document"
        verbose_name_plural = "CMS Documents"
        ordering = ["title", "file"]  # Sort by title first, then filename

    def __str__(self):
        return self.title or self.file.name or ""

    def clean(self):
        """Reject a newly uploaded ``.pdf`` whose content is not a PDF.

        Only files being uploaded in this request are inspected; a file
        already in storage is not re-read.

        Raises:
            ValidationError: If the upload is named ``.pdf`` but does not
                start with the PDF header.
        """
        super().clean()
        filename = self.file.name or ""
        if not filename.lower().endswith(".pdf"):
            return

        uploaded_file = getattr(self.file, "_file", None)
        if not isinstance(uploaded_file, UploadedFile):
            return

        position = uploaded_file.tell()
        try:
            header = uploaded_file.read(5)
        finally:
            uploaded_file.seek(position)
        if header != b"%PDF-":
            raise ValidationError({"file": "PDF uploads must contain a PDF file."})

    def save(self, *args, **kwargs):
        """Save the document, keeping ``file_size_bytes`` and ``updated_at`` current.

        The cached size is refreshed for a new document, when the file has
        changed, or when no size is recorded yet. When ``update_fields`` is
        given, ``updated_at`` is always added to it, and the size is recomputed
        only if ``file`` is one of the fields. A storage error while reading
        the size is logged and does not block the save.
        """
        update_fields = kwargs.get("update_fields")
        refresh_size = False
        if self.file:
            if self._state.adding:
                refresh_size = True
            elif update_fields is None:
                # Refresh when size is missing or the file has changed.
                if self.file_size_bytes is None:
                    refresh_size = True
                elif self.pk:
                    previous_file = (
                        type(self)
                        .objects.filter(pk=self.pk)
                        .values_list("file", flat=True)
                        .first()
                    )
                    refresh_size = previous_file != self.file.name
            else:
                update_fields_set = set(update_fields)
                # Recompute only when the file itself is being updated.
                refresh_size = "file" in update_fields_set

        if update_fields is not None:
            update_fields_set = set(update_fields)
            update_fields_set.add("updated_at")
            kwargs["update_fields"] = tuple(update_fields_set)
            update_fields = kwargs["update_fields"]

        if refresh_size:
            try:
                self.file_size_bytes = self.file.size
                if update_fields is not None and "file_size_bytes" not in update_fields:
                    kwargs["update_fields"] = tuple(update_fields) + (
                        "file_size_bytes",
                    )
            except Exception as exc:
                # Keep save non-blocking if storage metadata is temporarily unavailable.
                logger.warning(
                    "Unable to determine file size for CMS document '%s': %s",
                    self.file.name,
                    exc,
                )
        super().save(*args, **kwargs)

    @property
    def is_pdf(self):
        """True if the file name ends in ``.pdf`` (case-insensitive)."""
        return (self.file.name or "").lower().endswith(".pdf")

    @property
    def extension(self):
        """The text after the last dot in the stored file name, in lower case.

        If the name contains no dot, the whole lower-cased name is returned.
        """
        return (self.file.name or "").split(".")[-1].lower()


def upload_external_pdf_cache_to(instance, filename):
    return f"external-pdf-cache/{filename}"


class ExternalPdfCache(models.Model):
    """Cached bytes for an allowlisted external PDF URL (Issue #1069 Phase 3).

    Populated by cms.pdf_proxy so a visitor's page view never triggers a
    direct, unbounded outbound fetch of a third-party URL; see
    CMS_EXTERNAL_PDF_PROXY_ALLOWED_HOSTS / CMS_EXTERNAL_PDF_PROXY_CACHE_TTL_SECONDS.
    """

    url = models.URLField(max_length=2000, unique=True)
    file = models.FileField(upload_to=upload_external_pdf_cache_to)
    content_hash = models.CharField(max_length=64)
    size_bytes = models.BigIntegerField()
    fetched_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "External PDF Cache Entry"
        verbose_name_plural = "External PDF Cache Entries"

    def __str__(self):
        return self.url


# Create your models here.


class HomePageContent(models.Model):
    """An editable HTML block for the home page or the site footer.

    Rows are not routed by URL. The home page view and the footer context
    processor each look one up by a fixed ``slug`` and ``audience`` pair, with
    separate rows for public visitors and for members. ``audience`` is part
    of that lookup key, not an access check. Gallery images are
    ``HomePageImage`` rows (``images``). Saving repairs YouTube embeds in the
    content when it has changed.
    """

    AUDIENCE_CHOICES = [
        ("public", "Public (not logged in)"),
        ("member", "Member (logged in)"),
    ]
    title = models.CharField(
        max_length=200, default="Welcome to the Skyline Soaring Members Site 🛫"
    )
    slug = models.SlugField(
        max_length=100,
        unique=True,
        help_text="URL path for this page, e.g. 'home', 'about', 'contact'",
    )
    audience = models.CharField(
        max_length=10,
        choices=AUDIENCE_CHOICES,
        default="public",
        help_text="Who should see this page content?",
    )
    content = HTMLField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "CMS Page Content"
        verbose_name_plural = "CMS Page Content"

    def __str__(self):
        return f"{self.title} [{self.audience}]"

    def save(self, *args, **kwargs):
        """Save with automatic YouTube embed fixes to prevent Error 153."""
        # Only fix YouTube embeds if content has changed
        if self.pk:
            old_content = HomePageContent.objects.get(pk=self.pk).content
            if old_content != self.content:
                self._fix_youtube_embeds()
        else:
            # New object, always check
            self._fix_youtube_embeds()
        super().save(*args, **kwargs)

    def _fix_youtube_embeds(self):
        """
        Automatically fix YouTube iframe embeds to prevent Error 153.

        Uses shared utility function to add referrerpolicy="strict-origin-when-cross-origin"
        to YouTube iframes for proper domain verification.
        """
        from .utils import fix_youtube_embeds

        fixed_content = fix_youtube_embeds(self.content)
        if fixed_content != self.content:
            self.content = fixed_content


class HomePageImage(models.Model):
    """An image belonging to a ``HomePageContent`` page.

    Images are shown in ``order``; ``caption`` is optional.
    """

    page = models.ForeignKey(
        HomePageContent, on_delete=models.CASCADE, related_name="images"
    )
    image = models.ImageField(upload_to=upload_homepage_gallery)
    caption = models.CharField(max_length=255, blank=True)
    order = models.PositiveIntegerField(default=0, help_text="Order for display")

    class Meta:
        ordering = ["order", "id"]
        verbose_name = "CMS Page Image"
        verbose_name_plural = "CMS Page Images"

    def __str__(self):
        return self.caption or f"Image {self.pk}"


# Site Feedback Model for Issue #117
class SiteFeedback(models.Model):
    """Feedback about the site submitted by a user (``user``).

    ``feedback_type`` is a bug report, feature request, help request or
    other, and ``referring_url`` records the page it was sent from.
    ``status`` is one of open (the default), in progress, resolved or closed;
    no order of transitions is enforced. ``admin_response`` and
    ``responded_by`` hold the reply. ``resolved_at`` is set by ``save`` when
    the status is resolved and no time is recorded yet; queryset updates,
    such as the admin bulk actions, bypass ``save`` and do not set it.
    """

    FEEDBACK_TYPE_CHOICES = [
        ("bug", "Bug Report"),
        ("feature", "Feature Request"),
        ("help", "Help Request"),
        ("other", "Other"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        help_text="User who submitted the feedback",
    )
    feedback_type = models.CharField(
        max_length=20, choices=FEEDBACK_TYPE_CHOICES, default="other"
    )
    referring_url = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text="URL path of the page where feedback was submitted from",
    )
    subject = models.CharField(max_length=200)
    message = HTMLField(help_text="Detailed feedback message")

    # Status tracking
    STATUS_CHOICES = [
        ("open", "Open"),
        ("in_progress", "In Progress"),
        ("resolved", "Resolved"),
        ("closed", "Closed"),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="open")

    # Admin response
    admin_response = HTMLField(blank=True, null=True)
    responded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="feedback_responses",
        help_text="Webmaster who responded to this feedback",
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Site Feedback"
        verbose_name_plural = "Site Feedback"

    def __str__(self):
        return f"{self.get_feedback_type_display()}: {self.subject} - {self.user.full_display_name}"

    def save(self, *args, **kwargs):
        """Save, setting ``resolved_at`` if the status is resolved and it is unset."""
        # Auto-set resolved_at when status changes to resolved
        if self.status == "resolved" and not self.resolved_at:
            from django.utils import timezone

            self.resolved_at = timezone.now()
        super().save(*args, **kwargs)


# Visitor Contact Model for Issue #70
class VisitorContact(models.Model):
    """
    Model to store contact form submissions from visitors (non-members).
    Replaces the need to expose welcome@skylinesoaring.org to spam.
    """

    name = models.CharField(max_length=100, help_text="Visitor's full name")
    email = models.EmailField(help_text="Visitor's email address for follow-up")
    phone = models.CharField(
        max_length=20, blank=True, null=True, help_text="Optional phone number"
    )
    subject = models.CharField(
        max_length=200, help_text="Brief subject line for the inquiry"
    )
    message = models.TextField(help_text="Detailed message from the visitor")

    # Metadata
    ip_address = models.GenericIPAddressField(
        null=True, blank=True, help_text="IP address for spam prevention"
    )
    submitted_at = models.DateTimeField(auto_now_add=True)

    # Status tracking
    STATUS_CHOICES = [
        ("new", "New"),
        ("read", "Read"),
        ("responded", "Responded"),
        ("closed", "Closed"),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="new")

    # Admin tracking
    handled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="Member who handled this inquiry",
    )
    admin_notes = models.TextField(
        blank=True, null=True, help_text="Internal notes for member managers"
    )

    class Meta:
        ordering = ["-submitted_at"]
        verbose_name = "Visitor Contact"
        verbose_name_plural = "Visitor Contacts"

    def __str__(self):
        return (
            f"{self.name} - {self.subject} ({self.submitted_at.strftime('%Y-%m-%d')})"
        )
