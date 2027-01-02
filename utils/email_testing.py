"""Test helpers for inspecting ``mail.outbox`` message content.

django-stubs types email alternative and attachment content as
``_AttachmentContent`` (``bytes | EmailMessage | Message | SafeMIMEText |
str``), while the test mail backend stores outbox content as passed,
typically plain ``bytes`` or ``str``.  The union does not satisfy
``assertIn``'s container parameter, so tests decode the stored value to
``str`` through :func:`email_text` instead of scattering ``# type:
ignore`` comments across assertions.
"""

from __future__ import annotations


def email_text(content: object) -> str:
    """Return stored email content as ``str`` for substring assertions.

    Outbox alternative/attachment content is usually ``bytes`` or ``str``
    at runtime; bytes are decoded as UTF-8.  Any other value falls back to
    ``str()`` so unexpected content still produces a readable assertion
    failure rather than a ``TypeError``.
    """
    if isinstance(content, bytes):
        return content.decode()
    return str(content)
