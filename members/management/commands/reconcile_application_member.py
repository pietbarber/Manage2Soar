"""
One-time reconciliation of a membership application against duplicate
member records created by the SSA-number conflict incident (#1061).

Scenario: an application was approved after the coordinator removed the
applicant's SSA member number because the approval failed with a raw
uniqueness error. That created a duplicate Member for a person who already
had a record (possibly with years of flight history). This command relinks
the application to the survivor record and retires the duplicate.

Defaults to a dry run; pass --apply to make changes. The dry run prints the
full plan, including every related object on both member records. --apply is
refused while the duplicate still holds activity that must be reviewed or
migrated first (flights, billing, social-auth associations, account state
such as passwords or logins, emergency contacts the application cannot
carry over, etc.); only inert profile metadata is ignored by that check.

Every check runs twice for --apply: once for the plan, then again under row
locks inside the apply transaction, so state that changes in between cannot
slip through.
"""

from django.core.exceptions import ObjectDoesNotExist
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models.fields.related import ForeignObjectRel
from django.db.models.fields.reverse_related import OneToOneRel

from members.constants.locations import normalize_us_state
from members.models import Member
from members.models_applications import MembershipApplication
from members.services.member_administration import (
    CLUB_ROLES,
    has_protected_authority,
)
from members.utils.membership import get_active_membership_statuses

RETIREMENT_STATUS = "Non-Member"

# Reverse accessors on Member whose contents may safely stay on a retired
# duplicate: inert profile metadata or bookkeeping that holds no flight /
# billing activity and no credentials. Anything NOT listed here (flights,
# logsheet payments, billing ledger, social-auth/Google associations, role
# assignments, admin audit and revision history, ...) blocks --apply until
# the operator reviews or migrates it — fail closed, because this command
# deactivates an account. ``emergency_contacts`` is exempt from the generic
# block but gap-checked separately (see _emergency_contact_gaps);
# ``membership_applications`` is counted with the reconciled application
# excluded (see _retire_related_counts).
_NON_BLOCKING_ACCESSORS = frozenset(
    {
        "biography",  # profile blurb
        "member_profile",  # self-referential profile extension
        "emergency_contacts",  # gap-checked by _emergency_contact_gaps
        "member_tags",  # inert labels
        "tag_assignments",  # inert label assignments
    }
)


def _reconciled_note(keep_pk, retire_pk):
    """Audit note appended to the application, and the pair marker it
    embeds. Built in one place so the idempotency/retry check below cannot
    drift from the text that is actually written."""
    pair_marker = (
        f"relinked to Member #{keep_pk}; duplicate Member #{retire_pk} retired"
    )
    note = (
        f"Reconciled SSA-conflict duplicate (#1061): application {pair_marker} "
        f"as {RETIREMENT_STATUS!r} and deactivated."
    )
    return pair_marker, note


