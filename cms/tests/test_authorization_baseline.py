"""Characterization tests for the pre-resolver CMS authorization behavior."""

import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import AnonymousUser, Group, Permission
from django.test import RequestFactory
from django.urls import reverse

from cms.admin import ExternalPdfCacheAdmin, PageAdmin
from cms.models import (
    ExternalPdfCache,
    HomePageContent,
    Page,
    PageMemberPermission,
    PageRolePermission,
)
from cms.views import can_create_in_directory, can_edit_page
from members.models import Member, RoleMetadata


@pytest.fixture
def principals(db):
    def make(username, **kwargs):
        return Member.objects.create_user(
            username=username,
            password="pass",
            membership_status=kwargs.pop("membership_status", "Full Member"),
            **kwargs,
        )

    director_viewer = make("baseline-director-viewer")
    director_group = Group.objects.get(role_metadata__key="directors")
    director_group.permissions.remove(
        *director_group.permissions.filter(
            content_type__app_label="cms", codename="change_page"
        )
    )
    director_viewer.groups.add(director_group)
    return {
        "director_viewer": director_viewer,
        "anonymous": AnonymousUser(),
        "inactive": make("baseline-inactive", membership_status="Non-Member"),
        "member": make("baseline-member"),
        "director": make("baseline-director", director=True),
        "secretary": make("baseline-secretary", secretary=True),
        "webmaster": make("baseline-webmaster", webmaster=True),
        "superuser": make("baseline-superuser", is_staff=True, is_superuser=True),
        "kiosk": make("baseline-kiosk", membership_status="Non-Member"),
        "editor": make("baseline-editor"),
    }


@pytest.fixture
def pages(db):
    public = Page.objects.create(title="Public", slug="baseline-public")
    private = Page.objects.create(
        title="Private", slug="baseline-private", is_public=False
    )
    restricted = Page.objects.create(
        title="Restricted", slug="baseline-restricted", is_public=False
    )
    PageRolePermission.objects.create(page=restricted, role_name="director")
    return {"public": public, "private": private, "restricted": restricted}


def kiosk_request(user):
    request = RequestFactory().get("/")
    request.user = user
    request.session = {"is_kiosk_authenticated": True}
    return request


@pytest.mark.django_db
@pytest.mark.parametrize(
    "page_name, principal, expected",
    [
        ("public", "anonymous", True),
        ("public", "inactive", True),
        ("private", "anonymous", False),
        ("private", "inactive", False),
        ("private", "member", True),
        ("restricted", "member", False),
        ("restricted", "director_viewer", True),
    ],
)
def test_page_view_baseline(pages, principals, page_name, principal, expected):
    assert pages[page_name].can_user_access(principals[principal]) is expected


@pytest.mark.django_db
def test_private_page_role_rows_use_or_semantics(pages, principals):
    page = pages["restricted"]
    PageRolePermission.objects.create(page=page, role_name="treasurer")
    principals["member"].treasurer = True
    principals["member"].save(update_fields=["treasurer"])
    assert not page.can_user_access(principals["member"])
    principals["member"].groups.add(Group.objects.get(role_metadata__key="treasurer"))

    assert page.can_user_access(principals["member"]) is True


@pytest.mark.django_db
def test_global_cms_view_capability_does_not_bypass_page_role_restriction(
    pages, principals
):
    view_only_group = Group.objects.create(name="CMS Viewers")
    RoleMetadata.objects.create(
        group=view_only_group,
        key="cms_viewers",
        display_name="CMS Viewers",
    )
    view_only_group.permissions.add(
        Permission.objects.get(
            content_type__app_label="cms",
            content_type__model="page",
            codename="view_page",
        )
    )
    principals["member"].groups.add(view_only_group)

    assert principals["member"].has_perm("cms.view_page") is True
    assert pages["restricted"].can_user_access(principals["member"]) is False

    principals["member"].director = True
    principals["member"].save(update_fields=["director"])
    principals["member"].groups.add(Group.objects.get(role_metadata__key="directors"))
    assert pages["restricted"].can_user_access(principals["member"]) is True


