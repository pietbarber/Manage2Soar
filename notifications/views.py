"""Views for listing and dismissing a member's own notifications.

Both views are wrapped in ``members.decorators.active_member_required``.
The list shows ``services.get_display_notifications``, the same set as the
page-top block. Dismissal is POST-only, is limited to the requesting user's own
notifications, and redirects back to the referring page when that is on
the request's host, otherwise to ``/``.
"""

from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from members.decorators import active_member_required

from .models import Notification
from .services import get_display_notifications


@active_member_required
def notifications_list(request):
    notifications = get_display_notifications(request.user)
    return render(
        request,
        "notifications/notifications_list.html",
        {"notifications": notifications},
    )


@active_member_required
@require_POST
def dismiss_notification(request, pk):
    notification = get_object_or_404(Notification, pk=pk, user=request.user)
    notification.dismissed = True
    notification.save()
    # Validate referer to prevent open redirect - inlined for CodeQL visibility
    referer = request.headers.get("referer")
    if referer and url_has_allowed_host_and_scheme(
        referer, allowed_hosts={request.get_host()}
    ):
        return redirect(referer)
    return redirect("/")
