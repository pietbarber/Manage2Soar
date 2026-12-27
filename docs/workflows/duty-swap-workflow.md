# Duty Swap Workflow - Issue #1

> Note (Issue #1): Duty swap is now treated as part of the main duty roster workflow.
> This document remains as detailed historical/reference material.
> Primary workflow: [05-duty-roster-workflow.md](05-duty-roster-workflow.md).
>
> The process flow diagram below shows the original design. The implementation differs from it, notably:
> a pure cover offer is accepted automatically, reminders follow a fixed day schedule, and there is no
> automatic emergency escalation (see "Reminders" under Key Features).

## Overview
This workflow handles the process where duty crew members (instructors, tow pilots, duty officers, assistant duty officers) need to find replacements for their scheduled duties when conflicts arise.

## User Story
Alice is the designated flight instructor scheduled for duty on Saturday, but she has a bar mitzvah to attend and can't make it. She needs to find a replacement. In the legacy system, all interactions happened via email. In the new system, the duty roster program handles all swaps through the web interface with no direct email interaction between instructors.

## Complete Workflow

```mermaid
graph TB
    Start[Alice: Instructor on Saturday] --> Conflict{Alice has<br/>conflict}
    Conflict -->|Yes| CalendarClick[Alice clicks Saturday<br/>on duty calendar]
    CalendarClick --> DayModal[Day detail modal opens]
    DayModal --> RequestButton[Alice clicks<br/>'Request Swap/Coverage']

    RequestButton --> RequestForm[Request Form]
    RequestForm --> FormFields{Fill form}

    FormFields --> Role[Role: Instructor<br/>pre-filled]
    FormFields --> Date[Date: Saturday<br/>pre-filled]
    FormFields --> RequestType{Request Type}
    FormFields --> Emergency[Emergency?<br/>Yes/No]
    FormFields --> Notes[Notes:<br/>'Bar mitzvah']

    RequestType -->|General| GeneralReq[Broadcast to all<br/>eligible instructors]
    RequestType -->|Direct| DirectReq[Direct to specific<br/>member Bob]

    GeneralReq --> EmailAll[Email sent to:<br/>Bob, Charlie, all instructors]
    DirectReq --> EmailBob[Email sent to:<br/>Bob only]

    EmailAll --> ViewRequest1[Bob receives email]
    EmailAll --> ViewRequest2[Charlie receives email]
    EmailBob --> ViewRequest1

    ViewRequest1 --> BobDecision{Bob's Action}
    ViewRequest2 --> CharlieDecision{Charlie's Action}

    BobDecision -->|Ignore| WaitMore[Request stays open]
    BobDecision -->|Decline| BobDeclines[Bob explicitly declines]
    BobDecision -->|Make Offer| BobOffer[Bob creates offer]

    CharlieDecision -->|Ignore| WaitMore
    CharlieDecision -->|Decline| CharlieDeclines[Charlie explicitly declines]
    CharlieDecision -->|Make Offer| CharlieOffer[Charlie creates offer]

    BobDeclines --> NotifyAliceDecline[Email Alice:<br/>'Bob declined your request']
    CharlieDeclines --> NotifyAliceDecline

    NotifyAliceDecline --> AliceAfterDecline{Alice's Decision}
    AliceAfterDecline -->|Cancel Request| CancelRequest
    AliceAfterDecline -->|Broadcast to All| ConvertToGeneral[Convert to General Request]
    AliceAfterDecline -->|Wait for Others| WaitMore

    ConvertToGeneral --> EmailAll

    BobOffer --> OfferType1{Bob's Offer Type}
    OfferType1 -->|Swap| BobSwapDate[Bob proposes:<br/>Next Saturday]
    OfferType1 -->|Cover| BobCover[Bob: I'll just take it<br/>no swap needed]

    BobSwapDate --> CheckBlackout1{Is Bob's date in<br/>Alice's blackout?}
    CheckBlackout1 -->|Yes| WarnAlice1[⚠️ Warning to Alice:<br/>'Bob's date is in your<br/>blackout period']
    CheckBlackout1 -->|No| OffersExist

    WarnAlice1 --> OffersExist

    CharlieOffer --> OfferType2{Charlie's Offer Type}
    OfferType2 -->|Swap| CharlieSwapDate[Charlie proposes:<br/>2 weeks Saturday]
    OfferType2 -->|Cover| CharlieCover[Charlie: I'll take it<br/>no swap needed]

    CharlieSwapDate --> CheckBlackout2{Is Charlie's date in<br/>Alice's blackout?}
    CheckBlackout2 -->|Yes| WarnAlice2[⚠️ Warning to Alice:<br/>'Charlie's date is in your<br/>blackout period']
    CheckBlackout2 -->|No| OffersExist

    WarnAlice2 --> OffersExist

    BobCover --> OffersExist[Alice has offers]
    CharlieCover --> OffersExist

    OffersExist --> AliceNotified[Email to Alice:<br/>'You have offers!']
    AliceNotified --> AliceReview[Alice views<br/>'My Swap Requests']

    AliceReview --> AliceChoice{Alice's Decision}

    AliceChoice -->|Accept Bob| AcceptBob[Alice accepts Bob's offer]
    AliceChoice -->|Accept Charlie| AcceptCharlie[Alice accepts Charlie's offer]
    AliceChoice -->|Cancel Request| CancelRequest[Alice cancels request]
    AliceChoice -->|Wait| KeepOpen[Request stays open]

    AcceptBob --> BobOfferType{Bob's offer was}
    AcceptCharlie --> CharlieOfferType{Charlie's offer was}

    BobOfferType -->|Swap| SwapDuties1[System swaps:<br/>This Sat: Bob instructor<br/>Next Sat: Alice instructor]
    BobOfferType -->|Cover| CoverDuties1[System updates:<br/>This Sat: Bob instructor<br/>Alice: no swap needed]

    CharlieOfferType -->|Swap| SwapDuties2[System swaps:<br/>This Sat: Charlie instructor<br/>2wk Sat: Alice instructor]
    CharlieOfferType -->|Cover| CoverDuties2[System updates:<br/>This Sat: Charlie instructor<br/>Alice: no swap needed]

    SwapDuties1 --> MarkFulfilled[Mark request fulfilled]
    CoverDuties1 --> MarkFulfilled
    SwapDuties2 --> MarkFulfilled
    CoverDuties2 --> MarkFulfilled

    MarkFulfilled --> DeclineOthers[Auto-decline other offers]
    DeclineOthers --> NotifyBoth[Email confirmations to:<br/>Alice + Bob/Charlie]

    NotifyBoth --> UpdateCalendar[Update duty calendar<br/>visible to all members]
    UpdateCalendar --> Complete[✅ Swap Complete]

    CancelRequest --> NotifyAllRecipients[Email ALL originally notified:<br/>'Alice cancelled - you're off the hook']
    NotifyAllRecipients --> ArchiveRequest[Archive cancelled request]
    ArchiveRequest --> End[End]

    KeepOpen --> TimeCheck{Time until duty}
    WaitMore --> TimeCheck

    TimeCheck -->|>48 hours| StayOpen[Request stays open<br/>normal priority]
    TimeCheck -->|24-48 hours| EscalateWarning[Send reminder email:<br/>'Still need coverage!']
    TimeCheck -->|<24 hours| EscalateEmergency[Auto-escalate to<br/>EMERGENCY status]

    EscalateEmergency --> NotifyDO[Email Duty Officer:<br/>'No coverage for Saturday']
    NotifyDO --> RoleCheck{What role<br/>is missing?}

    RoleCheck -->|Tow Pilot| MustCancel[CRITICAL: No tow pilot<br/>= No operations possible]
    RoleCheck -->|Duty Officer| MustCancel2[CRITICAL: No DO<br/>= No one in charge]
    RoleCheck -->|Instructor| OptionalCancel{Duty Officer<br/>Decision}
    RoleCheck -->|ADO| OptionalCancel

    MustCancel --> CancelOps[DO cancels operations<br/>for Saturday]
    MustCancel2 --> CancelOps

    DOAssigns --> MarkFulfilled
    OpsWithout --> NotifyMembers[Email members:<br/>'No role Saturday,<br/>ops still happening']
    NotifyMembers --> End
    CancelOps --> NotifyAll[Email all members:<br/>'Ops cancelled Saturday']
    NotifyAll --> End

    StayOpen --> MoreOffers{More offers<br/>come in?}
    MoreOffers -->|Yes| AliceNotified
    MoreOffers -->|No| TimeCheck

    EscalateWarning --> MoreOffers

    Complete --> End

    style Start fill:#e1f5ff
    style Complete fill:#c8e6c9
    style End fill:#ffcdd2
    style EscalateEmergency fill:#ff9800
    style CancelOps fill:#f44336
    style MarkFulfilled fill:#4caf50
    style NotifyDO fill:#ff5722
```

## Key Features

### 1. Request Types
- **General Broadcast**: Request sent to all eligible members for that role
- **Direct Request**: Request sent to a specific member only
  - If the member declines, Alice can broadcast to all eligible members

Note: Alice doesn't specify whether she wants a swap or cover - that's Bob's choice when he makes his offer.

### 2. Offer Types
When Bob responds to Alice's request, he chooses:
- **Swap**: "I'll take your Saturday if you take my [proposed date]"
- **Cover**: "I'll just take your Saturday, no swap needed"

Note: Bob decides what type of help to offer. A cover offer is accepted automatically and fulfils the request; only swap offers wait for Alice's decision.

### 3. Blackout Date Checking
When someone offers a **swap** (not a cover), the system checks if the proposed swap date falls within Alice's blackout dates:
- **Warning shown**: "⚠️ This date is in your blackout period"
- **Alice can still accept**: But she's warned before committing
- **Cover offers**: No blackout check needed (Alice isn't taking a date)

### 4. Reminders
- Reminder emails go to the originally notified members (the direct-request target, or all eligible members for a general request), the requester and active rostermeisters 14, 7, 3 and 1 days before the duty date (`remind_open_swap_requests`, scheduled daily in `k8s-cronjobs.yaml`)
- There is no automatic emergency escalation or Duty Officer notification
- The requester can flag a request as urgent; the box is pre-ticked when the duty date is two days away or less

### 5. Resolution Paths
- Requester accepts a swap offer (or a cover offer is accepted automatically) → swap/cover completed
- Requester cancels request → **all originally notified members** get "all clear" email (whether they made an offer or not)
- Nightly system job expires stale requests (`open` with duty date in the past) → request marked `expired`, pending offers marked `auto_declined`, and expiry notifications sent
- No offers as the duty date approaches → nothing happens automatically and nobody is notified beyond the reminders, which are sent only where the deployment schedules `remind_open_swap_requests`; the requester has to contact the Duty Officer (or a rostermeister, if the requester is the Duty Officer or no Duty Officer is assigned), who decides based on role:
  - **Critical roles (Tow Pilot, Duty Officer)**: Operations MUST be cancelled
    - No tow pilot = can't fly
    - No duty officer = no one in charge
  - **Optional roles (Instructor, ADO)**: Operations can proceed without role, or DO can cancel, or DO can manually assign someone
- Request stays open until resolved or duty day arrives

### 6. Automatic Expiry of Stale Requests
- A scheduled backend command runs nightly to close stale open requests whose duty date has already passed.
- This path uses status `expired` (not `cancelled`) so historical records clearly distinguish system expiry from member-initiated cancellation.
- Any pending offers on expired requests are set to `auto_declined`.
- Requester and impacted offerers receive expiry-specific notifications.

### 7. Roles Covered
- Instructor
- Tow Pilot
- Duty Officer
- Assistant Duty Officer

### 8. Site Configuration Constraints
**Critical**: Swap requests are only available for roles that are **scheduled** ahead of time.

From `SiteConfiguration`:
- `schedule_instructors` (default=False): "We schedule Instructors ahead of time"
- `schedule_tow_pilots` (default=False): "We schedule tow pilots ahead of time"
- `schedule_duty_officers` (default=False): "We schedule Duty Officers ahead of time"
- `schedule_assistant_duty_officers` (default=False): "We schedule Assistant Duty Officers ahead of time"

**Business Rules:**
- If a role is NOT scheduled (flag=False), swap requests cannot be created for that role
- Example: If `schedule_tow_pilots=False`, tow pilots show up ad-hoc, so there's no scheduled assignment to swap
- UI should hide "Request Swap" button for unscheduled roles
- Form validation should check scheduling config before accepting requests

**Critical Role Fallback:**
- If **Tow Pilot** or **Duty Officer** are NOT scheduled (ad-hoc model), the club must have a fallback plan:
  - Rely on self-volunteers showing up
  - Cancel operations if no one appears
  - This is outside the swap system's scope (no scheduled assignment = nothing to swap)

## Email Notifications

### Request Created
**To:** All eligible members (or specific member if direct request)
**Content:**
- Who needs coverage (Alice)
- What role (Instructor)
- What date (Saturday)
- Why (bar mitzvah)
- Link to make an offer

### Offer Made
**To:** Requester (Alice)
**Content:**
- Who made offer (Bob)
- What type of offer:
  - **Swap**: Bob will take Saturday if Alice takes [proposed date]
  - **Cover**: Bob will just take Saturday, no swap needed
- **Blackout warning** (if swap date is in Alice's blackout period): "\u26a0\ufe0f Warning: This date is in your blackout period"
- Link to review and accept/decline (sent for swap offers; a cover offer is accepted automatically)

### Request Declined by Member
**To:** Requester (Alice)
**Content:**
- Who declined (Bob)
- Optional: Bob's reason for declining
- Options for Alice:
  - Cancel the request
  - Broadcast to all eligible members (if it was a direct request)
  - Wait for other offers
- Link to manage request

### Offer Accepted
**To:** Both parties (Alice and Bob)
**Content:**
- Swap details confirmed
- Updated calendar dates
- Thank you message

### Offer Auto-declined
**To:** Declined offerer (Charlie)
**Content:**
- Alice accepted another offer
- Thank you for offering
- Encouragement to help with future requests

### Request Cancelled
**To:** All originally notified members (the direct-request target, or all eligible members for a general request)
**Content:**
- Alice cancelled the request
- No longer needs help
- Thank you for offering

### Emergency Escalation (designed, not implemented)
**To:** Duty Officer
**Content:**
- Critical: No coverage for [Role] on [Date]
- Requester: Alice
- Time remaining: <24 hours
- **If Tow Pilot or Duty Officer**: Operations MUST be cancelled (critical roles)
  - No tow pilot = can't fly
  - No duty officer = no one in charge
- **If Instructor/ADO**: Options available (proceed without role, find someone, or cancel)
- Link to duty assignment editor

### Operations Cancelled (designed, not implemented)
**To:** All active members
**Content:**
- Operations cancelled for [Date]
- Reason: No [Role] coverage available
- **Critical roles**: Tow Pilot, Duty Officer (required for operations)
  - No tow pilot = can't fly
  - No duty officer = no one in charge
- **Optional roles**: Instructor, ADO (ops can proceed without, but better to have)
- Contact Duty Officer with questions

### Operations Proceeding Without Role (designed, not implemented)
**To:** All active members
**Content:**
- Operations happening on [Date]
- Note: No [Role] available this day
- Example: "No instructor available Saturday - club gliders only, no instruction"
- Contact Duty Officer if you can help fill the role

## Open Questions

### Q1: Multiple Offers - Negotiation
Should Bob & Charlie be able to negotiate/comment on offers, or does Alice just pick one and others auto-decline?

### Q2: Cover Accounting
If Bob "covers" Alice with no swap expected, should we:
- Track it as a favor owed?
- Affect future roster fairness?
- Just update calendar with no accounting?

### Q3: Emergency Escalation - DO UI
If emergency escalation is implemented, when the DO gets the notification should they have UI to:
- Manually assign someone (requires their permission)?
- Or just email/call and manually update the calendar in admin?

### Q4: Mixed Scheduling Models - ANSWERED
**Question:** What if some roles are scheduled and others are ad-hoc?
**Answer:** Swap system only operates on scheduled roles (those with `schedule_[role]=True`). Unscheduled roles operate outside this system on self-volunteer basis.

## Technical Implementation Notes

### Existing Models (already in codebase)
- `DutySwapRequest`: Request for coverage/swap
- `DutySwapOffer`: Offer to help with a request
- `DutyAssignment`: The actual duty assignments

### Implemented Components
- Views for creating/managing requests and making/accepting offers: `duty_roster/views_swap.py`
- Templates: `duty_roster/templates/duty_roster/swap/`
- Email templates for notifications
- URL routing: `duty_roster/urls.py`
- Management commands (CronJobs): `expire_past_swap_requests`, `remind_open_swap_requests`
- Tests for the workflow

### UI Access Points
- **Calendar day modal**: "Request Swap" button when viewing your own duty
- **Duty Roster navbar**: Link to "My Swap Requests" and "Open Requests"
- **Dashboard**: Alerts for pending offers/requests
