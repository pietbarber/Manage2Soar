"""Post-commit masthead-logo file cleanup shared by the admin and manage views.

Deleting a replaced or cleared logo before the surrounding transaction
commits would destroy the file a rolled-back save still references, so
every call site defers the deletion to ``transaction.on_commit`` (issue
#1374 PR review). Outside an atomic block ``on_commit`` runs the callback
immediately, which keeps direct calls (shell, some tests) working.
"""

import logging

from django.core.files.storage import default_storage
from django.db import transaction

logger = logging.getLogger(__name__)


def schedule_logo_deletion(logo_name):
    """Schedule ``logo_name`` for deletion once the current transaction commits.

    No-op for an empty name. A storage failure inside the callback is
    logged, not raised: the database change has already committed by then,
    and an orphaned file is an operations concern rather than a
    user-facing error.
    """
    if not logo_name:
        return

    def _delete():
        try:
            default_storage.delete(logo_name)
        except Exception:  # noqa: BLE001 — cleanup must not mask the commit
            logger.warning(
                "Newsletter logo %s could not be deleted after commit.",
                logo_name,
                exc_info=True,
            )

    transaction.on_commit(_delete)
