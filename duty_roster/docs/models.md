# Duty Roster Models

**App:** `duty_roster`
**File:** `duty_roster/models.py`

## Overview

The Duty Roster app manages operational crew assignments, member availability, duty preferences, and instruction scheduling for the soaring club. It coordinates with the `members` and `logsheet` apps to ensure safe, efficient operations.

## Entity Relationship Diagram

```mermaid
erDiagram
    Member o|--o{ DutyRosterMessage : "last editor"
    Member ||--o{ MemberBlackout : "has blackout dates"
    Member ||--o| DutyPreference : "has preference profile"
    Member ||--o{ DutyPairing : "paired with"
    Member ||--o{ DutyPairing : "paired as"
    Member ||--o{ DutyAvoidance : "avoids member"
    Member ||--o{ DutyAvoidance : "avoided by"
    Member ||--o{ DutyAssignment : "assigned to"
    Member ||--o{ InstructionSlot : "requests instruction"
    Member ||--o{ InstructionSlot : "instructs"
    Member ||--o{ DutySwapRequest : "requests swap"
    Member ||--o{ DutySwapRequest : "receives direct request"
    Member ||--o{ DutySwapOffer : "makes offer"
    Member ||--o{ OpsIntent : "declares availability"
    Member ||--o{ GliderReservation : "reserves glider"
    Airfield ||--o{ DutyAssignment : "duty at"
    DutyAssignment ||--o{ InstructionSlot : "instruction during"
    DutySwapRequest ||--o{ DutySwapOffer : "receives offers"
    DutySwapRequest ||--|| DutySwapOffer : "accepts one offer"
    Glider ||--o{ OpsIntent : "flying glider"
    Glider ||--o{ GliderReservation : "reserved as"

    DutyRosterMessage {
        int id PK
        text content
        bool is_active
        datetime updated_at
        int updated_by FK "nullable"
    }

    MemberBlackout {
        int id PK
        int member FK
        date date
        string note
    }

    DutyPreference {
        int id PK
        int member FK
        string preferred_day "optional"
        text comment "optional"
        bool dont_schedule
        bool scheduling_suspended
        string suspended_reason "optional"
        date last_duty_date "optional"
        int instructor_percent
        int duty_officer_percent
        int ado_percent
        int towpilot_percent
        int commercial_pilot_percent
        decimal max_assignments_per_month
        bool allow_weekend_double
    }

    DutyPairing {
        int id PK
        int member FK
        int pair_with FK
    }

    DutyAvoidance {
        int id PK
        int member FK
        int avoid_with FK
    }

    DutyAssignment {
        int id PK
        date date "unique"
        int location FK "nullable"
        int duty_officer FK "nullable"
        int assistant_duty_officer FK "nullable"
        int instructor FK "nullable"
        int surge_instructor FK "nullable"
        int tow_pilot FK "nullable"
        int surge_tow_pilot FK "nullable"
        int commercial_pilot FK "nullable"
        bool surge_notified
        bool tow_surge_notified
        bool is_scheduled
        bool is_confirmed
        text notes
    }

    InstructionSlot {
        int id PK
        int assignment FK
        int student FK
        int instructor FK
        json instruction_types
        string student_notes
        string instructor_note
        string status
        string instructor_response
        datetime instructor_response_at
        datetime created_at
        datetime updated_at
    }

    DutySwapRequest {
        int id PK
        int requester FK
        string role
        date original_date
        string request_type
        int direct_request_to FK
        string dynamic_role_key
        string dynamic_role_label
        text notes
        bool is_emergency
        string status
        int accepted_offer FK
        datetime created_at
        datetime updated_at
        datetime fulfilled_at
    }

    DutySwapOffer {
        int id PK
        int swap_request FK
        int offered_by FK
        string offer_type
        date proposed_swap_date
        text notes
        string status
        bool is_blackout_conflict
        datetime created_at
        datetime responded_at
    }

    OpsIntent {
        int id PK
        int member FK
        date date
        json available_as
        int glider FK
        text notes
        datetime created_at
    }

    GliderReservation {
        int id PK
        int member FK
        int glider FK
        date date
        time start_time "optional"
        time end_time "optional"
        string reservation_type
        string time_preference
        string status
        text purpose
        datetime cancelled_at "optional"
        text cancellation_reason
        datetime created_at
        datetime updated_at
    }
```