class Command(BaseCommand):
    help = (
        "Relink a membership application to the survivor member record and "
        "retire the duplicate member created during the SSA-conflict incident "
        "(#1061). Dry run unless --apply is given."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--application-id",
            required=True,
            help="application_id (uuid) of the membership application to reconcile",
        )
        parser.add_argument(
            "--keep-member-id",
            type=int,
            required=True,
            help="pk of the member record that survives (the historical record)",
        )
        parser.add_argument(
            "--retire-member-id",
            type=int,
            required=True,
            help="pk of the duplicate member record to retire",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually make the changes (default is a dry run)",
        )

    def _describe_member(self, member):
        return (
            f"Member #{member.pk}: {member.get_full_name()} "
            f"(username={member.username}, email={member.email})\n"
            f"    membership_status={member.membership_status!r}, "
            f"is_active={member.is_active}, "
            f"SSA_member_number={member.SSA_member_number!r}"
        )

    def _related_object_counts(self, member):
        """Count objects related to this member.

        Enumerates ``Member._meta`` and includes every reverse relation
        (auto-created FK/M2M/O2O) plus Member's *forward* many-to-many
        fields (``groups``, ``user_permissions`` — account credentials that
        must be reviewed before deactivation). Forward concrete FK/O2O
        fields defined on Member itself are excluded. For a reverse relation
        ``remote_field.model`` is the *declaring* model (e.g. Flight), not
        Member, so filtering on it silently skipped every reverse relation.
        A present reverse one-to-one counts as one (``getattr`` raises
        rather than returning a queryset).

        Any failure to enumerate a relation propagates: this command fails
        closed, so an unreadable relation must abort rather than be skipped.

        Returns a list of ``(label, accessor, count)`` triples.
        """
        results = []
        for field in Member._meta.get_fields():
            # Keep only relations: reverse FK/M2M/O2O (auto-created) plus
            # Member's own forward many-to-many fields (``groups``,
            # ``user_permissions``), which carry account credentials.
            # Forward concrete FK/O2O fields (including the self-referential
            # user / last_updated_by links) and the primary key point away
            # from Member and are excluded.
            if not isinstance(field, ForeignObjectRel) and not field.many_to_many:
                continue
            # ``get_accessor_name`` exists on reverse relations only; for a
            # forward M2M the attribute on Member is the field name itself.
            # Reverse relations always have an accessor name; the ``or
            # field.name`` fallback only narrows the type for checkers.
            if isinstance(field, ForeignObjectRel):
                accessor = field.get_accessor_name() or field.name
            else:
                accessor = field.name
            related_model = getattr(field, "related_model", None)
            label = (
                f"{related_model.__name__}.{accessor}"
                if related_model is not None
                else accessor
            )
            if isinstance(field, OneToOneRel):
                try:
                    getattr(member, accessor)
                except ObjectDoesNotExist:
                    continue
                results.append((label, accessor, 1))
            else:
                count = getattr(member, accessor).count()
                if count:
                    results.append((label, accessor, count))
        return results

    def _related_counts(self, member):
        """``_related_object_counts`` wrapped so enumeration failures abort
        the command instead of silently under-reporting activity."""
        try:
            return self._related_object_counts(member)
        except ObjectDoesNotExist:
            # One-to-one accessors already handle this; anything else that
            # escapes means the enumeration itself is unreliable.
            raise CommandError(
                f"Could not enumerate related objects for Member #{member.pk}. "
                "Refusing to continue — this command fails closed because it "
                "deactivates an account."
            )
        except Exception as exc:  # noqa: BLE001 - converted to CommandError
            raise CommandError(
                f"Could not enumerate related objects for Member "
                f"#{member.pk}: {exc!r}. Refusing to continue — this command "
                "fails closed because it deactivates an account."
            ) from exc

    def _retire_related_counts(self, retire, application):
        """Related-object counts for the retire record.

        The application being reconciled is excluded from
        ``membership_applications`` — relinking it is the point of the
        command. Any *other* application on the duplicate is real activity
        and blocks --apply like everything outside the inert allowlist.
        """
        counts = self._related_counts(retire)
        adjusted = []
        for label, accessor, count in counts:
            if accessor == "membership_applications":
                count = retire.membership_applications.exclude(
                    pk=application.pk
                ).count()
                if not count:
                    continue
            adjusted.append((label, accessor, count))
        return adjusted

    def _blocking_activity(self, counts):
        """Subset of related-object counts that must be reviewed or migrated
        before the member can be retired."""
        return [
            (label, count)
            for label, accessor, count in counts
            if accessor not in _NON_BLOCKING_ACCESSORS
        ]

    def _account_state_gaps(self, member):
        """Account state on a member that must be reviewed before it is
        deactivated: credentials, login history, and any authority beyond
        inert club membership. Groups are deliberately not checked here —
        they block via the forward-M2M related-object counts instead."""
        gaps = []
        if member.has_usable_password():
            gaps.append("has a usable password set")
        if member.last_login is not None:
            gaps.append(
                f"has logged in (last login {member.last_login:%Y-%m-%d %H:%M})"
            )
        if member.is_staff:
            gaps.append("has is_staff enabled")
        if member.is_superuser:
            gaps.append("is a superuser")
        if member.webmaster:
            gaps.append("has the webmaster flag set")
        if member.user_permissions.exists():
            gaps.append(
                f"holds {member.user_permissions.count()} explicit permission(s)"
            )
        for flag in sorted(CLUB_ROLES):
            if getattr(member, flag, False):
                gaps.append(f"has club role flag {flag!r} set")
        return gaps

    def _emergency_contact_gaps(self, application, retire):
        """Emergency contacts on the retire record that the relink cannot
        carry over to the survivor.

        The application records at most one contact (name, relationship, one
        phone → mobile); the survivor receives the application's contact
        during the relink. A retire record holding anything beyond that
        would lose data when deactivated, so it blocks --apply for manual
        review."""
        contacts = list(retire.emergency_contacts.all())
        if not contacts:
            return []
        app_name = (application.emergency_contact_name or "").strip()
        app_relationship = (application.emergency_contact_relationship or "").strip()
        app_phone = (application.emergency_contact_phone or "").strip()

        gaps = []
        if len(contacts) > 1:
            gaps.append(
                f"holds {len(contacts)} emergency contacts "
                "(the relink carries at most one)"
            )
        if not app_name:
            gaps.append("holds an emergency contact the application does not record")
        else:
            contact = contacts[0]
            if (contact.name or "").strip().casefold() != app_name.casefold():
                gaps.append(
                    f"emergency contact name {contact.name!r} differs from "
                    f"the application's {application.emergency_contact_name!r}"
                )
            if (contact.relationship or "").strip() != app_relationship:
                gaps.append(
                    f"emergency contact relationship "
                    f"{contact.relationship!r} differs from the application's "
                    f"{application.emergency_contact_relationship!r}"
                )
            if (contact.mobile_phone or "").strip() != app_phone:
                gaps.append(
                    f"emergency contact mobile phone {contact.mobile_phone!r} "
                    f"differs from the application's "
                    f"{application.emergency_contact_phone!r}"
                )
        # Fields the application does not record at all: the relink carries
        # only name, relationship and mobile phone, so anything else on the
        # contact would be left behind on the duplicate — block for manual
        # review exactly as a home phone does (#1061 review).
        unrecorded_fields = (
            ("home_phone", "a home phone"),
            ("address", "an address"),
            ("preferred_contact_method", "a preferred contact method"),
            ("preferred_contact_details", "preferred contact details"),
        )
        for contact in contacts:
            for field, label in unrecorded_fields:
                value = (getattr(contact, field) or "").strip()
                if value:
                    gaps.append(
                        f"emergency contact {contact.name!r} has {label} "
                        f"({value}) the application does not record"
                    )
        return gaps

    def _profile_gaps(self, application, retire, keep, already_reconciled):
        """Profile fields on the retire record that differ from the application.

        The relink re-runs the approval's contact refresh, so every non-blank
        application value overwrites the survivor's current value. When the
        duplicate's record was corrected after the (bad) approval — a fixed
        phone number, a moved address — that newer data exists only on the
        duplicate and would be lost when it is deactivated, while the older
        application value lands on the survivor. Block --apply so the operator
        can decide which side is right first (#1061 review).

        Values the application does NOT record get the same treatment: a blank
        application value never overwrites on the reuse path, so a value that
        exists only on the duplicate (the keep record does not have it) cannot
        be carried over by the relink and would be lost when the duplicate is
        deactivated (#1061 review). A retry of an already-reconciled pair is
        exempt from this half: the operator has already seen the plan and
        chose to leave those values behind, and re-blocking would make the
        command non-idempotent.

        Only fields the relink actually applies are compared here: aviation
        credentials are covered by _credential_gaps() and the email is
        released and adopted separately (see _email_gaps()).
        """

        def norm(value):
            return (value or "").strip().casefold()

        def retire_only_gap(label, retire_value, keep_value):
            return (
                f"{label}: retire record has {retire_value!r} that the "
                "application does not record and the keep record does not "
                "have — the relink cannot carry it over and it would be lost "
                "when the duplicate is deactivated"
            )

        gaps = []
        for field in (
            "first_name",
            "last_name",
            "middle_initial",
            "name_suffix",
            "phone",
            "mobile_phone",
            "city",
            "zip_code",
        ):
            app_value = (getattr(application, field, "") or "").strip()
            retire_value = (getattr(retire, field, "") or "").strip()
            if app_value and norm(app_value) != norm(retire_value):
                gaps.append(
                    f"{field}: retire record has {retire_value!r}, "
                    f"application has {app_value!r}"
                )
            elif (
                not app_value
                and retire_value
                and not already_reconciled
                and norm(retire_value) != norm(getattr(keep, field, "") or "")
            ):
                gaps.append(retire_only_gap(field, retire_value, None))

        # Street address, compared as the relink would write it.
        address_lines, member_country = application._map_application_country()
        app_address = "\n".join(address_lines)
        if app_address and norm(app_address) != norm(retire.address):
            gaps.append(
                f"address: retire record has {retire.address!r}, "
                f"application has {app_address!r}"
            )
        elif (
            not app_address
            and (retire.address or "").strip()
            and not already_reconciled
            and norm(retire.address) != norm(keep.address)
        ):
            gaps.append(retire_only_gap("address", retire.address.strip(), None))

        # State: the relink writes state_code for recognised US codes and
        # state_freeform otherwise, so compare the field it would write.
        state = (application.state or "").strip()
        if state:
            app_state_code = (
                normalize_us_state(state)
                if application.country in ("USA", "US")
                else None
            )
            if app_state_code:
                app_state = app_state_code
                retire_state = (retire.state_code or "").strip()
                retire_field = "state_code"
            else:
                app_state = state
                retire_state = (retire.state_freeform or "").strip()
                retire_field = "state_freeform"
            if norm(app_state) != norm(retire_state):
                gaps.append(
                    f"{retire_field}: retire record has {retire_state!r}, "
                    f"application has {app_state!r}"
                )
        elif not already_reconciled and (
            (retire.state_code or "").strip() or (retire.state_freeform or "").strip()
        ):
            retire_state = (retire.state_code or "").strip() or (
                retire.state_freeform or ""
            ).strip()
            keep_state = (keep.state_code or "").strip() or (
                keep.state_freeform or ""
            ).strip()
            if norm(retire_state) != norm(keep_state):
                gaps.append(retire_only_gap("state", retire_state, None))

        # Country: only the mapped two-character value is compared; an
        # unmapped country value rides in the address lines and is covered
        # by the address comparison above.
        if member_country and norm(member_country) != norm(retire.country):
            gaps.append(
                f"country: retire record has {retire.country!r}, "
                f"application maps to {member_country!r}"
            )
        elif (
            not member_country
            and not already_reconciled
            and (retire.country or "").strip()
            and norm(retire.country) != norm(keep.country)
        ):
            gaps.append(retire_only_gap("country", retire.country.strip(), None))
        return gaps

    def _credential_gaps(self, application, keep, retire):
        """Aviation credentials that exist only on the duplicate (#1061 review).

        The relink fills only credentials the survivor record LACKS (the
        comparison panel does not show them, so approving as the existing
        member must not clobber e.g. a commercial rating with the
        application's "student"). A certificate or rating recorded only on
        the duplicate is therefore NOT transferred by the relink and would be
        lost when the duplicate is deactivated. Compute what the relink will
        leave on the survivor and block when the duplicate holds a different
        value, so the operator can carry it over first.
        """

        def norm(value):
            return (value or "").strip().casefold()

        gaps = []

        # Certificate: the application's value fills a blank survivor field,
        # otherwise the survivor keeps its own.
        app_certificate = (application.pilot_certificate_number or "").strip()
        keep_certificate = (keep.pilot_certificate_number or "").strip()
        if app_certificate and not keep_certificate:
            expected_certificate = app_certificate
        else:
            expected_certificate = keep_certificate
        retire_certificate = (retire.pilot_certificate_number or "").strip()
        if retire_certificate and norm(retire_certificate) != norm(
            expected_certificate
        ):
            gaps.append(
                f"pilot certificate {retire_certificate!r}: the relink will "
                f"leave {expected_certificate!r} on the keep record, so this "
                "value would be lost when the duplicate is deactivated — "
                "copy it to the keep record first"
            )

        # Rating: same rule, but "none" means "no rating" rather than a value
        # to carry, on both the application and the keep record (mirroring
        # the reuse path in _apply_application_fields): the relink adopts a
        # real application rating over a keep record that holds none.
        app_rating = (application.glider_rating or "").strip()
        keep_rating = (keep.glider_rating or "").strip()
        if (
            app_rating
            and norm(app_rating) != "none"
            and (not keep_rating or norm(keep_rating) == "none")
        ):
            expected_rating = app_rating
        else:
            expected_rating = keep_rating
        retire_rating = (retire.glider_rating or "").strip()
        if (
            retire_rating
            and norm(retire_rating) != "none"
            and norm(retire_rating) != norm(expected_rating)
        ):
            gaps.append(
                f"glider rating {retire_rating!r}: the relink will leave "
                f"{expected_rating!r} on the keep record, so this value would "
                "be lost when the duplicate is deactivated — copy it to the "
                "keep record first"
            )
        return gaps

    def _email_gaps(self, application, retire):
        """Unresolved email differences between the application and the
        duplicate (#1061 review).

        The relink adopts the APPLICATION's email on the survivor, but the
        duplicate's address is only freed when the duplicate actually holds
        it. When the duplicate's email was changed after the bad approval, no
        other check compares the two: the deactivated duplicate would keep a
        divergent address while the survivor adopts the application's. Block
        until the operator resolves which address is correct. Retry-safe by
        construction: a successful run frees the duplicate's address only
        when it held the application's, so a retry sees a blank address here
        and does not re-block.
        """
        from members.email_identity import email_matches, normalize_email

        application_email = normalize_email(application.email)
        retire_email = (retire.email or "").strip()
        if not application_email or not retire_email:
            return []
        if email_matches(
            Member.objects.filter(pk=retire.pk), application_email
        ).exists():
            return []
        return [
            f"retire record has {retire.email!r} but the application has "
            f"{application.email!r} — the relink frees the application's "
            "address from the duplicate only when the duplicate holds it, "
            "so resolve which address is correct first"
        ]

    def _keep_side_gaps(self, keep):
        """Keep-record states the relink refuses to modify. The relink
        re-runs the approval's contact refresh and status handling, which
        fail closed on these (#1061 review guards) — surface them in the
        plan instead of raising mid-apply."""
        gaps = []
        if has_protected_authority(keep):
            gaps.append(
                "holds elevated privileges (superuser, webmaster, staff, "
                "unusual groups or explicit permissions); the relink refuses "
                "to modify protected accounts — resolve manually or have a "
                "superuser apply the change"
            )
        active_statuses = get_active_membership_statuses()
        if not keep.is_active and keep.membership_status in active_statuses:
            gaps.append(
                "has an active membership status but a disabled account; the "
                "relink will not reactivate a disabled account — review the "
                "account separately first"
            )
        return gaps

    def _check_pair(self, application, keep, retire, pair_marker):
        """Run every validation the reconciliation depends on.

        Hard refusals — an application that is not approved, or linked to a
        member this command must not touch — raise CommandError immediately;
        they apply to dry runs as well as applies. Everything that must be
        reviewed before --apply is returned as blocker items for the caller
        to report (dry run) or refuse on (apply).

        Called once for the plan, then again under row locks inside the
        --apply transaction so nothing can change underneath us.
        """
        # This command reconciles applications that were approved against a
        # member record (the #1061 incident). It must not approve applications
        # in any other state.
        if application.status != "approved":
            raise CommandError(
                f"Application {application.application_id} has status "
                f"{application.status!r}, not 'approved'. This command only "
                "reconciles approved applications; it will not change an "
                "application's review status."
            )

        # The application may legitimately be linked to: the retire record
        # (the incident state — the whole point of the command), or the keep
        # record from a *previous* reconciliation of this exact keep/retire
        # pair (idempotent retry, proven by the pair marker in the audit
        # note). Any other linkage — including no linkage at all, or a
        # mistyped --retire-member-id on a retry — must be refused, or the
        # command would deactivate an unrelated member.
        linked = application.member_account_id
        if linked is None:
            raise CommandError(
                f"Application {application.application_id} is not linked to "
                "any member. This command reconciles applications that were "
                "approved against a member record (#1061); an unlinked "
                "application must go through the normal approval flow "
                "instead."
            )
        if linked == keep.pk:
            if pair_marker not in (application.admin_notes or ""):
                raise CommandError(
                    f"Application {application.application_id} is linked to "
                    f"the keep record (#{keep.pk}) but carries no "
                    "reconciliation note for this exact pair — it matches "
                    f"neither the retire record (#{retire.pk}) nor a previous "
                    "reconciliation of this pair. Refusing to run."
                )
        elif linked != retire.pk:
            raise CommandError(
                f"Application {application.application_id} is linked to "
                f"member #{linked}, which is neither the retire record "
                f"(#{retire.pk}) nor the keep record (#{keep.pk}) from a "
                "previous reconciliation of this exact pair. Refusing to "
                "reconcile — deactivating a linked member on a mistyped "
                "ID is exactly the failure this command must avoid."
            )

        retire_counts = self._retire_related_counts(retire, application)
        already_reconciled = linked == keep.pk and pair_marker in (
            application.admin_notes or ""
        )
        return {
            "keep_counts": self._related_counts(keep),
            "retire_counts": retire_counts,
            "retire_blocking": self._blocking_activity(retire_counts),
            "account_gaps": self._account_state_gaps(retire),
            "contact_gaps": self._emergency_contact_gaps(application, retire),
            "profile_gaps": self._profile_gaps(
                application, retire, keep, already_reconciled
            ),
            "credential_gaps": self._credential_gaps(application, keep, retire),
            "email_gaps": self._email_gaps(application, retire),
            "keep_gaps": self._keep_side_gaps(keep),
        }

    @staticmethod
    def _blocker_messages(check):
        """Human-readable list of everything blocking --apply."""
        blockers = [
            f"related activity on the retire record ({label} = {count})"
            for label, count in sorted(check["retire_blocking"])
        ]
        blockers += [
            f"retire member account state: {gap}" for gap in check["account_gaps"]
        ]
        blockers += [
            f"retire member emergency contacts: {gap}" for gap in check["contact_gaps"]
        ]
        blockers += [f"retire member profile: {gap}" for gap in check["profile_gaps"]]
        blockers += [
            f"retire member credentials: {gap}" for gap in check["credential_gaps"]
        ]
        blockers += [f"retire member email: {gap}" for gap in check["email_gaps"]]
        blockers += [f"keep member: {gap}" for gap in check["keep_gaps"]]
        return blockers

    def _print_counts(self, counts):
        for label, accessor, count in sorted(counts):
            marker = "" if accessor in _NON_BLOCKING_ACCESSORS else "  [blocks --apply]"
            self.stdout.write(f"    related: {label} = {count}{marker}")

    def handle(self, *args, **options):
        application = MembershipApplication.objects.filter(
            application_id=options["application_id"]
        ).first()
        if application is None:
            raise CommandError(
                f"No membership application with application_id "
                f"{options['application_id']!r}."
            )

        keep = Member.objects.filter(pk=options["keep_member_id"]).first()
        retire = Member.objects.filter(pk=options["retire_member_id"]).first()
        if keep is None or retire is None:
            missing = [
                label
                for label, member in (
                    ("--keep-member-id", keep),
                    ("--retire-member-id", retire),
                )
                if member is None
            ]
            raise CommandError(f"No member found for {', '.join(missing)}.")
        if keep.pk == retire.pk:
            raise CommandError("--keep-member-id and --retire-member-id must differ.")

        pair_marker, audit_note = _reconciled_note(keep.pk, retire.pk)

        # Preflight: hard refusals raise (dry run included); everything that
        # must be reviewed before --apply is collected and reported.
        check = self._check_pair(application, keep, retire, pair_marker)

        self.stdout.write("Application:")
        self.stdout.write(
            f"    {application.application_id} — {application.full_name} "
            f"(status={application.status!r}, "
            f"member_account={application.member_account_id})"
        )
        self.stdout.write("")
        self.stdout.write("KEEP: " + self._describe_member(keep))
        self._print_counts(check["keep_counts"])
        self.stdout.write("")
        self.stdout.write("RETIRE: " + self._describe_member(retire))
        self._print_counts(check["retire_counts"])
        self.stdout.write("")
        self.stdout.write("Plan:")
        self.stdout.write(
            f"    1. Relink application {application.application_id} to the "
            f"KEEP member (re-running the approval's contact refresh)."
        )
        self.stdout.write(
            f"    2. Deactivate the RETIRE member and set its status to "
            f"{RETIREMENT_STATUS!r}."
        )
        self.stdout.write("    3. Append an audit note recording the KEEP/RETIRE pair.")

        blockers = self._blocker_messages(check)
        if blockers:
            self.stdout.write("")
            self.stdout.write(
                self.style.ERROR(
                    "The plan cannot be applied yet — these items must be "
                    "reviewed, migrated or resolved first:"
                )
            )
            for item in blockers:
                self.stdout.write(f"    {item}")
            self.stdout.write(
                self.style.WARNING(
                    "Resolve the items above (or list them as intentionally "
                    "left behind) before running with --apply."
                )
            )

        if not options["apply"]:
            self.stdout.write("")
            self.stdout.write(
                self.style.WARNING(
                    "Dry run — no changes made. Re-run with --apply to "
                    "relink the application to the KEEP member and retire "
                    "the RETIRE member."
                )
            )
            return

        if blockers:
            raise CommandError(
                "Refusing to retire Member "
                f"#{retire.pk}: "
                + "; ".join(blockers)
                + ". Review or migrate them first; see the plan above."
            )

        with transaction.atomic():
            # Serialize against concurrent reviews/withdrawals and against a
            # second reconcile run: lock the application first, then the two
            # member rows in ASCENDING pk order. That is the order
            # MembershipStatus.save()'s rename sync locks member rows in
            # (ascending pk), so the two paths cannot deadlock each other,
            # and the application-first ordering still matches the review
            # view (#1061 review).
            application = MembershipApplication.objects.select_for_update().get(
                pk=application.pk
            )
            keep_pk, retire_pk = keep.pk, retire.pk
            locked_members = {
                locked.pk: locked
                for locked in Member.objects.select_for_update()
                .filter(pk__in=[keep_pk, retire_pk])
                .order_by("pk")
            }
            keep = locked_members[keep_pk]
            retire = locked_members[retire_pk]

            # Re-run every validation under the locks: state that changed
            # since the preflight (a new login, a new related object, a
            # changed linkage) must abort the transaction, not slip through.
            recheck = self._check_pair(application, keep, retire, pair_marker)
            locked_blockers = self._blocker_messages(recheck)
            if locked_blockers:
                raise CommandError(
                    "State changed while locking; refusing to retire Member "
                    f"#{retire.pk}: " + "; ".join(locked_blockers) + "."
                )

            # The application's current email may still sit on the duplicate
            # (the incident created it from the application's data). Free it
            # on the duplicate so the survivor record can adopt it during
            # the relink; otherwise the password-setup/contact email would
            # stay on a deactivated account.
            from members.email_identity import email_matches, normalize_email

            application_email = normalize_email(application.email)
            if application_email and (
                application_email.casefold() != (keep.email or "").casefold()
            ):
                owns_on_retire = (
                    email_matches(Member.objects.all(), application_email)
                    .filter(pk=retire.pk)
                    .exists()
                )
                if owns_on_retire:
                    # Bypass Member.save(): this is deliberate surgery on an
                    # account being retired in the same transaction, and
                    # Member.save() would run its full status-sync machinery.
                    Member.objects.filter(pk=retire.pk).update(email="")
                    retire.email = ""

            # In the incident scenario the application was already approved
            # against the duplicate. Unlink it first so the approval logic
            # relinks it to the survivor instead of short-circuiting on the
            # existing (wrong) linkage.
            if application.member_account_id == retire.pk:
                application.member_account = None
                application.save(update_fields=["member_account"])

            # Relink the application using the same approval logic as the
            # review page (contact refresh, status, reactivation). Capture
            # the returned instance: the relink re-fetches the member under
            # lock and applies the adopted email etc. to THAT instance, and
            # the setup email below must see the fresh values.
            keep = application._approve_into_existing_member(keep, reviewed_by=None)

            if getattr(application, "_member_email_protected_hold", False):
                # The relink refused to move the application's email onto the
                # survivor: the keep record's identity is protected (club-role
                # flag, staff, groups or permissions) and this command records
                # no reviewer, so the superuser exception never applies. The
                # duplicate's address may already have been freed above —
                # committing here would deactivate the duplicate while the
                # survivor never adopted the address, leaving it on NEITHER
                # account. Abort and roll the whole transaction back (#1061
                # review).
                raise CommandError(
                    "The relink placed the application's email address on a "
                    "protected hold: Member "
                    f"#{keep.pk}'s identity is protected and the command "
                    "records no superuser reviewer, so the address was NOT "
                    "applied to the survivor. Rolled back — the duplicate "
                    "was NOT retired and no data changed. Resolve the "
                    "protected identity's email manually, then re-run."
                )

            # The survivor never received the original approval's setup
            # link — it went to the duplicate that is about to be
            # deactivated. When the relink adopted the account fresh (not a
            # retry of an already-linked application) and the email was
            # applied cleanly, send the survivor a setup email so they can
            # set a password (#1061 review).
            if (
                getattr(application, "_member_link_was_new", False)
                and not getattr(application, "_member_email_conflict", False)
                and not getattr(application, "_member_email_protected_hold", False)
            ):
                from members.views_applications import _send_account_setup_email_safely

                transaction.on_commit(
                    lambda: _send_account_setup_email_safely(
                        keep, application.application_id
                    )
                )

            # Retire the duplicate account.
            retire.is_active = False
            retire.membership_status = RETIREMENT_STATUS
            retire.save(update_fields=["is_active", "membership_status"])

            # Idempotent audit trail: re-running the command after a
            # successful apply must not append the note a second time.
            if audit_note not in (application.admin_notes or ""):
                application.admin_notes = (
                    (application.admin_notes or "").strip()
                    + ("\n" if application.admin_notes else "")
                    + audit_note
                )
                application.save(update_fields=["admin_notes"])

        if getattr(application, "_member_email_conflict", False):
            self.stdout.write("")
            self.stdout.write(
                self.style.WARNING(
                    "The application's email address is owned by a member "
                    "account other than the KEEP record (and was not on the "
                    "duplicate), so it was NOT applied during the relink. "
                    "Review the email change manually."
                )
            )

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"Applied: application {application.application_id} relinked "
                f"to Member #{keep.pk}; duplicate Member #{retire.pk} "
                f"deactivated and set to {RETIREMENT_STATUS!r}."
            )
        )
