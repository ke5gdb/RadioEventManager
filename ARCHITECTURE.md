# RadioEventManager — Architecture & Conventions

Read this file in full before starting any task in `TASKS.md`. It records decisions that are
already made. Do not re-open them inside a task; if a task seems to require violating one,
stop and report back instead.

See `REQUIREMENTS.md` for the original feature list.

---

## 1. Decisions (settled)

| Topic | Decision |
|---|---|
| Hosting | Main app runs on a Raspberry Pi (Pi 4/5, Raspberry Pi OS Bookworm, Python 3.11) at net control. An optional **field relay** app (package `portal/`) runs on a VPS and serves everything people in the field need over cell data: the public SAG request portal, the public volunteer map mirror, and the SAG driver view relay. |
| Connectivity | Assume a usually-available cell hotspot, but **every operator-facing feature must degrade gracefully offline**. No CDN assets — all JS/CSS vendored. |
| Pi ↔ VPS | **Pi pulls from VPS.** The Pi makes only outbound HTTPS calls (long-poll + pushes). The VPS never connects to the Pi. The Pi **pushes**: event config, card status for portal cards, a live map-state mirror (routes, markers, resources, trackers), and driver card feeds. The Pi **pulls**: portal submissions and driver actions. The Pi is the only source of truth; the VPS holds disposable copies plus queued inbound items. |
| Field reachability | Anything a person in the field uses over cell data (SAG portal, volunteer map, driver view) must work through the VPS relay. The Pi also serves the volunteer map and driver view locally for people on its LAN. The Pi serves the SAG portal locally too, side by side with the VPS one, always on while the event is active (it ignores `portal_open`, which controls only the VPS portal). These pages are built **once** as shared static pages in `rem_shared/static/`, served by both apps, and talk to the same JSON API shapes (schemas in `rem_shared`). |
| Volunteer map | A **public, read-only** diagnostic map for volunteers (SAG drivers, rovers, etc.). No login or token. It shows the course routes with mile ticks, markers (rest stops etc.), all resource positions with stale flags, and a tracker table: **identifier (SSID) → resource**, source, last heard, and position age. The table shows **only trackers assigned to a resource by default**, with a "show all trackers" toggle that adds heard-but-unassigned identifiers so a volunteer can check an unmapped tracker is working. (The same default applies to tracker lists in the admin UI. Newly heard unassigned trackers get no activity-log entry.) It shows **no participant data** (no cards, bibs, phones). Served at `/map` on the VPS and `/volunteer` on the Pi. The VPS copy shows "data as of HH:MM:SS" and a warning banner when the Pi hasn't synced in >60 s. |
| Driver view | Per-resource **driver link** (secret token in the URL, shown as a QR in admin, revocable) for SAG crews. Works on the Pi LAN and through the VPS relay. Taps ("Picked up", "Complete", add note) are queued on the VPS with a client-generated action id and pulled by the Pi; the Pi applies them idempotently and rejects stale ones (e.g. card already reassigned) with a timeline note. |
| Participant data | **No roster import, ever, unless re-decided.** Collect only what a request needs (bib, callback phone, location, request type, party size, free text). The VPS keeps portal submissions and driver card feeds only as long as needed: purge card details from the VPS 24 h after the card completes, and everything when the event is archived. |
| Users | Multiple concurrent operators. Per-user login (callsign + password). Live sync over WebSockets. Roles: `admin`, `operator`. (SAG crews use per-resource driver links, not accounts.) |
| Stack | Python 3.11+, FastAPI, Uvicorn, SQLAlchemy 2.0 (typed ORM) + Alembic, SQLite (WAL mode), Pydantic v2. Dependency management with `uv`. |
| Frontend | **No build step.** Static HTML + ES modules served by FastAPI. Vendored libs in `rem/web/static/vendor/`: Leaflet 1.9.4, SortableJS 1.15.x, Alpine.js 3.14.x. |
| Events | Multiple events stored; exactly one may be `active`. Everything (routes, resources, cards, markers, log) is scoped by `event_id`. |
| Board | One board, all card types share the same four columns: **Requested → Assigned → In Route → Complete**. Card types (SAG, supply, traffic, other) differ only in fields (§4 "Card types"). Filterable by type. Any card can be snoozed (§4 "Snooze"). |
| Card closure | Cards that end without being serviced still go to **Complete**, with a `resolution` field: `completed` \| `cancelled` \| `duplicate` \| `no_contact`. (No extra column.) |
| History | Per-card timeline (every change, timestamped, with operator callsign) **and** an event-wide ICS-214-style activity log, exportable. Post-event stats. |
| Resources | Typed: `sag`, `rest_stop`, `net_control`, `sweep`, `medical`, `lead`, `chase`, `other`. Each resource may have many trackers; **most recent position packet across its trackers wins**. |
| SAG capacity | SAG resources have `seats_total` (riders they can carry). The driver reports one number, **the lower of people seats and bike capacity**, so there is no separate bike count. Ride cards have `party_size` (default 1). Seats used = sum of `party_size` over the resource's cards in `assigned`/`in_route`. Wherever a SAG appears (board assign picker, resource list, map popup, driver view), show "**2/4 seats**" and the list of its assigned cards. Assigning past capacity is **allowed with a visible warning** (operators know the vehicle better than the app). |
| Position ingest | Pluggable sources. Build: Direwolf KISS-TCP, APRS-IS, generic HTTP JSON push. Later: Project Horus `PAYLOAD_SUMMARY` UDP listener. |
| Map | Leaflet + OSM-style raster tiles through a **caching tile proxy on the Pi** with a "pre-cache event area" action. Tile URL is configurable (see §6 note on tile policy). |
| Search | Nominatim (proxied + cached, policy-compliant) when online; always-available local search over markers, resources, cards, and route mile markers. |
| Location entry | Operators can set a card location by: route + mile marker, map click, address/intersection search, or picking an existing marker. |
| Multi-route | Events have multiple routes that **overlap and contain out-and-back sections**. A mile marker is always `(route, mile)`. Reverse lookup (point → mile) returns **a list of candidates**, never a single guess. |
| Alerts | Audible chime on new card (always for portal-originated cards); aging-card highlighting with configurable thresholds; stale-tracker dimming; medical requests visually distinct and sorted to top. |
| SAG crew | Net control assigns. An **optional mobile driver view** (see "Driver view") lets a SAG crew see their assigned cards and tap "Picked up" / "Complete". |
| Portal abuse | Per-event portal token in URL (printed as QR); portal only accepts submissions while the event is active and the portal is open; rate limiting per IP and per bib; callback phone number required. |
| Portal feedback | After submitting, requester gets a **live status page** (polls every ~15 s). While the card is `assigned`, the page shows a map with the requester's location and the **assigned SAG's live position**. Position is hidden once the card is `in_route` or `complete`. **No ETA, ever.** Don't build ETA or arrival-time estimates anywhere in the app. |
| Units | Per-event setting, default miles. Store all distances internally in **meters**. |

