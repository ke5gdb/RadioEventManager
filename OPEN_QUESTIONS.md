# Open Questions

Unresolved design questions raised while working on tasks. When one is decided, record the
decision and move it to "Resolved"; if it changes a settled decision, update `ARCHITECTURE.md` too.

## Open

_None._

## Resolved

### Q5: Live `log.append` for activity-log entries outside cards
**Raised in:** T15 · **Affects:** T08, T05, T09, T18, T25

T15 publishes `log.append` for every activity-log row the cards service writes. Other services
that write activity-log rows (resources and trackers in T08, events in T05, markers in T18) don't
publish `log.append` yet. A live log view (T25) would show card entries in real time but would
miss the rest until a reload.

Options:
- **a.** Add a shared `services/log.py` helper (ARCHITECTURE §2 already lists that file) that
  writes the row and publishes `log.append` on commit. Switch every service to it. This could be
  done as part of T25.
- **b.** Have T25's log view refetch on a timer instead of relying on `log.append`.

**Owner's lean (2026-11-22):** a (push every log entry), with low confidence.

**Analysis (Claude):** a looks right, and the risk is low.
- It's what ARCHITECTURE §3 already requires: every mutating service call must publish a
  realtime message after commit. The services that don't publish `log.append` are behind that
  rule, not following a different one.
- The volume is small. Log rows are written for human-scale actions (card changes, resource
  edits, tracker mapping). Position packets write no log rows, and since Q1 newly heard trackers
  don't either, so there's no packet-rate firehose.
- Messages are already limited to the active event, and clients refetch over REST when they
  reconnect. A missed `log.append` costs nothing, so a, unlike b, needs no polling.
- The main cost is that every service has to call the helper. A test that checks every
  activity-log row produces a `log.append` would catch any that don't.

**Decision (2026-11-22):** option a. Every activity-log row is pushed live as `log.append`.
- Add `rem/services/log.py` with one helper that writes an `activity_log` row and queues
  `log.append` (data: `ActivityLogOut`) with `realtime.publish_on_commit`. Move
  `cards.log_out()` there.
- Switch every service that writes activity-log rows to that helper: cards (T15), resources and
  trackers (T08), events (T05), markers (T18), and the manual entries from the `/log` page.
- Add a test that checks every `activity_log` row written by any service produces exactly one
  `log.append` after commit.
- Scheduled as part of **T25** (`TASKS.md` updated). `ARCHITECTURE.md` §3 updated to match.
- Until T25 lands, only card changes push `log.append`.

### Q2: Should card subtypes be tied to card type?
**Raised in:** T15 · **Affects:** T16, T21, T22

**Background.** A card has a **type**: `sag`, `supply`, `traffic`, or `other` (ARCHITECTURE
"Board"). A SAG card also has a **subtype**, which is the portal's two-level "nature of request"
from REQUIREMENTS.md:

| Portal choice | Subtype | What it means for net control |
|---|---|---|
| I need a ride → Mechanical issue | `ride.mechanical` | Send a SAG to carry the rider (and bike) |
| I need a ride → I'm tapping out | `ride.tapping_out` | Same; the rider is quitting |
| I need a ride → Medical issue | `ride.medical` | Same, flagged medical (red, sorted to top) |
| I need a ride → Other | `ride.other` | Same |
| I need mechanical assistance → Air | `assist.air` | Bring a pump; rider keeps riding |
| I need mechanical assistance → Tube | `assist.tube` | Bring a spare inner tube (a flat with no spare); rider keeps riding |
| I need mechanical assistance → Tools | `assist.tools` | Bring tools; rider keeps riding |
| I need mechanical assistance → Other | `assist.other` | Some other roadside help |

The `ride.` / `assist.` prefix matters because only `ride.*` cards take up seats in the SAG
(`party_size` counts against `seats_total`). An `assist.*` card sends a SAG out, but nobody gets in.

**The question.** The other card types (`supply`, e.g. "rest stop 2 needs ice"; `traffic`, e.g. a
message to relay; `other`) have no subtypes defined. T15 checks only that a subtype is one of the
eight values above. It doesn't check it against the type, so a `supply` card could be saved with
`assist.tube`, or with a `ride.*` subtype that would then use up seats.

Options:
- **a.** Keep it as it is. The board UI offers subtypes only for SAG cards, and the API stays lenient.
- **b.** Allow a subtype only on `type = sag` cards. Return 422 for any other type, and clear the
  subtype when a card's type changes away from SAG.
- **c.** Give each card type its own subtype list. That's a new list for supply, traffic, and other
  (e.g. supply → water / ice / food / medical supplies).

**Recommendation:** b. It stops a non-SAG card from taking up
seats, it's a small change in `services/cards.py`, and c can still be added later if supply or
traffic cards turn out to need categories.

