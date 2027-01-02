# Monthly Dues

Monthly Dues charges a month's dues to every member who owes them, in one step,
after the treasurer reviews the list.

## Setting the amounts

Each membership status has a **Monthly dues** amount, edited in the admin under
**Membership Statuses**. Webmasters and Member Managers can edit it; billing
access alone isn't enough.

| Value | Meaning |
|---|---|
| Above zero | Members with this status are charged this amount |
| 0 | Members with this status pay no dues |
| Blank | Not decided; the Monthly Dues page names the active members affected |

Members who pay a different amount need a status of their own. For example, a
club whose glider owners pay half can add an "Owner Member" status. A new status
also needs its active, pilot and passenger settings, and any role mappings.

Every month is charged at today's amount and for today's status, including
earlier months, so charge a month before changing its rate. Charges that have
already posted don't change.

## Charging a month

**Club Finances → Monthly Dues** (`/billing/dues/`). When club accounting is
off, the link is in the menu next to Member Billing. It needs billing access.

1. Choose the month: this month or any of the 11 before it. Once Finances Setup
   is done, choose the income account too; Membership Dues is preselected if the
   club has an active income account by that name. Select **Update preview** after
   changing either one.
2. Review the list. Untick anyone who shouldn't be charged.
3. Select **Charge dues**.

These members start unticked, with a note saying why:

- members who joined after the first of the month;
- members with a manual charge that month that looks like dues, because its
  description mentions dues or it went to the chosen income account;
- members whose dues for the month were charged and then reversed;
- members whose account isn't active, such as someone still being onboarded.

Members already charged for the month are listed too, but can't be ticked.

Partial months aren't calculated. Post a manual charge on the member's ledger.

## What posts

Each member gets a manual charge described as "Monthly dues, January 2027",
dated the first of the month. Once the club books are live, each charge also
posts to the chosen income account.

- All the charges post, or none do. If a ticked member's amount or notes changed
  after the page opened, nothing posts and the list has to be reviewed again.
- This page can't charge a member twice for the same month unless the first
  charge was reversed. Each charge has a unique `source_key`,
  `dues:<year>-<month>:<member id>`, with `:2`, `:3` and so on added when dues
  are charged again after a reversal.
- Closed billing periods and future months are refused.
- To undo a charge, reverse it from the member's ledger.

Nothing is charged automatically. Every ledger entry records the person who
posted it, and a scheduled job has no such person.

## Code

| File | Purpose |
|---|---|
| `siteconfig/models.py` | `MembershipStatus.monthly_dues` |
| `dues.py` | Who owes dues, and `charge_dues` |
| `dues_forms.py` | Month and income account picker |
| `dues_views.py` | The Monthly Dues page |
| `tests/test_dues.py` | Tests |