## Models

### DutyRosterMessage

**Purpose:** Stores the singleton, rich-text rostermeister announcement shown on calendar pages.

**Key Features:**
- Singleton enforcement (one record only)
- Rich HTML content with sanitization
- Activate/deactivate toggle without deleting content

**Fields:**
- `content` (HTMLField): Message body shown in duty roster views
- `is_active` (BooleanField): Enables/disables display
- `updated_by` (FK to Member): Last editor
- `updated_at`: Last update timestamp

---

### MemberBlackout

**Purpose:** Tracks dates when members are unavailable for duty assignments.

**Key Features:**
- Prevents roster generator from assigning duties on specific dates
- Member-specified reasons for unavailability (vacation, medical, etc.)
- Used in duty roster generation algorithm

**Fields:**
- `member` (FK to Member): The member who is unavailable
- `date` (Date): The specific date of unavailability
- `note` (CharField): Optional note for context

**Usage:**
Members declare blackout dates through the duty roster UI. The roster generator respects these constraints when making assignments.

---

### DutyPreference

**Purpose:** Stores one profile of scheduling preferences and assignment-rate controls per member.

**Key Features:**
- Preferred operational day selection
- Suspension and exclusion flags for scheduling
- Role allocation percentages and max monthly assignment rate
- Weekend double-assignment opt-in

**Fields:**
- `member` (OneToOne to Member): The member preference profile owner
- `preferred_day` (CharField): Preferred day (`sat` or `sun`)
- `comment` (TextField): Freeform scheduling notes
- `dont_schedule` / `scheduling_suspended` (BooleanField): Scheduling controls
- `suspended_reason` (CharField): Explanation when scheduling is suspended
- `last_duty_date` (DateField): Last assigned duty date
- `instructor_percent`, `duty_officer_percent`, `ado_percent`, `towpilot_percent`, `commercial_pilot_percent` (PositiveIntegerField): Role allocation profile
- `max_assignments_per_month` (DecimalField): Assignment-rate cap
- `allow_weekend_double` (BooleanField): Allows both Saturday and Sunday assignments

**Usage:**
Members configure availability and assignment preferences through their profile. Roster generation uses these settings to balance coverage and member constraints.

---

### DutyPairing

**Purpose:** Defines requested pairings between members for duty assignments.

**Key Features:**
- Bidirectional relationship between two members
- Roster generator attempts to honor pairings when possible

**Fields:**
- `member` (FK to Member): Member expressing the preference
- `pair_with` (FK to Member): Member they would like to work with

**Usage:**
Members can request to be paired with specific members (e.g., mentor/mentee, preferred working relationships). Roster generator treats this as a soft constraint.

---

### DutyAvoidance

**Purpose:** Documents member requests to avoid being scheduled with specific other members.

**Key Features:**
- Allows members to request non-assignment with another member
- Roster generator respects these as hard constraints, applied in both directions

**Fields:**
- `member` (FK to Member): The member requesting the avoidance
- `avoid_with` (FK to Member): The member to avoid being scheduled with

**Usage:**
Members can request to not be scheduled with specific members. This is treated as a hard constraint by the roster generator to maintain harmonious operations.

---

### DutyAssignment

**Purpose:** Represents the complete duty roster for a single operational day at a specific airfield.

**Key Features:**
- Assigns all critical roles for operational day (DO, ADO, Instructor, Tow Pilot)
- Links to airfield for multi-site operations
- Related to instruction slots scheduled for that day
- Central model for daily operations coordination

**Fields:**
- `date` (Date): The operational date
- `location` (FK to Airfield, nullable): The airfield for this assignment
- `duty_officer` (FK to Member): Assigned Duty Officer
- `assistant_duty_officer` (FK to Member): Assigned Assistant Duty Officer
- `instructor` (FK to Member): Assigned Instructor
- `tow_pilot` (FK to Member): Assigned Tow Pilot
- `surge_instructor`, `surge_tow_pilot`, `commercial_pilot` (FK to Member): Additional crew
- `surge_notified`, `tow_surge_notified` (BooleanField): Whether the surge e-mails have been sent
- `is_scheduled`, `is_confirmed` (BooleanField): Scheduled versus ad-hoc day, and whether the day is confirmed
- `notes` (TextField): Additional notes or special instructions

