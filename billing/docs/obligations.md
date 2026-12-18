# Club Obligations

Club Obligations is a checklist of the club's recurring paperwork: filings,
renewals and payments that are easy to forget and hard to hand over to the
next officer. Examples:

- IRS Form 990 or 990-N, every year
- A state's nonprofit filing, such as California's Statement of Information, every 2 years
- Insurance renewal and aircraft property tax, every year
- FAA aircraft registration renewals

Nothing is preloaded: each club enters its own obligations. A club that adds
none sees an empty page and gets no reminders.

## Where it is

**Club Finances → Club Obligations** (`/billing/obligations/`). When club
accounting is off, the link is in the menu next to Member Billing. The billing
app must be enabled.

## Who can use it

| Person | Can do |
|---|---|
| Anyone with billing access (treasurers) | See every obligation, add and edit them, and mark them done |
| The member an obligation is assigned to | See and mark done the obligations assigned to them |
| Other members | Nothing; the page returns 403 |

Assigning an obligation to a member, such as the secretary for a state
filing, lets them complete it without giving them access to the club's books.

## Fields

| Field | Meaning |
|---|---|
| Name, agency | What it is and who it's filed with or paid to |
| Next due date | When the current cycle is due |
| Repeats | One time only, or every 1, 3, 6, 12, 24, 36, 60 or 84 months |
| Responsible member | Who gets the reminders. Blank means every treasurer |
| Remind this many days before | For example `60, 30, 7`. Blank means only on the due date |
| Expected cost, website, how to complete it | Notes for whoever does it next |
| Active | Inactive obligations keep their history but get no reminders |

## Marking it done

**Mark as done** records the date, who did it, the amount paid, a confirmation
number, a link to the filed document and notes. Then it moves the due date
forward one cycle. The new date counts from the old due date, not the date it
was done, so filing early or late never shifts the schedule. A one-time
obligation becomes inactive instead. Every completion stays in the history.

Documents are stored as links, such as a shared Google Drive link, rather than
uploaded. Uploaded media can be publicly served, and filings can contain
officers' personal details.

Marking an obligation done doesn't post anything to the club books. Record
any fee the club paid as an expense too.

## Reminders

The `send_obligation_reminders` job runs daily at 8:00 AM UTC. For each active
obligation it sends an email and an in-app notification:

- on each reminder day, such as 60, 30 and 7 days before the due date;
- on the due date;
- weekly while it is overdue.

Only the closest reminder is sent, so an obligation added 5 days before its
due date, or a run that was missed, sends one reminder rather than several.
Each reminder is sent once per due date. Editing the due date, the reminder
days or the active flag starts the reminders over.

The job does nothing while the billing app is disabled. Run it by hand with:

```bash
python manage.py send_obligation_reminders --dry-run
```

## Code

| File | Purpose |
|---|---|
| `models.py` | `ClubObligation` and `ObligationCompletion` |
| `obligations.py` | Due-date math, `record_completion`, access rules, reminders |
| `obligation_forms.py` | Add/edit and mark-as-done forms |
| `obligation_views.py` | List, detail, add/edit and mark-as-done views |
| `management/commands/send_obligation_reminders.py` | The daily job |
| `tests/test_obligations.py` | Tests |