@pytest.mark.django_db
def test_required_role_and_editor_context_still_grant_view(pages, principals):
    assert not pages["restricted"].can_user_access(principals["director"])
    group = Group.objects.get(role_metadata__key="directors")
    principals["director"].groups.add(group)
    assert pages["restricted"].can_user_access(principals["director"])
    principals["director"].groups.remove(group)
    director = Member.objects.get(pk=principals["director"].pk)
    assert director.director
    assert not pages["restricted"].can_user_access(director)

    PageMemberPermission.objects.create(
        page=pages["restricted"], member=principals["editor"]
    )
    assert pages["restricted"].can_user_access(principals["editor"]) is True


@pytest.mark.django_db
def test_homepage_editor_requires_configured_permission(client, principals):
    webmaster = principals["webmaster"]
    homepage = HomePageContent.objects.filter(audience="public").first()
    assert homepage is not None
    url = reverse("cms:edit_homepage", args=[homepage.pk])
    client.force_login(webmaster)
    assert client.get(url).status_code == 403
    webmaster.groups.add(Group.objects.get(role_metadata__key="webmasters"))
    assert client.get(url).status_code == 200


@pytest.mark.django_db
def test_editor_grant_implies_view_on_private_page_but_not_edit_for_everyone(
    pages, principals
):
    page = pages["restricted"]
    PageMemberPermission.objects.create(page=page, member=principals["editor"])

    assert page.can_user_access(principals["editor"]) is True
    assert page.can_user_edit(principals["editor"]) is True
    assert page.can_user_edit(principals["member"]) is False


@pytest.mark.django_db
def test_inactive_explicit_page_editor_retains_private_page_view(pages, principals):
    page = pages["private"]
    editor = principals["editor"]
    editor.membership_status = "Non-Member"
    editor.save(update_fields=["membership_status"])
    # Model membership deactivation normally disables the account too; this
    # isolates the explicit page-permission policy for an authenticated active
    # account whose membership status is inactive.
    type(editor).objects.filter(pk=editor.pk).update(is_active=True)
    editor.refresh_from_db()
    PageMemberPermission.objects.create(page=page, member=editor)

    assert page.can_user_edit(editor) is True
    assert page.can_user_access(editor) is True


@pytest.mark.django_db
@pytest.mark.parametrize("officer", ["director", "secretary", "webmaster"])
def test_inactive_legacy_cms_officer_flag_does_not_grant_page_edit(
    pages, principals, officer
):
    user = principals[officer]
    setattr(user, officer, True)
    user.membership_status = "Non-Member"
    user.save(update_fields=[officer, "membership_status"])
    # Model membership deactivation normally disables the account too; this
    # isolates the legacy CMS policy for an authenticated active account whose
    # membership status is inactive.
    type(user).objects.filter(pk=user.pk).update(is_active=True)
    user.refresh_from_db()
    request = RequestFactory().get("/admin/cms/page/")
    request.user = user

    assert pages["private"].can_user_edit(user) is False
    assert (
        PageAdmin(Page, AdminSite()).has_change_permission(request, pages["private"])
        is False
    )


@pytest.mark.django_db
def test_member_editor_can_edit_public_page_without_changing_visibility(
    pages, principals
):
    page = pages["public"]
    PageMemberPermission.objects.create(page=page, member=principals["editor"])
    assert page.is_public is True
    assert can_edit_page(principals["editor"], page) is True


