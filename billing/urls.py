"""URL routes for the billing app, included under the ``billing`` namespace.

Member ledgers and billing periods are served by ``billing.views``, the club
books under ``books/`` by ``billing.ledger_views``, monthly dues by
``billing.dues_views``, and club obligations by ``billing.obligation_views``.
"""

from django.urls import path

from billing import dues_views, ledger_views, obligation_views, views

app_name = "billing"

urlpatterns = [
    path("ledgers/", views.ledger_list, name="ledger_list"),
    path("periods/", views.billing_period_list, name="period_list"),
    path(
        "periods/<int:period_id>/",
        views.billing_period_detail,
        name="period_detail",
    ),
    path("periods/close/", views.close_billing_period, name="period_close"),
    path(
        "periods/<int:period_id>/reopen/",
        views.reopen_billing_period,
        name="period_reopen",
    ),
    path("ledgers/<int:member_id>/", views.ledger_detail, name="ledger_detail"),
    path(
        "ledgers/<int:member_id>/export/",
        views.ledger_detail_csv,
        name="ledger_detail_csv",
    ),
    path(
        "ledgers/<int:member_id>/opening-balance-override/",
        views.override_opening_balance_view,
        name="opening_balance_override",
    ),
    path("entries/<int:entry_id>/reverse/", views.reverse_entry, name="entry_reverse"),
    path(
        "entries/<int:entry_id>/remit/",
        views.remit_guest_payment_entry,
        name="guest_payment_remit",
    ),
    path("dues/", dues_views.monthly_dues, name="monthly_dues"),
    # Club books (double-entry general ledger) under the Club Finances menu.
    path("books/", ledger_views.club_ledger, name="club_ledger"),
    path("books/export/", ledger_views.club_ledger_csv, name="club_ledger_csv"),
    path("books/accounts/", ledger_views.chart_of_accounts, name="chart_of_accounts"),
    path("books/accounts/new/", ledger_views.account_edit, name="account_create"),
    path(
        "books/accounts/<int:account_id>/",
        ledger_views.account_register_view,
        name="account_register",
    ),
    path(
        "books/accounts/<int:account_id>/export/",
        ledger_views.account_register_csv,
        name="account_register_csv",
    ),
    path(
        "books/accounts/<int:account_id>/edit/",
        ledger_views.account_edit,
        name="account_edit",
    ),
    path("books/expense/", ledger_views.record_expense, name="record_expense"),
    path(
        "books/member-expense/",
        ledger_views.record_member_expense,
        name="record_member_expense",
    ),
    path(
        "books/member-reimbursement/",
        ledger_views.record_member_reimbursement,
        name="record_member_reimbursement",
    ),
    path(
        "books/member-transfer/",
        ledger_views.record_member_transfer,
        name="record_member_transfer",
    ),
    path("books/income/", ledger_views.record_income, name="record_income"),
    path("books/transfer/", ledger_views.cash_transfer, name="cash_transfer"),
    path("books/journal/", ledger_views.general_journal, name="general_journal"),
    path("books/setup/", ledger_views.go_live_setup, name="go_live"),
    path(
        "books/entries/<int:entry_id>/",
        ledger_views.journal_detail,
        name="journal_detail",
    ),
    path(
        "books/entries/<int:entry_id>/reverse/",
        ledger_views.journal_reverse,
        name="journal_reverse",
    ),
    # Club obligations: recurring paperwork checklist with reminders.
    path("obligations/", obligation_views.obligation_list, name="obligation_list"),
    path(
        "obligations/new/", obligation_views.obligation_edit, name="obligation_create"
    ),
    path(
        "obligations/<int:obligation_id>/",
        obligation_views.obligation_detail,
        name="obligation_detail",
    ),
    path(
        "obligations/<int:obligation_id>/edit/",
        obligation_views.obligation_edit,
        name="obligation_edit",
    ),
    path(
        "obligations/<int:obligation_id>/complete/",
        obligation_views.obligation_complete,
        name="obligation_complete",
    ),
]