**Decision (2026-11-22):** option b. Subtypes are allowed only on SAG cards.
- Creating or editing a non-SAG card with a subtype returns 422. Changing a card's type away from
  SAG clears its subtype (and so its medical flag and seat use), unless the same edit sends a
  subtype, which is rejected. A SAG card may still have no subtype.
- Every card type keeps a free-form `description` (up to 4000 characters) for details beyond the
  tool's structured fields, plus timestamped notes on the timeline.
- Implemented in `services/cards.py` (T15), with tests. `ARCHITECTURE.md` (Card subtypes) and
  `TASKS.md` T16 (modal shows subtype only for SAG cards) updated to match.

### Q4: Timestamps for skipped statuses
**Raised in:** T15 · **Affects:** T26 (stats), T25 (export)

`assigned_at`, `in_route_at`, and `completed_at` are set only the **first time a card enters each
status**. A forward jump (e.g. `requested` → `complete` to cancel, or `assigned` → `complete`
when the driver never tapped "Picked up") leaves the skipped timestamps **null**. Stats such as
"time to assign" or "time to pickup" must therefore handle missing values. They shouldn't treat a
missing value as zero or as the completion time.

Options:
- **a.** Keep the nulls. T26 leaves those cards out of the affected averages and reports how many
  cards had no value.
- **b.** When a jump skips a status, fill the skipped timestamps with the time of the jump.

**Decision (2026-11-22):** option a. A null timestamp is acceptable. When a timestamp a stat needs
is null, that card is **left out of that particular stat** (it still counts in every other stat,
such as counts by type and resolution). Never treat a null as zero or fill it in.
- `TASKS.md` T26 and `ARCHITECTURE.md` §4 (cards) updated to match. No code change in T15.

### Q3: How should assignment and status interact?
**Raised in:** T15 · **Affects:** T16 (board drag-and-drop, assign picker), T24 (driver view)

T15 implements these rules:
- Assigning a resource while `requested` moves the card to `assigned` (the TASKS.md rule).
- Moving a card **back to `requested` unassigns its resource**, since "requested" means waiting
  for a resource.
- **Unassigning** (`resource_id: null`) **leaves the status alone**, so a card can sit in
  `assigned` or `in_route` with no resource.
- Moving to `assigned` or `in_route` by status alone (e.g. a board drag) is allowed **without a
  resource**.

The last two allow states like "Assigned to nobody". Options:
- **a.** Keep these lenient rules. T16 should open the assign picker when a card without a
  resource is dropped on Assigned.
- **b.** Make them strict: moving to `assigned` or `in_route` requires a resource (409 without
  one), and unassigning moves the card back to `requested`.
- **c.** A mix: unassigning moves the card back to `requested`, but status moves without a
  resource stay allowed.

**Decision (2026-11-22):** option a, **provisional**. A card in Assigned (or In Route) with no
resource is valid for now. The owner wants to use the system in practice before deciding
whether to tighten this. Revisit after the first real or simulated event.
- No code change. T15 already behaves this way.
- T16 may still offer the assign picker when a card without a resource is dropped on Assigned,
  but must not require it.

### Q1: Unassigned-tracker flood from APRS-IS area filters
**Raised in:** T09/T10 · **Affects:** T11 (also T27, T31)

The dispatcher auto-creates an unassigned tracker (and one activity-log entry) for every
identifier it hears, as T09 specifies. With KISS (RF) that's a small number of local stations.
If T11 adds the optional `r/lat/lon/km` filter, APRS-IS will deliver every station in the event
area, so every passing car, home station, and weather station becomes an unassigned tracker.
That clutters the tracker list, the volunteer map's "heard but unassigned" section, and the
ICS-214 activity log.

Options:
- **a.** For APRS-IS, only accept packets from identifiers already mapped to a resource, and drop
  or skip auto-create for the rest. The `b/` filter still lets volunteers confirm assigned trackers.
- **b.** Auto-create for everyone, but don't write activity-log entries for APRS-IS-only stations,
  and have the UIs hide unassigned trackers heard only via APRS-IS.
- **c.** Don't use the `r/` filter at all; use only `b/` from assigned trackers.

Note that with only `b/`, a volunteer whose SSID hasn't been mapped yet won't appear via APRS-IS
(only via RF), which is the case the "heard but unassigned" list exists for.

**Decision (2026-11-22):** a variant of option b.
- Keep auto-creating unassigned trackers for every identifier heard (all sources).
- **No activity-log entry** for a newly heard unassigned tracker (dispatcher changed in T09).
- The **volunteer map tracker table (T31)** and the **admin tracker list (T27)** show only trackers
  assigned to a resource by default, with a "show all" toggle that adds unassigned ones.
- `map-state` carries all trackers; the page filters, so the Pi and VPS serve one shape.
- `ARCHITECTURE.md` (Volunteer map row) and `TASKS.md` (T11, T27, T31) updated to match.