@pytest.mark.django_db
def test_webmaster_flag_requires_page_capability_for_edit_endpoint(
    client, pages, principals
):
    user = principals["webmaster"]
    page = pages["private"]
    url = reverse("cms:edit_page", kwargs={"page_id": page.pk})
    list_url = reverse("admin:cms_page_changelist")
    client.force_login(user)
    assert client.get(url).status_code == 403
    assert client.get(list_url).status_code == 403
    permission = Permission.objects.get(
        content_type__app_label="cms", codename="change_page"
    )
    user.user_permissions.add(permission)
    user = Member.objects.get(pk=user.pk)
    client.force_login(user)
    assert client.get(url).status_code == 200
    view_permission = Permission.objects.get(
        content_type__app_label="cms", codename="view_page"
    )
    user.user_permissions.add(view_permission)
    user = Member.objects.get(pk=user.pk)
    client.force_login(user)
    assert client.get(list_url).status_code == 200
    user.user_permissions.remove(view_permission)
    user = Member.objects.get(pk=user.pk)
    client.force_login(user)
    assert client.get(list_url).status_code == 200
    user.user_permissions.remove(permission)
    user = Member.objects.get(pk=user.pk)
    client.force_login(user)
    assert client.get(list_url).status_code == 403
    assert client.get(url).status_code == 403


@pytest.mark.django_db
def test_kiosk_request_bypasses_membership_only_for_page_view(pages, principals):
    kiosk = principals["kiosk"]
    assert pages["private"].can_user_access(kiosk) is False
    assert pages["private"].can_user_access(kiosk, kiosk_request(kiosk)) is True
    assert pages["restricted"].can_user_access(kiosk, kiosk_request(kiosk)) is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "page_name, principal, expected",
    [
        ("public", "anonymous", False),
        ("public", "member", False),
        ("public", "director", False),
        ("private", "member", False),
        ("private", "director", False),
        ("restricted", "director", False),
        ("restricted", "editor", False),
        ("public", "webmaster", False),
        ("private", "superuser", True),
    ],
)
def test_page_edit_baseline(pages, principals, page_name, principal, expected):
    assert can_edit_page(principals[principal], pages[page_name]) is expected


@pytest.mark.django_db
def test_create_baseline_is_webmaster_only_at_root_and_parent_edit_under_directory(
    pages, principals
):
    assert can_create_in_directory(principals["member"], None) is False
    principals["webmaster"].groups.add(
        Group.objects.get(role_metadata__key="webmasters")
    )
    assert can_create_in_directory(principals["webmaster"], None) is True
    assert can_create_in_directory(principals["member"], pages["public"]) is False
    assert can_create_in_directory(principals["director"], pages["public"]) is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "page_name, principal, expected_status",
    [
        ("public", "anonymous", 200),
        ("private", "anonymous", 302),
        ("private", "member", 200),
        ("restricted", "member", 302),
        ("restricted", "director_viewer", 200),
    ],
)
def test_page_route_statuses(
    client, pages, principals, page_name, principal, expected_status
):
    user = principals[principal]
    if getattr(user, "is_authenticated", False):
        client.force_login(user)
    response = client.get(pages[page_name].get_absolute_url())
    assert response.status_code == expected_status


@pytest.mark.django_db
def test_kiosk_page_route_uses_session_membership_bypass(client, pages, principals):
    client.force_login(principals["kiosk"])
    session = client.session
    session["is_kiosk_authenticated"] = True
    session.save()
    assert client.get(pages["private"].get_absolute_url()).status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize(
    "principal, expected_status",
    [
        ("anonymous", 302),
        ("member", 403),
        ("director", 403),
        ("webmaster", 403),
        ("editor", 200),
    ],
)
def test_edit_route_statuses(client, pages, principals, principal, expected_status):
    if principal != "anonymous":
        client.force_login(principals[principal])
    PageMemberPermission.objects.get_or_create(
        page=pages["private"], member=principals["editor"]
    )
    response = client.get(reverse("cms:edit_page", args=[pages["private"].pk]))
    assert response.status_code == expected_status


@pytest.mark.django_db
def test_private_ancestor_blocks_public_child_route(client, pages, principals):
    parent = Page.objects.create(
        title="Private parent", slug="baseline-parent", is_public=False
    )
    PageRolePermission.objects.create(page=parent, role_name="director")
    child = Page.objects.create(
        title="Public child", slug="baseline-child", parent=parent, is_public=True
    )
    client.force_login(principals["member"])
    assert client.get(child.get_absolute_url()).status_code == 302
    principals["director"].groups.add(Group.objects.get(role_metadata__key="directors"))
    client.force_login(principals["director"])
    assert client.get(child.get_absolute_url()).status_code == 200