**Constraints:**
- `date` is unique: one assignment row per operational day

**Related Models:**
- `InstructionSlot` (reverse FK): Instruction requests for this duty day

**Usage:**
Created by roster generator or manually by Duty Officers. Viewed by members to see their upcoming assignments. Updated through duty swap system when coverage is needed.

---

### InstructionSlot

**Purpose:** Manages instruction requests and assignments for specific duty days.

**Key Features:**
- Student requests instruction for a specific duty day
- Instructor can accept or reject requests
- Tracks status workflow (pending → confirmed/waitlist/cancelled)
- Links to specific DutyAssignment for coordination

**Fields:**
- `assignment` (FK to DutyAssignment): The duty day for instruction
- `student` (FK to Member): Student requesting instruction
- `instructor` (FK to Member): Instructor assigned (null until accepted)
- `instruction_types` (JSONField): List of instruction types requested
- `student_notes` (TextField): Student's note about their request
- `instructor_note` (TextField): Instructor's response note
- `status` (CharField): Current status (pending, confirmed, waitlist, cancelled)
- `instructor_response` (CharField): Instructor's decision (pending, accepted, rejected)
- `instructor_response_at` (DateTime): When instructor responded
- `created_at`, `updated_at`: Audit timestamps

**Choices:**
- Status: pending, confirmed, waitlist, cancelled
- Instructor Response: pending, accepted, rejected

**Constraints:**
- `unique_together`: One request per student per duty day

**Methods:**
- `accept(instructor, note)`: Instructor accepts the request
- `reject(note)`: Instructor rejects the request

**Workflow:**
1. Student creates instruction request (status=pending)
2. Instructor reviews and accepts/rejects
3. On accept: instructor assigned, status=confirmed
4. On reject: status=cancelled with note

**Usage:**
Students request instruction through the duty roster UI. Instructors see pending requests and can accept/reject. Used to coordinate instruction activities with operational duty assignments.

**When the roster is republished:**
A request belongs to its `DutyAssignment` and is deleted with it. Publishing a proposed roster updates a day that stays in the roster in place, so its requests are kept, whoever the new crew is. A request can name an instructor: the one who accepted it, or, for a pending request made while the day had a single instructor, that instructor. On publishing, every request of a kept day that is not cancelled and names someone who is not the day's primary or surge instructor now is detached from them, whether this publish took them off the day or they had left it earlier (a retracted surge offer, a swap, an admin edit). An accepted request goes back to pending, with its `instructor`, note and response time cleared, so that whoever instructs the day now decides on it and it counts towards their per-instructor limit once they accept it; a pending request only has its `instructor` cleared. An instructor who only moves between the primary and the surge position keeps their students. Students whose accepted request went back to pending are told in the app and, if they have an address, by e-mail (`duty_roster/roster_publish.py`). Students with a pending request on a day that has no instructor are told once as well: when the publish takes the day's last instructor away, or while a request of that day still named one. A day that is already past is left as it is. The new instructor is not sent a notice about requests already made; they see them on their requests page and in the pending-request badge. A day dropped from the roster is deleted together with its requests, after the publisher has confirmed, and the students with active requests are notified (unless the day is already past). The other ways of deleting a day also delete its requests, without a notice to the individual students: cancelling an ad-hoc day and the ad-hoc expiry job e-mail the members mailing list, and deleting a day in the Django admin notifies nobody.

---

### DutySwapRequest

**Purpose:** Manages requests from duty crew members who need coverage for their assigned duties.

**Key Features:**
- General broadcast (all eligible members) or direct request (specific member)
- Emergency flag for urgent situations (IMSAFE, medical)
- Status workflow (open → fulfilled/cancelled/expired)
- Linked to its duty day by `original_date` only (no foreign key to `DutyAssignment`). A `post_delete` signal in `signals.py` cancels open requests, and auto-declines their pending offers, once the day's `DutyAssignment` is gone after the transaction commits.
- Urgency calculation based on days until duty
- Critical role identification (Tow Pilot, DO)

