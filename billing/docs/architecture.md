# Billing App - Architecture Documentation

## Overview

The **billing** app is a Django application that manages the financial operations for Manage2Soar, an online soaring club management platform. It provides immutable financial ledgers, monthly billing period management, flight charge allocation from logsheet data, and manual charge/payment processing.

### Key Design Principles

1. **Immutability**: Once posted, billing entries cannot be modified or deleted. Corrections happen via reversals.
2. **Idempotency**: All operations use source keys to prevent duplicate charges.
3. **Auditability**: Every transaction is traceable with full audit trails.
4. **Atomicity**: All financial operations are wrapped in database transactions.

## System Architecture

```mermaid
flowchart TD
    BillingApp["Billing App"]

    subgraph ServiceLayer["Service Layer (services.py)"]
        post_entry["post_entry()"]
        post_flight_charges["post_flight_charges()"]
        correct_flight_charges["correct_flight_..."]
        get_balance["get_balance()"]
    end

    subgraph DataModels["Data Models (models.py)"]
        Ledger["Ledger"]
        BillingPeriod["BillingPeriod"]
        LedgerEntry["LedgerEntry"]
        FlightChargeSnapshot["FlightChargeSnapshot"]
    end

    subgraph Views["Views (views.py)"]
        ledger_list["ledger_list()"]
        manual_charge_payment["manual_charge/pay..."]
    end

    subgraph Periods["Periods (periods.py)"]
        close_month["close_month()"]
        automatic_close_at["automatic_close_at()"]
    end

    subgraph Commands["Management Commands"]
        close_billing["close_billing_..."]
    end

    BillingApp --> ServiceLayer
    BillingApp --> DataModels
    BillingApp --> Views
    BillingApp --> Periods
    BillingApp --> Commands
```

## Core Components

### 1. Service Layer (`billing/services.py`)

The service layer provides the core business logic for all billing operations:

#### Key Functions

- **`get_or_create_ledger(member)`**: Retrieves or creates a ledger for a member with transaction-safe race condition handling.

- **`post_entry()`**: Posts an immutable financial entry to a member's ledger. Uses source key for idempotency.

- **`post_flight_charges()`**: Records flight charges from Logsheet data, creating both LedgerEntry and FlightChargeSnapshot records.

- **`correct_flight_charges()`**: Replaces all active charges for a flight with corrected allocations (version-based correction).

- **`post_charge()`**: Creates debit entries for various charge types.

- **`post_credit()`**: Creates credit entries for payments or credits.

- **`post_manual_charge/payment()`**: Requires treasurer permission and audit text.

#### Data Flow

```mermaid
flowchart LR
    FlightCompletion["Flight Completion (Logsheet)"] --> LogsheetFinalized["Logsheet Finalized"]
    LogsheetFinalized --> PostCharges["post_flight_charges() called"]
    PostCharges --> LedgerSnapshot["LedgerEntry created + FlightChargeSnapshot frozen"]
    LedgerSnapshot --> BalanceUpdate["Member Ledger Balance Updated"]
    BalanceUpdate --> Statement["Financial Statement Generated"]
```

### 2. Data Models (`billing/models.py`)

#### Ledger Model

Represents the immutable financial history for one member. Each member gets exactly one ledger (OneToOne relationship).

**Properties**:
- `balance`: Computed from sum of all entry signed_amounts

#### BillingPeriod Model

Tracks open/closed state for one calendar billing month.

**Closed periods and postings**: The member-ledger services (`post_entry` and `reverse_entry` in `billing/services.py`, through `billing.periods.require_open_period`) refuse a new entry dated in a closed period, whether or not club accounting is enabled or set up. The rule is the one the club books already applied, judged on the entry's own date (the books judge the date their journal entry gets, which for an entry from before the books began is the books' start date):

- A period **marked closed** (`is_closed`, set by a treasurer on the Billing Periods page or by the automatic close) refuses every new entry: manual charges, payments and credits, reversals, guest payments and their remittance, flight charges and their corrections, opening balances and their overrides, member-paid expenses and reimbursements, member transfers.
- A period that is **past its automatic cutoff but not yet marked closed** (the automatic close has not run yet, the month has no logsheet for it to visit, or unresolved split requests are holding it open) refuses the same entries, except a flight charge correction.
- A repeat of a `source_key` that returns the entry already posted is not a new entry and is not refused.
- The check locks the period row for the rest of the transaction, and `close_period` takes the same lock, so a posting and a close at the same moment take turns. Every service takes the books lock, then the period, then ledger and entry rows; logsheet finalization takes the first two before it locks the logsheet and its flights.