---

## 2. Repository layout

```
RadioEventManager/
  pyproject.toml            # single project, two entry points
  alembic.ini
  rem/                      # main (Pi) application package
    __init__.py
    app.py                  # create_app() factory
    config.py               # pydantic-settings; env prefix REM_
    db.py                   # engine, session dependency, WAL pragma
    models.py               # SQLAlchemy models (split into models/ if > ~600 lines)
    schemas.py              # Pydantic request/response models
    auth.py                 # password hashing, session cookies, role deps
    realtime.py             # in-process pub/sub + WebSocket endpoint
    api/                    # one router module per resource: events.py, cards.py, ...
    services/               # business logic, no FastAPI imports
      geometry.py           # route math (pure, heavily tested)
      cards.py
      resources.py
      log.py
    ingest/
      base.py               # PositionReport dataclass + IngestSource ABC
      dispatcher.py
      aprs_parse.py
      kiss_tcp.py
      aprs_is.py
      http_push.py
      horus_udp.py
    tiles.py                # caching tile proxy + precache job
    geocode.py              # Nominatim proxy + local search
    sync/
      client.py             # Pi-side portal sync loop
    cli.py                  # `rem` CLI: init-db, create-user, run, simulate
    web/
      static/
        vendor/             # leaflet, sortable, alpine (vendored, versioned filenames)
        css/
        js/
          api.js            # fetch wrapper
          ws.js             # websocket client with reconnect + resync
          ...
        sounds/
      templates/            # only if server-side templates are needed (Jinja2)
  portal/                   # VPS field-relay app (SAG portal, volunteer map mirror, driver relay).
    app.py                  # Imports nothing from rem/; may import rem_shared.
    ...
  rem_shared/               # tiny package shared by both apps
    enums.py
    sync.py                 # Pi<->VPS sync protocol schemas
    public.py               # schemas for public map-state + driver-view JSON APIs
    static/                 # pages/modules served by BOTH apps at /shared/...
      js/maplayers.js       # route, mile-tick, marker, resource layer rendering (used by T17 too)
      volunteer/            # volunteer map page
      driver/               # driver view page
      vendor/               # leaflet etc. (single vendored copy; rem/web/static/vendor may symlink or reuse)
  migrations/               # alembic
  tests/
    fixtures/gpx/           # copies of reference GPX files used in tests
  scripts/
  deploy/
  reference info/           # user-supplied reference data (read-only; do not modify)
```