**Fields:**
- `requester` (FK to Member): Member requesting the swap
- `role` (CharField): Role needing coverage (DO, ADO, INSTRUCTOR, TOW, DYNAMIC)
- `dynamic_role_key`, `dynamic_role_label`: Identify the configurable role when `role` is `DYNAMIC`
- `original_date` (Date): The duty date needing coverage
- `request_type` (CharField): "general" or "direct"
- `direct_request_to` (FK to Member): Target member for direct requests
- `notes` (TextField): Reason for needing coverage
- `is_emergency` (Boolean): Urgent request flag
- `status` (CharField): Current status (open, fulfilled, cancelled, expired)
- `accepted_offer` (OneToOne to DutySwapOffer): The accepted offer (if fulfilled)
- `created_at`, `updated_at`: Audit timestamps
- `fulfilled_at` (DateTime): When an offer was accepted

**Choices:**
- Roles: Duty Officer (DO), Assistant Duty Officer (ADO), Instructor (INSTRUCTOR), Tow Pilot (TOW), Dynamic Role (DYNAMIC)
- Request Types: general, direct
- Status: open, fulfilled, cancelled, expired

**Methods:**
- `get_role_title()`: Gets display title from SiteConfiguration
- `is_critical_role()`: Returns True for Tow Pilot or DO
- `days_until_duty()`: Calculates days remaining until duty date
- `get_urgency_level()`: Returns urgency (normal, soon, urgent, emergency)

**Urgency Levels:**
- **emergency**: `is_emergency=True` OR < 3 days until duty
- **urgent**: 3-7 days until duty
- **soon**: 8-14 days until duty
- **normal**: > 14 days until duty

**Workflow:**
1. Member sees assignment, clicks "Request Swap" (status=open)
2. Request sent to eligible members (general) or specific member (direct)
3. Members make offers (DutySwapOffer)
4. Requester accepts an offer → status=fulfilled
5. If no offers by duty date → status=expired

**Usage:**
Provides self-service duty coverage mechanism. Members handle their own swaps/coverage requests. Emergency requests get higher visibility. Nothing escalates an unfulfilled request automatically; the requester has to contact the Duty Officer (or a rostermeister, if the requester is the Duty Officer or no Duty Officer is assigned).

---

### DutySwapOffer

**Purpose:** Represents an offer from a member to help with a duty swap request.