@pytest.mark.django_db
def test_page_admin_change_uses_page_editor_logic_without_membership_gate(
    pages, principals
):
    admin = PageAdmin(Page, AdminSite())
    request = RequestFactory().get("/admin/")
    request.user = principals["editor"]
    PageMemberPermission.objects.create(page=pages["private"], member=request.user)
    assert admin.has_change_permission(request, pages["private"]) is True


@pytest.mark.django_db
def test_page_admin_navbar_fields_are_readonly_except_webmaster_or_superuser(
    principals, pages
):
    admin = PageAdmin(Page, AdminSite())
    request = RequestFactory().get("/admin/")
    request.user = principals["director"]
    assert set(admin.get_readonly_fields(request, pages["public"])) >= {
        "promote_to_navbar",
        "navbar_title",
        "navbar_rank",
    }
    request.user = principals["webmaster"]
    request.user.groups.add(Group.objects.get(role_metadata__key="webmasters"))
    assert not set(admin.get_readonly_fields(request, pages["public"])) & {
        "promote_to_navbar",
        "navbar_title",
        "navbar_rank",
    }


@pytest.mark.django_db
def test_external_pdf_cache_admin_uses_model_permissions(principals):
    cache_admin = ExternalPdfCacheAdmin(ExternalPdfCache, AdminSite())
    request = RequestFactory().get("/admin/cms/externalpdfcache/")
    request.user = principals["member"]
    assert not cache_admin.has_module_permission(request)
    assert not cache_admin.has_view_permission(request)
    assert not cache_admin.has_delete_permission(request)

    view = Permission.objects.get(
        content_type__app_label="cms", codename="view_externalpdfcache"
    )
    delete = Permission.objects.get(
        content_type__app_label="cms", codename="delete_externalpdfcache"
    )
    request.user.user_permissions.add(view)
    request.user = Member.objects.get(pk=request.user.pk)
    assert cache_admin.has_module_permission(request)
    assert cache_admin.has_view_permission(request)
    assert not cache_admin.has_delete_permission(request)
    request.user.user_permissions.add(delete)
    request.user = Member.objects.get(pk=request.user.pk)
    assert cache_admin.has_delete_permission(request)
    assert not cache_admin.has_add_permission(request)
    assert not cache_admin.has_change_permission(request)


@pytest.mark.django_db
def test_admin_requires_root_permission_for_creation_and_move(principals, pages):
    from django.core.exceptions import PermissionDenied

    page_admin = PageAdmin(Page, AdminSite())
    request = RequestFactory().post("/admin/cms/page/add/")
    request.user = principals["webmaster"]
    request.user.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="cms", codename__in=["add_page", "change_page"]
        )
    )
    page = Page(title="Child", slug="root-grant-test")
    with pytest.raises(PermissionDenied):
        page_admin.save_model(request, page, None, False)
    page.parent = pages["public"]
    page.save()
    page.parent = None
    with pytest.raises(PermissionDenied):
        page_admin.save_model(request, page, None, True)
    page.refresh_from_db()
    assert page.parent_id == pages["public"].pk


@pytest.mark.django_db
def test_page_editor_cannot_move_child_to_root(client, principals, pages):
    page = pages["private"]
    page.parent = pages["public"]
    page.save()
    editor = principals["editor"]
    PageMemberPermission.objects.create(page=page, member=editor)
    PageMemberPermission.objects.create(page=pages["public"], member=editor)
    client.force_login(editor)
    response = client.post(
        reverse("cms:edit_page", args=[page.pk]),
        {
            "title": page.title,
            "slug": page.slug,
            "content": "updated",
            "parent": "",
            "documents-TOTAL_FORMS": "0",
            "documents-INITIAL_FORMS": "0",
        },
    )
    assert response.status_code == 403
    page.refresh_from_db()
    assert page.parent_id == pages["public"].pk


