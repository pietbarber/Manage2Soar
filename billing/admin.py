"""Django admin registrations for the billing app.

Posted records (``LedgerEntry``, ``FlightChargeSnapshot`` and ``JournalEntry``
with its lines) are registered view-only: the admin offers no add, change or
delete for them. ``Ledger``, ``BillingPeriod`` and ``BillingPeriodEvent`` show
their fields read-only but do not use the view-only mixin. Chart accounts stay
editable, except that an account's system role is read-only and a system
account cannot be deleted here. ``ClubObligation`` is editable, with its
completions shown as a read-only inline.
"""

from django.contrib import admin

from billing.models import (
    Account,
    BillingPeriod,
    BillingPeriodEvent,
    ClubObligation,
    FlightChargeSnapshot,
    JournalEntry,
    JournalLine,
    Ledger,
    LedgerEntry,
    ObligationCompletion,
)


class ViewOnlyAdminMixin:
    """Admin pages for records that are never edited once posted."""

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Ledger)
class LedgerAdmin(admin.ModelAdmin):
    list_display = ("member", "created_at")
    search_fields = ("member__username", "member__first_name", "member__last_name")
    readonly_fields = ("member", "created_at")


@admin.register(BillingPeriod)
class BillingPeriodAdmin(admin.ModelAdmin):
    list_display = ("year", "month", "is_closed")
    list_filter = ("is_closed", "year")
    readonly_fields = ("year", "month", "is_closed")


@admin.register(BillingPeriodEvent)
class BillingPeriodEventAdmin(admin.ModelAdmin):
    list_display = ("period", "action", "actor", "created_at")
    list_filter = ("action",)
    readonly_fields = tuple(field.name for field in BillingPeriodEvent._meta.fields)


@admin.register(LedgerEntry)
class LedgerEntryAdmin(ViewOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("ledger", "kind", "effect", "amount", "effective_date")
    list_filter = ("kind", "effect", "effective_date")
    search_fields = ("ledger__member__username", "member_description", "source_key")
    readonly_fields = tuple(field.name for field in LedgerEntry._meta.fields)


@admin.register(FlightChargeSnapshot)
class FlightChargeSnapshotAdmin(ViewOnlyAdminMixin, admin.ModelAdmin):
    list_display = (
        "flight",
        "billed_member",
        "total_amount",
        "allocation_version",
        "created_at",
    )
    list_filter = ("allocation_rule", "allocation_version")
    search_fields = ("flight__id", "billed_member__username")
    readonly_fields = tuple(field.name for field in FlightChargeSnapshot._meta.fields)


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "type", "is_cash", "system_role", "is_active")
    list_filter = ("type", "is_cash", "is_active")
    search_fields = ("code", "name")
    readonly_fields = ("system_role",)
    actions = None

    def has_delete_permission(self, request, obj=None):
        return (
            super().has_delete_permission(request, obj)
            and obj is not None
            and not obj.system_role
        )


class JournalLineInline(admin.TabularInline):
    model = JournalLine
    can_delete = False
    extra = 0
    readonly_fields = ("account", "debit", "credit", "member", "memo")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(JournalEntry)
class JournalEntryAdmin(ViewOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("id", "date", "memo", "source", "created_by")
    list_filter = ("source", "date")
    search_fields = ("memo", "payee", "reference", "source_key")
    readonly_fields = tuple(field.name for field in JournalEntry._meta.fields)
    inlines = (JournalLineInline,)


class ObligationCompletionInline(admin.TabularInline):
    model = ObligationCompletion
    extra = 0
    can_delete = False
    fields = (
        "due_date",
        "completed_on",
        "completed_by",
        "amount_paid",
        "confirmation",
        "document_link",
        "notes",
        "recorded_by",
        "recorded_at",
    )
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(ClubObligation)
class ClubObligationAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "agency",
        "next_due_date",
        "interval_months",
        "responsible",
        "is_active",
    )
    list_filter = ("is_active",)
    search_fields = ("name", "agency")
    readonly_fields = (
        "reminder_stage_sent",
        "last_reminded_on",
        "created_by",
        "created_at",
        "updated_at",
    )
    inlines = (ObligationCompletionInline,)