---

## 3. Coding conventions

- Python: type hints everywhere, `ruff` for lint+format (line length 100), `pytest` + `pytest-asyncio`
  + `httpx.AsyncClient` for API tests. Every task ships tests for its backend logic.
- Business logic lives in `rem/services/` and must be testable without HTTP.
- All timestamps stored as UTC `datetime` (timezone-aware); API returns ISO-8601 with `Z`.
  The UI displays local time. Event has a `timezone` field (IANA name).
- Distances stored in meters; convert at the API/UI edge using the event's `units`.
- API prefix: `/api/...`. JSON only. Errors: FastAPI `HTTPException` with `{"detail": "..."}`.
- Every mutating service call that changes a card, resource, marker, or position must:
  1. write a `card_events` row (for card changes) and/or an `activity_log` row, and
  2. publish a realtime message via `rem.realtime.publish(...)` **after commit**.
  Every `activity_log` row is also published live as `log.append`, through the one helper in
  `rem/services/log.py` (OPEN_QUESTIONS Q5; built in T25).
- Frontend: plain ES modules, Alpine.js for reactivity, no TypeScript, no bundler. Keep each page's
  JS in its own module under `static/js/`. Must work in current Chrome/Firefox/Safari and on a
  phone for the driver view and portal.
- Never add a runtime dependency on a CDN or external network resource for the Pi app.
- Don't modify `reference info/`.

---

## 4. Data model (initial — tasks may add columns, not remove)