**Posting into a closed month**: a treasurer reopens the period on the Billing Periods page, giving a reason; the reopening and its reason are recorded, and the period then stays open until it is closed there again. For a period marked closed the refusal reads "The November 2026 billing period is closed. Reopen the billing period before posting transactions dated in that month." A period that is only past its cutoff has no Reopen button, because it is not marked closed; its refusal says so: "The November 2026 billing period is past its automatic closing date. To post transactions dated in that month, close the period on the Billing Periods page and then reopen it with a reason." Closing needs the month's outstanding split requests resolved first, as that page says.

**Constraints**:
- Unique constraint on (year, month)
- Month must be 1-12
- Ordered by most recent first

#### BillingPeriodEvent Model

Audit trail for period close/reopen actions. Records who took the action and why.

#### LedgerEntry Model

Individual immutable financial transactions. Cannot be modified or deleted after creation.

**Kind Choices**:
- `flight_charge` - Automated flight allocation charges
- `misc_charge` - Miscellaneous charges
- `manual_charge` - Treasurer-posted charges
- `payment` - Payments received
- `credit` - Credits applied
- `opening_balance` - Initial balance for new members
- `guest_payment_pending` - Guest flight payment awaiting collection, held on the responsible member's ledger
- `guest_remittance` - Remittance clearing a pending guest payment
- `reimbursement` - Money the club paid out to a member from their account balance
- `member_transfer` - Money moved between two members' accounts: a debit for the sender and a credit for the recipient
- `reversal` - Correction of previous entries

**Effect Choices**:
- `debit` - Amount owed (charges)
- `credit` - Amount paid (payments/credits)

**Key Constraints**:
- Positive amounts only
- Source key uniqueness (idempotency)
- Kind/effect validity combinations enforced
- Reversals must reference original entry
- Flight charges must link to a flight

#### FlightChargeSnapshot Model

Frozen allocation evidence for posted flight charges. Captures the exact charge breakdown at posting time.

**Fields**:
- `tow_amount`, `rental_amount`, `instruction_amount` - Component amounts
- `total_amount` - Sum of components
- `allocation_rule` - Rule used (e.g., "full", "pro_rata")
- `allocation_version` - Version for correction tracking
- `allocation_snapshot` - JSON snapshot of full allocation state

### 3. Period Management (`billing/periods.py`)

Automates monthly billing period closing with configurable policies:

- **Manual Policy**: No automatic closing (default)
- **Nth Weekday Policy**: Close on the nth weekday of the selected month
- **Days Before Month End Policy**: Close a set number of days before the end of the selected month

#### Configuration Example

```python
# In siteconfig.models.SiteConfiguration
billing_period_close_policy = "nth_weekday"
billing_period_close_month_offset = 1 # 0 = billing month, 1 = following month
billing_period_close_week_number = 1  # 1st through 5th occurrence
billing_period_close_weekday = 0      # Monday (0=Mon, 6=Sun)
# Automatic closes always occur at 11:59 PM club time.
```

#### Reopened periods

A period the treasurer has reopened is not closed automatically again. Any
reopen in the period's audit trail exempts it from `close_due_periods()` for
good, and `is_period_closed()` reports it open after the automatic close time
as well, so that the next scheduled run does not undo the reopen. The month
stays open until somebody closes it by hand. Until then it is treated as
open: members can still request splits on its flights, and postings that
check the period are accepted for dates in it. The Billing Periods page tells
the treasurer so.

### 4. Permission System

- **`require_manual_transaction_access(actor)`**: Service-layer guard in `billing/permissions.py`
- **`treasurer_required(view_func)`**: View decorator defined in `billing/decorators.py`
- **`billing_app_required(view_func)`**: App-enabled decorator defined in `billing/decorators.py`

### 5. URL Routes (`billing/urls.py`)

