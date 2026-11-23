# Net control operator guide

This guide is for the radio operators who run net control with RadioEventManager. It covers the
daily workflow, not installation. For setup see [`pi-setup.md`](pi-setup.md) and
[`portal-setup.md`](portal-setup.md); an admin normally does that before the event.

The app never shows arrival-time estimates. It tells you where people and vehicles are and what
state each request is in; judging how long things will take is your job.

## 1. Signing in and finding your way

Open the Pi's address in a browser (for example `http://rem.local:8080/`) and sign in at `/login`
with your callsign and password. An admin creates accounts under **Admin → Users**. Several
operators can be signed in at once; everyone sees changes live.

Every page has the same top bar:

- Navigation: **Board**, **Map**, **Ops**, **Log**, **Stats**, **Admin**. (Admin pages need an admin
  account.)
- The active event's name.
- The **Portal** light (only shown when the Pi is linked to a VPS portal). Green means linked,
  amber means unstable, red means the link is down. Hover it for the last contact time and the
  last error. See [When things go wrong](#14-when-things-go-wrong).
- A connection dot (live, reconnecting, signed out) and your callsign. If the connection drops, a
  "Connection lost. Reconnecting..." banner appears and the page refreshes itself when it is back.
- **Sign out**.

If the board says "There is no active event", an admin has to activate one in **Admin → Events**.

## 2. The /ops screen

**Ops** puts the map on the left and the board on the right. Drag the divider (or use the left and
right arrow keys on it) to resize; your choice is remembered. On a narrow screen they stack. The
**Board** and **Map** pages show each one full-width. Most net controls leave **Ops** open all day.

The board has four columns, the same for every kind of card:

**Requested -> Assigned -> In Route -> Complete**

Click a card to open its side panel with details, a timeline of everything that happened to it, a
note box ("Add a note..."), and **Edit** / **Assign...** buttons. Drag a card to another column to
change its status (on a touch screen, press and hold for a moment first). Dropping a card on
**Assigned** with nobody assigned opens the assign list; dropping on **Complete** asks how it ended
(see [Closing cards](#9-closing-cards)).

The toolbar has **+ New card**, filter chips by type (SAG, Supply, Traffic, Other), a "Hide
Complete older than N min" option (default 60), and a **Sound on / Sound off** button.

## 3. Entering a radio request

Press **+ New card** (or right-click the map and choose "Create action item here..."). Fill in:

- **Type**: SAG, Supply, Traffic or Other. For SAG cards also choose a **Subtype**: Ride (mechanical,
  tapping out, medical, other) or Assist (air, tube, tools, other).
- **Bib**, **Callback phone**, **Source** (Radio, Phone, Portal, Map, Other), **Priority** (a
  number; higher sorts first within a column).
- **Party size** for ride requests: how many people need seats. Assist requests take no seat.
- **Medical**: tick it for anything medical. It is forced on for "Ride: medical".
- **Description**: what happened and what the rider needs. Every card type has one.
- **Location** (below), and **Location notes** for landmarks or addresses.

Press **Create card**. The card appears in Requested on every operator's screen.

### Setting the location

The Location box has four tabs. Use whichever matches what the caller told you:

1. **Route + mile**: pick the route and type the mile marker. A mile marker always belongs to a
   route, because routes overlap.
2. **Pick on map**: click the map to drop a pin. Good when the caller describes a spot you can see.
3. **Search**: type a marker name, a resource, a card, a route mile, or (when you are online) an
   address or intersection. Local results always work offline; address search says it is
   unavailable when there is no internet.
4. **Marker**: pick an existing marker such as a rest stop or hazard.

Right-clicking (or long-pressing) the map also offers "Add marker here...", "Copy coordinates" and
"What mile is this?", which lists every route and mile near that point.

### "Which pass?"

Routes overlap and many have out-and-back sections, so one spot on the ground can be several
different places on the course (for example mile 12 outbound and mile 31 on the way back). When the
app turns a map point, a search result or a marker into route miles and finds more than one
possibility, it does not guess. It shows **Which pass?** with each candidate as `route - mile` and
how many meters it is from the route line. Ask the rider which direction they are going, or what
they passed last, and pick that one. If you save without choosing, a "Which pass?" dialog appears
after saving; you can dismiss it, and the card keeps its coordinates and can be fixed later with
**Edit**. Entering route + mile directly never has this ambiguity.

## 4. Assigning SAGs and reading seats

Press **Assign...** on a Requested card (or **Assign...** / **Reassign...** in the card panel, or
drop the card on Assigned). The list shows every resource with its status, last position report
("seen 2m ago" or "seen never"), and for SAGs its seats:

- **2/4 seats** means two seats are in use of four. Seats used is the total party size of the
  SAG's ride cards that are Assigned or In Route. A seat count already counts the lower of people
  seats and bike capacity, as reported by the SAG.
- Under each resource is the list of cards it already has.
- If a SAG is over capacity, or the card you are assigning would push it over, the list shows a
  warning in red, such as "Adding 2 would exceed capacity (3/4)".

Over-capacity is a warning, not a block. You know the vehicles better than the app does; if you
assign anyway you also get a warning toast. Choose **Unassign** to take a card back. Moving a card to
another SAG shows "Reassigned from X to Y" on the timeline. The seat count appears on the board card
(`-> SAG 2 2/4 seats`), the card panel and in the SAG's map popup.

Only SAG ride cards use seats; assist cards (air, tube, tools) never do.

## 5. Medical cards, aging colors and chimes

- **Medical** cards have a red outline and a MEDICAL badge and always sit at the top of their column.
- Within a column, higher **P** (priority) numbers come first, then the card that has waited longest.
- The **time on the card** is how long since its last status change.
- **Aging**: a Requested card turns amber after 10 minutes without being assigned, and orange-red
  after twice that. An Assigned card does the same after 30 minutes. These are the defaults; an
  admin can change them per event in **Admin → Events** (Thresholds). In Route and Complete cards
  do not age.
- **Chimes**: a new card created by another operator plays a two-tone chime, a card from the
  portal plays a distinct triple beep, and the new card flashes for a few seconds. You do not hear
  chimes for cards you create yourself. Browsers keep sound locked until
  you click or press a key on the page: if you see "Click here to enable sound alerts for new
  cards", click it. **Sound off** mutes it on that computer.

## 6. Cards from the portal

Riders can scan a QR code (printed on bib cards) and submit a SAG request themselves. There are two
portals, side by side: the **public (VPS)** one, reachable over cell data when the VPS is set up, and
the **Pi (local Wi-Fi)** one, served by the Pi itself to phones on the net control Wi-Fi/LAN. Both
create the same kind of card. The form asks for bib, callback phone, what they need, party size, location and
details. Within a few seconds a new card appears on the board with source **Portal**, the beep plays,
and the card shows the rider's location (a point on the map, or a route mile if they chose a route).
Treat it like any other card: call the callback phone to confirm, then assign it.

What the requester sees: after sending, they get a status page that updates itself. It shows the
stage: **Received, waiting for a SAG**, **SAG assigned**, **Picked up** (or **Help arrived** for
non-ride requests), then **Complete**, **Cancelled**, or the closed wording below. While the card is Assigned the page
shows a map with their location and the assigned SAG's live position; the position is hidden once
the card is In Route or Complete. They are told to call net control (the event's net control phone) to
change or cancel. Resolutions map to what they read:

| You close it as | They see |
|---|---|
| Completed | Complete |
| Cancelled | Cancelled |
| Duplicate | Closed (duplicate request) |
| No contact | Closed (we couldn't reach you) |

Pick the resolution with that in mind. After 24 hours the VPS purges the card's details (requests
made on the Pi's own portal never reach the VPS).

### Repeat requests

A rider who submits again with the same bib while they still have an open request does not create a
second card. The new submission is added to the existing card as a note ("Repeat portal request
(bib ...)") with a portal attribution on the timeline; read the timeline for the update. If they
submit again after the card was completed, the Pi opens a **new card** copying the old one's bib,
type, phone and location, with the new text as its description, a timeline note "Repeat request after
#N was closed.", and a matching note on the old card. The rider's status page follows the new card.

### Portal open and closed

The public (VPS) portal accepts requests only while the event is active **and** "Public (VPS) portal
open" is ticked (**Admin → Events**, under "Links & QR codes", then **Apply**). The Pi (local Wi-Fi)
portal ignores that checkbox: it is always on while the event is active. When closed, the form tells
riders to call net control. Both portals limit how many requests one IP address can send in a short
time.

## 7. Driver links

Each SAG can have a **driver link**: a secret web address, usually shown to the crew as a QR code.
No login is needed. It works on the net control Wi-Fi and, if the VPS portal is set up, over cell data.

On their phone a driver sees:

- The vehicle's name and **seats used/seats total**, the event name, and the net control phone number.
- Only that vehicle's own open cards (Assigned or In Route), medical ones first, each with bib, phone
  (tap to call), location, details, notes and an **Open in Maps** link.
- Three actions per card: **Picked up**, **Complete** and **Add note**.

Taps are sent with an id so they can be retried safely; if the phone has no signal the page shows
"No connection" and the actions go through when it comes back. On the Pi the action appears on the card
like any change, marked "via driver link (SAG 2)". A driver's **Complete** closes the card with the resolution
"Completed". Use **Cancelled** or the other resolutions yourself when that is the right answer.

### Rejected taps

Sometimes a tap arrives too late to apply: the card was reassigned to another SAG, was already picked
up, or was already completed. The app rejects it and adds a note to the card's timeline, for example
"Driver action rejected (Picked up): #14 is no longer assigned to SAG 2". The driver's page
shows the rejection too. These notes stay on the card for good, even after reassignment, so you can
see that the first crew tried to act on it. If a note names a card that no longer exists in the
event, the rejection goes to the activity log instead.

### Creating, regenerating and revoking

In **Admin → Resources**, the "Driver link" column has **Generate** (or **Regenerate**, which makes
the old link stop working) and **Revoke**. **QR / Print** opens a printable card with the QR code,
and **Print all driver cards** under the table prints one for every SAG with an active link. Hand
a SAG its code once per event; regenerate if a link was shared by mistake.

## 8. The volunteer map

Anyone with the volunteer link can see a read-only map of the course: routes with mile ticks,
markers (rest stops and so on), every resource's position with a stale flag, and a table of
trackers: identifier, which resource it belongs to, source, last heard and position age. It never
shows cards, bibs or phone numbers. By default only trackers assigned to a resource are listed; tick
"show all trackers" to see unassigned ones too, so a volunteer can check that a tracker is working.

On the Pi LAN it is at `/volunteer`. Through the VPS it is at `/map` and shows "data as of HH:MM:SS"
and a warning banner if the Pi has not synced for more than a minute. Admins print QR codes for both
(see [Links and QR printing](#12-links-and-qr-printing)).

## 9. Closing cards

A card that is finished, or ends without being serviced, goes to **Complete** with a **resolution**.
Drag it to Complete (or use the panel) and answer "How did this end?":

- **Completed**: the request was serviced.
- **Cancelled**: the rider no longer needs help.
- **Duplicate**: another card covers it.
- **No contact**: you could not reach the requester.

There is no separate cancelled column. A closed card shows its resolution, appears in the timeline and
log, and disappears from the board after the "hide Complete" time (it is only hidden, not deleted).
A SAG's seats are freed as soon as the card leaves Assigned and In Route.

## 10. The activity log and exports

The **Log** page is the event-wide ICS-214 style activity log. The app writes entries for card changes,
assignments, driver actions, portal events and so on; those show as "system" or with the operator's
callsign. New entries appear live.

- Add your own: type in "Manual log entry", optionally pick a related card and resource, and press
  **Add**. Use this for anything said on the net that is not a card (a road closure, a shift change).
- **Filter** by card, resource or operator.
- **Log CSV** downloads the log, **Cards CSV** downloads every card, and **Printable ICS-214** opens a
  print-friendly page (use the browser's Print, or save as PDF).

## 11. After the event: stats

**Stats** shows totals and open cards, cards by type and subtype, resolutions, the median and 90th
percentile time between stages, cards and riders transported per SAG, requests by route and mile
(bar charts), and requests per hour. Cards that skipped a stage (for example Requested straight to
Complete) are left out of that stage's timing only. An admin can archive the event in **Admin → Events**
when everything is done; archiving also removes remaining portal data from the VPS.

## 12. Links and QR printing

Admins find these in **Admin → Events**, in the **Links & QR codes** section (shown for the active
event):

- **SAG request portal**: QR codes and addresses for **Public (VPS)** (when configured) and
  **Pi (local Wi-Fi)** side by side, a "Public (VPS) portal open" checkbox with **Apply**,
  **Print bib-card inserts** (a sheet of QR codes to cut up: the public address when the VPS is set
  up, with the Pi address as a small extra line; otherwise the Pi address) and **Regenerate token**
  (one token serves both portals). Regenerating stops every QR already printed or handed out, so only
  do it if the link leaked.
- **Volunteer map**: QR codes and addresses for the internet (VPS) and LAN (Pi) versions, and
  **Print volunteer briefing sheet**.

Driver codes are in **Admin → Resources** (see [Driver links](#7-driver-links)). If the Pi has no portal
address configured, the section says "No public (VPS) portal: set REM_PORTAL_SYNC_URL on this Pi."
and shows only the Pi (local Wi-Fi) portal.

## 13. Demo and test mode

Use this for training or a demo with the portal, where many people share one public IP address and
would otherwise hit the per-IP request limit.

1. In **Admin → Events**, press **Edit** on the event and tick **Portal test mode (turns off portal
   rate limits; for demos)**, then **Save**.
2. The request and status pages of both portals (VPS and Pi) show a red "TEST MODE: rate limits
   off" banner.
3. Untick it when you are finished.

Test mode only turns off the per-IP rate limit. A repeat bib is still merged into the existing card
(use a different made-up bib per person), and the portal still refuses requests when it is closed or
the event is not active. It applies to that event only and needs no restart. For a full dry run with
moving vehicles use the simulator (`uv run rem simulate --event <id>`, see the README) on a throwaway
event.

## 14. When things go wrong

**No internet.** Everything an operator needs keeps working over the local network: sign-in,
the board, live updates between operators, new cards, chimes, the volunteer map at `/volunteer`, and
position reports from Direwolf. The portal light goes amber and then red and rider requests stop arriving,
but nothing is lost: the Pi catches up when the internet returns. If the map is gray, the tiles for
that area were not cached before going offline. Gray squares mean "no cached copy"; an admin can
pre-cache the area under **Admin → Tiles** while online (it needs a tile provider that allows it).
Address search is unavailable offline; route + mile, markers and other local search still work.

**A tracker looks stale.** A vehicle is shown as stale (dimmed, "Stale: no recent position" in its popup)
when no tracker has been heard from it for the event's stale limit (default 10 minutes, set in
**Admin → Events**). Open the vehicle's popup to see each of its trackers and when they were last
heard. Check that the tracker is on and the radio path is working; confirm by radio. Trackers
heard but not assigned to a vehicle appear under **Unassigned trackers** on the map and under
**Admin → Trackers** ("Show all trackers"); assign them to the right resource. The "most recent
position from any of a vehicle's trackers" is the one used.

**The Portal light is red or amber.**

- Hover it: it shows the last contact time and the last error.
- A recent error mentioning 401 means the shared secret differs between the Pi and the VPS. 503 means the
  VPS has no secret set. Ask an admin to check `REM_PORTAL_SYNC_SECRET` on the Pi and
  `PORTAL_SYNC_SECRET` on the VPS.
- Otherwise it is usually the Pi's internet (hotspot data, signal). Riders' status pages and the
  volunteer map copy go out of date but net control is unaffected. Tell people with a printed
  link to call net control if they need help.
- The light turns green again by itself when contact resumes. Nothing needs re-entering; submissions
  and driver taps made in the meantime arrive afterwards.

**Sound is not playing.** Click the page once (see Chimes) and check that **Sound on** is shown.

**Someone entered a card with the wrong place.** Open it, press **Edit**, and set the location again. The
timeline records "Location updated".