```
events          id, name, date, timezone, status(draft|active|archived), units(mi|km),
                portal_token, portal_open(bool), net_control_phone, settings_json
                  settings: stale_tracker_min, aging_requested_min, aging_assigned_min, ...
routes          id, event_id, name, color, geometry_json (list of [lat,lon]),
                cum_dist_m_json (list of float, same length), length_m, source_filename
users           id, callsign(unique, upper), display_name, password_hash, role, active
resources       id, event_id, name, type, label, phone, status(available|busy|out_of_service),
                seats_total (int, nullable; required for type=sag; = min(people seats, bike capacity)),
                driver_token (nullable, url-safe secret for the driver link; regenerate = revoke),
                last_lat, last_lon, last_alt_m, last_course, last_speed, last_seen_at, last_tracker_id
trackers        id, event_id, resource_id (nullable = unassigned), source_kind(aprs|horus|http),
                identifier (e.g. "W1XYZ-3"), last_seen_at, last_lat, last_lon
positions       id, event_id, tracker_id, resource_id(nullable), lat, lon, alt_m, course, speed_mps,
                reported_at, received_at, source_name, raw
markers         id, event_id, kind(rest_stop|water|medical|hazard|issue|other), name, lat, lon,
                notes, created_by
cards           id, event_id, number (per-event sequence, shown as "#14"), type(sag|supply|traffic|other),
                subtype (e.g. ride.mechanical, assist.tube), status(requested|assigned|in_route|complete),
                resolution (nullable), is_medical(bool), priority(int), bib, party_size(int, default 1),
                requester_name,
                callback_phone, source(radio|phone|portal|map|other), description,
                lat, lon, route_id, route_mile_m, marker_id, location_text,
                assigned_resource_id, created_by, created_at, assigned_at, in_route_at,
                completed_at, status_changed_at, updated_at, portal_submission_id,
                recipient, precedence(routine|priority|emergency, traffic only),
                requester_resource_id, requester_marker_id, snoozed_until, snoozed_by
                  assigned_at/in_route_at/completed_at: set on the FIRST entry to that status,
                  never overwritten; null if the card skipped that status (see OPEN_QUESTIONS Q4).
                  status_changed_at: time of the latest status change (creation counts); board aging.
                  Per-type meaning of the columns: see "Card types" below.
                  snoozed_until (UTC) / snoozed_by: set while snoozed; see "Snooze" below.
card_events     id, card_id, at, user_id(nullable for system/portal), kind
                (created|status|assigned|unassigned|note|edited|located|
                 snoozed|unsnoozed|snooze_expired), data_json
activity_log    id, event_id, at, user_id(nullable), text, card_id(nullable), resource_id(nullable),
                auto(bool)          -- ICS-214 style
portal_links    id, event_id, remote_submission_id(unique), status_token, card_id, last_pushed_status
driver_actions  id, action_id(unique, client-generated uuid), resource_id, card_id, kind
                (picked_up|complete|note), payload_json, received_at, applied(bool), reject_reason
sync_state      key, value          -- cursors, last successful contact times
```

### Public JSON API shapes (`rem_shared/public.py`, implemented by BOTH apps)
- `GET /api/public/map-state`: `{as_of, event:{name, units, timezone}, routes:[...simplified],
  markers:[...], resources:[{id, name, type, label, lat, lon, last_seen_at, stale, seats_total,
  seats_used}], trackers:[{identifier, source_kind, resource_name|null, last_seen_at, lat, lon}]}`.
  This must never include card, bib, or phone data. Has a test asserting that.
- `GET /api/driver/{driver_token}`: the resource, seats, and assigned open cards (bib, subtype, party_size,
  callback_phone, location, notes; for traffic/supply cards also recipient, requester_name,
  precedence; bib is null on those).
- `POST /api/driver/{driver_token}/actions`: `{action_id, card_id, kind, note?}`.