**Key Features:**
- Two offer types: cover (take requester's shift) or swap (exchange shifts)
- Blackout conflict detection for swap proposals
- Status workflow (pending → accepted/declined/auto_declined/withdrawn)
- Auto-decline other offers when one is accepted
- A swap offer references the day it proposes by `proposed_swap_date` only (no foreign key to `DutyAssignment`). The same `post_delete` signal that closes requests auto-declines pending swap offers proposing a day that is gone after the transaction commits, and notifies the offerer and requester; the request itself stays open.
- Accepting a swap offer re-checks the proposed day (`_stale_swap_offer_reason` in `views_swap.py`, which locks the day's `DutyAssignment` row): if the day no longer exists, or the offerer no longer holds the requested role on it, the offer is auto-declined and both parties are notified, rather than the day being re-created or its current holder overwritten.
- An `auto_declined` offer does not count as "already made an offer": `make_offer` and the request detail page let that member offer again while the request is open.

**Fields:**
- `swap_request` (FK to DutySwapRequest): The request being responded to
- `offered_by` (FK to Member): Member making the offer
- `offer_type` (CharField): "cover" or "swap"
- `proposed_swap_date` (Date): Date offerer wants requester to take (swap only)
- `notes` (TextField): Optional note about the offer
- `status` (CharField): Current status
- `is_blackout_conflict` (Boolean): True if proposed date conflicts with requester's blackout
- `created_at`: When offer was made
- `responded_at` (DateTime): When requester responded

**Choices:**
- Offer Types: cover, swap
- Status: pending, accepted, declined, auto_declined, withdrawn

**Methods:**
- `check_blackout_conflict()`: Checks if proposed swap date is in requester's blackout
- `save()`: Auto-checks blackout conflict before saving

**Workflow:**
1. Member sees open swap request
2. Member creates offer (cover or swap with proposed date)
3. System checks for blackout conflicts (swap offers only)
4. Requester reviews offers, accepts one
5. Accepted offer triggers duty assignment updates
6. Other pending offers auto-decline

**Usage:**
Members respond to swap requests by making offers. Cover offers are simpler (just take the shift). Swap offers require proposing a date for requester to cover in return. System prevents swap proposals that conflict with requester's blackout dates.

---

### OpsIntent

**Purpose:** Captures member availability and operational intentions for specific dates.

**Key Features:**
- Multi-select activities (club single-seater, club two-seater, guest, private glider, FAA practical test)
- Optional glider specification
- Free-form notes for additional context
- Used for operational planning and resource allocation

**Fields:**
- `member` (FK to Member): Member declaring availability
- `date` (Date): The operational date
- `available_as` (JSONField): List of activity keys
- `glider` (FK to Glider): Specific glider member plans to fly (optional)
- `notes` (TextField): Additional notes about availability
- `created_at`: When intent was declared

**Activity Choices:**
- club_single: Fly Club Single-Seater
- club_two: Fly Club Two-Seater
- guest: Fly with Guest
- private: Fly Private Glider
- faa_practical_test: FAA Practical Test

Legacy keys (`club`, `towpilot`, `glider_pilot`, `instruction`) are still labelled for older records.

**Constraints:**
- `unique_together`: One intent record per member per date

**Methods:**
- `available_as_labels()`: Returns human-friendly labels for stored activity keys

**Usage:**
Members declare their operational intent for upcoming flying days. Helps Duty Officers and Operations team plan resources, coordinate instruction, and ensure adequate tow pilot coverage. Provides visibility into expected operational tempo.

---

### GliderReservation

**Purpose:** Supports member reservations of club gliders for upcoming operation dates.

**Key Features:**
- Date-based reservations tied to specific gliders and members
- Time preference and optional time window support
- Reservation status lifecycle (`confirmed`, `cancelled`, `completed`, `no_show`)
- Used by planning and notification workflows

**Fields:**
- `member` (FK to Member): Member making the reservation
- `glider` (FK to Glider): Reserved aircraft
- `date` (Date): Reservation date
- `start_time`, `end_time` (TimeField, optional): Specific time window
- `reservation_type` (CharField): Flight intent classification
- `time_preference` (CharField): Broad time-of-day preference
- `status` (CharField): Current reservation state
- `purpose` (TextField): Optional details
- `cancellation_reason` (TextField, optional): Explanation when a reservation is cancelled
- `cancelled_at` (DateTimeField, optional): Timestamp when reservation was cancelled
- `created_at`, `updated_at`: Audit timestamps

---

## Integration Notes

### Cross-App Dependencies
- **members.Member**: Central user model for all duty roster relationships
- **logsheet.Airfield**: Links duty assignments to specific operating locations
- **logsheet.Glider**: Links ops intent to specific aircraft
- **siteconfig.SiteConfiguration**: Provides role display titles via `get_role_title()`

### Related Systems
- **Roster Generator** (`roster_generator.py`): Uses MemberBlackout, DutyPreference, DutyPairing, DutyAvoidance to generate optimal duty assignments
- **Duty Swap System**: Coordinates DutySwapRequest and DutySwapOffer to enable member-driven coverage solutions
- **Instruction Coordination**: InstructionSlot links student requests to operational duty days
- **Notifications**: CronJob system sends reminders for upcoming duties, swap requests, instruction confirmations

### Data Flow
1. Members set preferences, blackouts, pairings → Roster Generator creates DutyAssignments
2. Students request instruction → InstructionSlots linked to DutyAssignments
3. Members need coverage → DutySwapRequests → DutySwapOffers → DutyAssignment updates
4. Members declare intent → OpsIntent provides operational planning visibility

## See Also
- [Duty Roster README](README.md) - Overview and usage
- [Roster Generator](management.md) - Automated roster generation
- [Views Documentation](views.md) - UI and workflows
- [Workflows: Duty Operations](../../docs/workflows/05-duty-roster-workflow.md) - Business processes
