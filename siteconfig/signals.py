"""Signal handlers for the siteconfig app.

``MembershipStatus.delete()`` (the single-instance override) cannot cover
queryset-level deletes: ``MembershipStatus.objects.filter(...).delete()``
bypasses the model's ``delete()`` entirely. The cleanup of
``SiteConfiguration.new_member_status`` therefore also lives here as a
``post_delete`` receiver, which fires for every delete path (#1061 review).
"""

from django.db import transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver


@receiver(post_delete, sender="siteconfig.MembershipStatus")
def clear_new_member_status_reference(sender, instance, using, **kwargs):
    """Blank any site config pointing at a deleted membership status.

    ``SiteConfiguration.new_member_status`` stores the status's display
    name; leaving a dangling name behind would make every later approval
    fail validation. Idempotent with the single-instance ``delete()``
    override, which blanks the same rows.
    """
    # Imported here, not at module level: the cache-clear function is looked
    # up on ``members.utils.membership`` at call time so tests (and any
    # other monkeypatching of the source module) take effect.
    from members.utils.membership import clear_active_membership_statuses_cache

    from .models import SiteConfiguration

    SiteConfiguration.objects.using(using).filter(
        new_member_status=instance.name
    ).update(new_member_status="")
    # Invalidate immediately so later writes in the same transaction see
    # the new status policy; on_commit covers requests after a commit too.
    clear_active_membership_statuses_cache()
    transaction.on_commit(clear_active_membership_statuses_cache, using=using)