### Card types (user decision; all types share the four board columns)
| Type | Fields (UI label → column) |
|---|---|
| **SAG** | Subtype, Bib, Party size, Callback phone, Location, Description |
| **Traffic** (radio message traffic, queued while the recipient is unavailable) | To → `recipient`, From → `requester_name`, **Message** (required) → `description`, Precedence → `precedence` (Routine default, Priority, Emergency, as on a radiogram), Location optional |
| **Supply** | Requester → `requester_name` (free text, or picked from the event's rest-stop resources/markers → `requester_resource_id` / `requester_marker_id`; picking one fills the card location from it, which stays editable), **Item & qty** (required) → `description`, Location, optional Callback phone |
| **Other** | Description, Location, optional Callback phone |

- `subtype`, `bib`, `party_size` (≠ 1) are SAG-only; `recipient`, `precedence` traffic-only;
  `requester_resource_id`/`requester_marker_id` supply-only. Sending one on another type is a 422.
  `requester_name` (traffic/supply) and `callback_phone` (SAG/supply/other) are dropped on the
  types that don't show them. Changing a card's type clears every field that doesn't apply to the
  new type. "Required" fields are enforced by the card modal; the API accepts them empty so
  existing rows and older clients keep working.
- The requester link is separate from `marker_id` (where the card *is*): editing the location must
  not change who asked. A newly picked requester sets `requester_name` and, unless the same request
  sends a location, the location (marker → that marker; resource → its last position).
- Sorting within a column: **awake before snoozed**, then medical **or Emergency traffic** (red
  border + badge), then Priority traffic, then `priority`, then age (`services/cards.urgency_rank`,
  `consts.js compareCards`).

### Snooze (every card type)
- An operator snoozes a card for 5/10/15/30 min or a custom time (≤ 24 h):
  `POST /api/cards/{id}/snooze {minutes | until}`, `POST /api/cards/{id}/unsnooze`.
  `snoozed_until` (UTC) and `snoozed_by` are stored. Status doesn't change.
- While snoozed the card stays in its column, dimmed and sorted to the bottom with a countdown, and
  doesn't age-highlight. Medical/Emergency badges still show.
- At expiry a scheduler in the app lifespan (`rem/snooze.py`, ~1 s) clears it and publishes
  `card.upsert` plus a `card.timeline` entry of kind `snooze_expired`, so it works with no browser
  open. Every board chimes once and flashes the card on that entry.
- Snooze, unsnooze and expiry each write a timeline entry and an activity-log row. Any status change
  clears the snooze (noted in the status entry and log line).

### Card subtypes (from REQUIREMENTS.md)
`ride.mechanical`, `ride.tapping_out`, `ride.medical`, `ride.other`,
`assist.air`, `assist.tube`, `assist.tools`, `assist.other`.
Subtypes apply **only to `type = sag` cards**; any other type with a subtype is rejected (422), and
changing a card's type away from `sag` clears its subtype (and bib and party size; see "Card
types"). Every card type has a free-form `description` (labelled Message on traffic and Item & qty
on supply), plus timestamped notes on its timeline.
Any `ride.medical` card sets `is_medical = true`.
`party_size` counts toward seats only for `ride.*` subtypes (an `assist.*` card occupies no seat).
The portal only ever creates SAG cards.

`ResourceOut` always includes computed `seats_used` and `assigned_card_ids` so every UI can show
capacity without extra queries. Any card change that alters a resource's seat usage must also
publish `resource.upsert` for that resource.

---

## 5. Realtime protocol

WebSocket at `/ws` (session cookie auth). Server → client messages:

```json
{"type": "card.upsert",     "event_id": 1, "data": { ...CardOut }}
{"type": "card.timeline",   "event_id": 1, "data": { "card_id": 5, "entry": {...} }}
{"type": "resource.upsert", "event_id": 1, "data": { ...ResourceOut }}
{"type": "tracker.upsert",  "event_id": 1, "data": { ...TrackerOut }}
{"type": "marker.upsert" | "marker.delete", ...}
{"type": "route.upsert" | "route.delete", ...}
{"type": "log.append", ...}
{"type": "event.updated", ...}
{"type": "hello", "data": {"server_time": "..."}}
```

Clients do **not** send mutations over the socket — they use REST. On (re)connect the client
re-fetches full state via REST, then applies socket messages. Position updates are coalesced
server-side to at most 1 `resource.upsert` per resource per second.

---

## 6. External services etiquette

- **Nominatim**: max 1 request/second, identifying User-Agent (`RadioEventManager/<version>`
  plus a configurable contact URL — never hardcode personal info), cache results in SQLite.
- **OSM tiles**: `tile.openstreetmap.org` **forbids bulk pre-downloading**. The tile source URL
  must be configurable (`REM_TILE_URL`), the pre-cache feature must be disabled when the
  configured source is tile.openstreetmap.org, and docs must point users at a provider whose
  terms allow offline caching (or a self-generated MBTiles). Normal on-demand browsing
  through the cache proxy is fine.
- **APRS-IS**: receive-only login (passcode `-1`) unless the user configures one; use a
  server-side filter (`b/` callsign list and/or `r/lat/lon/km`).