```python
urlpatterns = [
    # List member ledgers (requires treasurer access)
    path("ledgers/", views.ledger_list, name="ledger_list"),
    path("periods/", views.billing_period_list, name="period_list"),
    path("periods/close/", views.close_billing_period, name="period_close"),
    path("periods/<int:period_id>/reopen/", views.reopen_billing_period, name="period_reopen"),
    path("ledgers/<int:member_id>/", views.ledger_detail, name="ledger_detail"),
    path("entries/<int:entry_id>/reverse/", views.reverse_entry, name="entry_reverse"),
]
```

## Immutability Guarantees

### Model-Level Protection

```python
# LedgerEntry.save() - prevents updates
def save(self, *args, **kwargs):
    if self.pk:
        raise ValidationError("Posted billing entries cannot be edited.")
    return super().save(*args, **kwargs)

# LedgerEntry.delete() - prevents deletion
def delete(self, *args, **kwargs):
    raise ValidationError("Posted billing entries cannot be deleted.")
```

### Database-Level Protection

- `0002_ledger_entry_immutability` migration installs triggers for additional enforcement
- Foreign key relationships use `on_delete=models.PROTECT`

## Idempotency System

Every operation uses `source_key` for deduplication:

```python
# First call posts the entry
entry1 = post_entry(member=member, source_key="flight_123")

# Duplicate call returns same entry (no duplicate charge)
entry2 = post_entry(member=member, source_key="flight_123")
assert entry1.pk == entry2.pk  # True
```

## Correction Workflow

Flight charges can be corrected with version tracking:

```python
# Original charges posted (version 1)
posted = post_flight_charges(flight=flight, actor=admin, allocations=allocs_v1)

# Later, corrections needed (version 2)
reversals, new_entries = correct_flight_charges(
    flight=flight,
    actor=admin,
    allocations=corrected_allocs,  # version 2
    effective_date=today,
    reason="Rate adjustment"
)

# Original entries now have reversal references
assert original.reversal is not None
assert new_entries[0].correction_group == group_uuid
```

## Balance Calculation

```python
from billing.services import get_balance

ledger = member.billing_ledger
balance = get_balance(ledger)
# Returns Decimal with current member balance
# Positive = money owed to club
# Negative = overpayment/credit
```

### Query Performance

The `billing_entry_statement_idx` composite index optimizes balance queries:
- Indexed on `(ledger, effective_date, created_at, id)`
- Enables fast aggregation of entries per ledger

## Error Handling

### Custom Exceptions

```python
from billing.exceptions import BillingDisabledError

try:
    post_charge(...)
except BillingDisabledError:
    # Handle disabled billing gracefully
    pass
```

### Validation Errors

All service functions raise `django.core.exceptions.ValidationError` for invalid operations. The service layer validates:
- Billing app enabled
- Positive amounts only (quantized to $0.01)
- No future effective dates
- Required relationships (source_key, flight, reversal targets)
- Amount consistency in corrections

## Testing Strategy

The billing app includes comprehensive test coverage:

```bash
# Run all billing tests
pytest billing/tests/ -v

# Key test modules:
billing/tests/test_ledger.py        # Ledger operations
billing/tests/test_manual_transactions.py  # Manual charges/payments
billing/tests/test_periods.py       # Period close logic
billing/tests/test_views.py         # View integration
billing/tests/conftest.py           # Fixtures (enable_billing_app)
```

### Test Fixtures

```python
@pytest.fixture
def enable_billing_app(db):
    """Enable billing app for test."""
    SiteConfiguration.objects.update(billing_app_enabled=True)
```

## Migration History

| Migration | Description |
|-----------|-------------|
| 0001_initial | Initial schema |
| 0002_ledger_entry_immutability | Entry immutability triggers |
| 0003_ledgerentry_flight_flightchargesnapshot | Flight link and FlightChargeSnapshot |
| 0004_snapshot_immutability | Snapshot integrity checks |
| 0007_billingperiod_billingperiodevent | Billing periods and close/reopen audit trail |

## Related Documentation

- [Data Models](models.md) - Detailed field specifications
- [API Reference](api.md) - Service layer API
- [Development Guide](development.md) - Contributing and setup