@pytest.mark.django_db
@pytest.mark.parametrize("missing", ["source", "destination"])
def test_scoped_move_requires_both_directories(client, principals, pages, missing):
    from django.core.exceptions import PermissionDenied

    editor = principals["editor"]
    source, destination = pages["restricted"], pages["public"]
    child = Page.objects.create(title="Child", slug="nested-child", parent=source)
    PageMemberPermission.objects.create(page=child, member=editor)
    PageMemberPermission.objects.create(
        page=destination if missing == "source" else source, member=editor
    )
    client.force_login(editor)
    data = {
        "title": child.title,
        "slug": child.slug,
        "parent": destination.pk,
        "content": "updated",
        "documents-TOTAL_FORMS": "0",
        "documents-INITIAL_FORMS": "0",
    }
    url = reverse("cms:edit_page", args=[child.pk])
    assert client.post(url, data).status_code == 403
    request = RequestFactory().post("/admin/")
    request.user = editor
    child.parent = destination
    with pytest.raises(PermissionDenied):
        PageAdmin(Page, AdminSite()).save_model(request, child, None, True)
    child.refresh_from_db()
    assert child.parent == source
    PageMemberPermission.objects.create(
        page=source if missing == "source" else destination, member=editor
    )
    assert client.post(url, data).status_code == 302
    child.refresh_from_db()
    assert child.parent == destination


@pytest.mark.django_db
def test_active_staff_nonmember_can_browse_pages_with_model_grants(
    client, principals, pages
):
    viewer = principals["inactive"]
    Member.objects.filter(pk=viewer.pk).update(is_active=True, is_staff=True)
    viewer.refresh_from_db()
    viewer.user_permissions.add(
        Permission.objects.get(content_type__app_label="cms", codename="change_page")
    )
    client.force_login(viewer)

    assert client.get(reverse("admin:cms_page_changelist")).status_code == 200
    detail = reverse("admin:cms_page_change", args=[pages["public"].pk])
    assert client.get(detail).status_code == 200
    assert client.post(detail, {"title": "Changed"}).status_code == 403


@pytest.mark.django_db
def test_canonical_page_audience_survives_group_rename(pages, principals):
    Group.objects.filter(role_metadata__key="directors").update(name="Club Board")

    assert pages["restricted"].can_user_access(principals["director_viewer"])


@pytest.mark.django_db
def test_admin_rejected_move_preserves_page_and_parent(client, principals):
    user = principals["editor"]
    Member.objects.filter(pk=user.pk).update(is_staff=True)
    user.refresh_from_db()
    user.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="cms",
            codename__in=["change_page", "change_pagememberpermission"],
        )
    )
    parent = Page.objects.create(title="Source", slug="admin-move-source")
    page = Page.objects.create(
        title="Original", slug="admin-move-child", parent=parent, content="Original"
    )
    grant = PageMemberPermission.objects.create(page=page, member=user)
    client.force_login(user)
    url = reverse("admin:cms_page_change", args=[page.pk])
    form_page = client.get(url)
    assert form_page.status_code == 200
    data = {
        "title": "Changed",
        "slug": page.slug,
        "parent": "",
        "content": "Changed",
        "is_public": "on",
        "_save": "Save",
    }
    for inline in form_page.context["inline_admin_formsets"]:
        prefix = inline.formset.prefix
        if inline.formset.model is PageMemberPermission:
            data[f"{prefix}-TOTAL_FORMS"] = 1
            data[f"{prefix}-INITIAL_FORMS"] = 1
            data[f"{prefix}-0-id"] = grant.pk
            data[f"{prefix}-0-page"] = page.pk
            data[f"{prefix}-0-member"] = principals["member"].pk
        else:
            data[f"{prefix}-TOTAL_FORMS"] = 0
            data[f"{prefix}-INITIAL_FORMS"] = 0

    assert client.post(url, data).status_code == 403
    page.refresh_from_db()
    assert (page.parent_id, page.title, page.content) == (
        parent.pk,
        "Original",
        "Original",
    )
    grant.refresh_from_db()
    assert grant.member_id == user.pk
