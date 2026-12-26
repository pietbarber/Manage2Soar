"""Template context processor that supplies the member's notifications.

``notifications`` is appended to the template context processors in
``manage2soar/settings.py``. For an authenticated user it adds
``services.get_display_notifications(user)`` to the context as
``notifications``; for anyone else it adds an empty list.
"""

from .services import get_display_notifications


def notifications(request):
    if request.user.is_authenticated:
        return {"notifications": get_display_notifications(request.user)}
    return {"notifications": []}
