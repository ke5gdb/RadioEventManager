# RadioEventManager — Task Breakdown

Each task below is written to be handed to a single agent on its own.

## Instructions for every agent

1. Read `ARCHITECTURE.md` in full first. Its decisions are final; don't change them.
2. Do **only** your task's scope. If you need something from a task that hasn't landed yet,
   write a minimal stub, mark it `# TODO(Txx)`, and say so in your report.
3. Ship tests for all backend logic (`uv run pytest` must pass) and keep `uv run ruff check` clean.
4. Finish with a short report covering files changed, anything stubbed, deviations, and open questions.

**Model column:** `S` = needs a stronger model (tricky logic, concurrency, protocol design).
`H` = fine for a small or cheap model (CRUD, UI wiring, docs).

## Dependency overview

| Task | Depends on | | Task | Depends on |
|---|---|---|---|---|
| T01 skeleton | none | | T16 board UI | T15 (T20 optional) |
| T02 models | T01 | | T17 map UI | T07, T08, T04 |
| T03 auth | T02 | | T18 context menu/markers | T17, T15 |
| T04 realtime | T03 | | T19 tiles | T01 |
| T05 events | T03 | | T20 search | T07, T18 |
| T06 geometry | T02 | | T21 portal app | T02 |
| T07 routes API | T05, T06 | | T22 sync | T21, T15 |
| T08 resources | T05 | | T23 portal QR | T22, T27 |
| T09 ingest core | T08, T04 | | T24 driver view | T15, T08 |
| T10 KISS/APRS | T09 | | T25 log/export | T15 |
| T11 APRS-IS | T10 | | T26 stats | T15 |
| T12 HTTP push | T09 | | T27 admin UI | T03, T05, T07, T08, T09 |
| T13 Horus UDP | T09 | | T28 Pi deploy | Phases 0–3 |
| T14 simulator | T09, T06 | | T29 VPS deploy | T21, T22 |
| T15 cards API | T04, T07, T08 | | T30 docs | all |
| T31 volunteer map | T17, T09 | | T32 map mirror | T31, T22 |
| T33 driver relay | T24, T22 | | | |

---

## Phase 0: Foundation

### T01: Project skeleton · H
**Depends on:** none
- Create the layout from ARCHITECTURE §2: `pyproject.toml` (uv, Python ≥3.11) with deps fastapi,
  uvicorn[standard], sqlalchemy>=2, alembic, pydantic>=2, pydantic-settings, httpx, gpxpy, aprslib,
  argon2-cffi, itsdangerous, jinja2, and dev deps pytest, pytest-asyncio, ruff.
- `rem/app.py` with `create_app()`, which mounts `/static` and serves `index.html` at `/`.
- `rem/config.py` (pydantic-settings, `REM_` prefix): `DATABASE_URL` (default `sqlite:///./data/rem.db`),
  `SECRET_KEY`, `TILE_URL`, `TILE_CACHE_DIR`, `NOMINATIM_URL`, `CONTACT_URL`, `PORTAL_SYNC_URL`,
  `PORTAL_SYNC_SECRET`.
- `rem/cli.py` with a `rem run` command (uvicorn). Stubs for `init-db` and `create-user`.
- Vendor Leaflet 1.9.4, SortableJS 1.15.x, and Alpine.js 3.14.x into `rem_shared/static/vendor/`
  (download them once and commit them with version numbers in the filenames). Write `vendor/README.md` listing versions and licenses.
  Mount `rem_shared/static` at `/shared` in the Pi app (the VPS app does the same in T21).
- Copy `reference info/turkey roll gpx/*.gpx` to `tests/fixtures/gpx/`.
- `GET /api/health` returns `{"ok": true, "version": ...}` and has a test.

**Done when:** `uv run rem run` serves a placeholder page that loads Leaflet with no network access, and the health test passes.

### T02: Database models & migrations · H
**Depends on:** T01
- Implement every table in ARCHITECTURE §4 with SQLAlchemy 2.0 typed models, including the
  SAG `seats_total` and card `party_size` columns.
- `rem/db.py`: engine with SQLite `PRAGMA journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=5000`,
  and a session dependency.
- Set up Alembic with an initial migration. Make `rem init-db` run migrations.
- Card `number` is a per-event sequence. Assign it in a service helper that is safe against concurrent inserts (SQLite: do it inside the write transaction).
- Write enums for statuses, types, subtypes, and roles in `rem_shared/enums.py` (the portal reuses them).
- Tests: create an event, a route, a resource, and a card; check that card numbers increment per event.

### T03: Auth & users · H
**Depends on:** T02
- argon2 password hashing, and a signed session cookie (itsdangerous) holding user_id. HttpOnly, SameSite=Lax.
- `POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/auth/me`.
- Dependencies `require_user`, `require_role("admin")`, and so on. Store callsigns uppercased.
- `rem create-user --callsign X --role admin` prompts for a password.
- Admin-only user CRUD: `GET/POST/PATCH /api/users`. Users are deactivated, never deleted.
- A login page at `/login` (plain HTML + small JS).
- Tests: login success and failure, role enforcement, deactivated user rejected.

### T04: Realtime bus & WebSocket · S
**Depends on:** T03
- `rem/realtime.py`: an in-process async pub/sub. `publish(msg)` is callable from sync service code after commit (use `anyio.from_thread` or a thread-safe queue into the loop).
- `/ws` endpoint that authenticates with the session cookie, sends `hello`, then fans out
  messages filtered to the active event.
- Coalesce `resource.upsert` to at most one per resource per second.
- `static/js/ws.js`: connects, reconnects with exponential backoff (max 10 s), calls an
  `onResync()` callback after every (re)connect, and dispatches messages to subscribers by `type`.
- Tests: two clients both receive a published message, and an unauthenticated socket is rejected.

---

## Phase 1: Events, routes, resources

### T05: Events API · H
**Depends on:** T03
- CRUD `/api/events` (admin). `POST /api/events/{id}/activate` makes it the only active event and archives none automatically.
  `POST /api/events/{id}/archive`.
- `GET /api/events/active`. Settings JSON holds defaults for stale_tracker_min (10),
  aging_requested_min (10), aging_assigned_min (30), units (mi), and timezone.
- Generate `portal_token` on creation (url-safe, 16+ chars) with a regenerate endpoint.
- Publish `event.updated`.

### T06: Route geometry service · S (the key piece of logic, must be well tested)
**Depends on:** T02
Pure module `rem/services/geometry.py`, with no DB or HTTP code.
- `load_gpx(bytes) -> list[ParsedRoute]` (name, points[(lat,lon)]). Handle `<trk>` with multiple
  `<trkseg>` (concatenate) and `<rte>`. Warn when a file has several tracks; return each one.
- `cumulative_distances(points) -> list[float]` in meters (haversine).
- `point_at(route, distance_m) -> (lat, lon)`, interpolating between vertices. Clamp to the ends.
- `locate(routes, lat, lon, max_offset_m=150) -> list[Candidate]`, where Candidate is
  `(route_id, distance_m, offset_m)`. **Must return every pass of every route** within
  `max_offset_m`, not only the nearest one. The reference routes overlap heavily (route "32" lies entirely on
  "ROUTE 44") and contain out-and-back sections where the same road is passed twice at different
  mileages. Project onto segments (not just vertices), then collapse projections from
  adjacent segments of the same pass (within ~200 m of mileage) into a single candidate. Sort by offset, then route.
- `parse_mile_query("44 12.5")`, `("ROUTE 44 mi 12.5")`, `("12.5")` returns `(route_hint|None, distance_m)`, given
  the event units.
- Tests using `tests/fixtures/gpx`: lengths are about 31.6, 34.5, 62.0, 7.4, and 43.6 mi (±0.2). A point on the
  shared start returns candidates for all 5 routes. A point on the 32's out-and-back returns two
  candidates for route 32. `point_at` → `locate` round-trip lands within 1 m.

### T07: Routes API · H
**Depends on:** T05, T06
- `POST /api/events/{id}/routes` (multipart GPX upload, can hold several files) creates routes and auto-assigns
  distinct colors from a fixed palette.
- `GET` list (geometry included), `PATCH` (name, color, visible), `DELETE`.
- `GET /api/geo/locate?lat=&lon=` returns candidates with route names and mile values in event units.
- `GET /api/geo/point?route_id=&mile=` returns lat/lon.
- Publish `route.upsert` and `route.delete`.

### T08: Resources & trackers API · H
**Depends on:** T05
- CRUD `/api/resources`: type, name, label, phone, status, and `seats_total` (required when
  type = `sag`; the help text says "lower of people seats and bike capacity").
- `POST /api/resources/{id}/driver-link` generates or regenerates `driver_token` (regenerating revokes the old link).
  `DELETE` revokes it. Only admins and operators.
- `ResourceOut` includes the computed `seats_used` and `assigned_card_ids` (see ARCHITECTURE §4).
- Trackers: `POST /api/resources/{id}/trackers` with `{source_kind, identifier}`. Also list,
  and reassign or unassign. Uppercase identifiers. One identifier belongs to at most one resource per event.
- `GET /api/trackers?unassigned=true` lists trackers heard but not yet mapped to a resource
  (the dispatcher creates them in T09).
- Publish `resource.upsert` and `tracker.upsert`.

---

## Phase 2: Position ingest

### T09: Ingest framework & dispatcher · S
**Depends on:** T08, T04
- `rem/ingest/base.py`: a `PositionReport` dataclass (source_kind, identifier, lat, lon, alt_m, course,
  speed_mps, reported_at, raw, source_name) and an `IngestSource` ABC with `async run(emit)` and `name`.
- Dispatcher: look up the tracker by (event, source_kind, identifier) and **auto-create an unassigned tracker if it is unknown**.
  Insert a `positions` row and update the tracker's last fields. If the tracker has a resource and
  `reported_at` is newer than `resource.last_seen_at`, update the resource's last position
  (**the latest packet wins across trackers**). Publish the result.
- A source supervisor started at app lifespan: it runs configured sources, restarts crashed ones with
  backoff, and exposes `GET /api/ingest/status` (per-source state, last packet time, packet count).
- Source configuration is stored in the DB table `ingest_sources(id, kind, enabled, config_json)` with admin CRUD
  `/api/ingest/sources`. Changes restart the affected source.
- Tests: two trackers on one resource with out-of-order timestamps leave the resource showing the newest one.
  An unknown callsign creates an unassigned tracker.

### T10: APRS parsing + Direwolf KISS TCP source · S
**Depends on:** T09
- `aprs_parse.py`: AX.25 UI frame decode (from KISS payload) to a TNC2 string, then `aprslib.parse`,
  then `PositionReport`. Handle uncompressed, compressed, and Mic-E positions. Ignore non-position packets
  but count them. Identifier = source callsign with SSID (`W1XYZ-3`; SSID 0 is written without a suffix).
- `kiss_tcp.py`: connect to host:port (default 127.0.0.1:8001), handle KISS FEND/FESC framing, and reconnect
  with backoff.
- Tests use recorded raw KISS frames for each position format, plus a framing test with escaped bytes.

### T11: APRS-IS source · H
**Depends on:** T10 (reuses the parser)
- Connect to the configured server (default `rotate.aprs2.net:14580`) with the login
  `user CALL pass -1 vers RadioEventManager <ver> filter ...`.
- Build the filter from the event's assigned APRS trackers (`b/CALL1/CALL2...`) plus an optional
  `r/lat/lon/km` from the route bounding box. Rebuild and resend the filter when trackers change.
- Handle keepalive comment lines and reconnect.
- If both KISS and APRS-IS hear the same packet, the dispatcher keeps it idempotent. Dedupe on
  (identifier, reported_at, lat, lon) within 60 s. (Already built in T09's dispatcher.)
- The `r/` filter will create many unassigned trackers; that's accepted (see `OPEN_QUESTIONS.md` Q1, resolved).
  Keep auto-creating them. The dispatcher writes no log entry for them, and the UIs hide them by default.

### T12: HTTP JSON push source · H
**Depends on:** T09
- `POST /api/ingest/position`, authenticated with an `X-API-Key` header matched against keys stored in the source config.
- Body `{identifier, lat, lon, alt_m?, course?, speed_mps?, timestamp?}` or an array of them.
- Also accept the OwnTracks HTTP payload format (`_type: "location"`), using `tid` or the topic as the identifier.
- `source_kind = "http"`.

### T13: Project Horus PAYLOAD_SUMMARY UDP listener · H (lower priority)
**Depends on:** T09
- Listen on UDP (default port 55672, broadcast-capable, `SO_REUSEADDR`). Parse JSON datagrams where
  `type == "PAYLOAD_SUMMARY"`, mapping `callsign`, `latitude`, `longitude`, `altitude`, `speed` (km/h → m/s),
  `heading`, and `time` to `PositionReport` with `source_kind = "horus"`.
- **Check the field names against the current horusdemodlib / horus-gui source before coding**, and cite what you
  checked in your report. Ignore other message types.
- Test with sample datagrams.

### T14: Simulator / demo data · H
**Depends on:** T09, T06 (T21 for the portal piece, optional)
- `rem simulate --event ID` creates demo resources (4 SAGs with 2 trackers each and 3–4 seats,
  a sweep, a lead), imports the Turkey Roll routes, and moves the trackers along random routes at 15–25 mph,
  emitting through an in-memory `IngestSource`.
- Optionally injects a random SAG/assist card every N minutes.
- This is the main way to check UI tasks. Document it in the README.

---

## Phase 3: Action-item board

### T15: Cards service & API · S
**Depends on:** T04, T07, T08
- `services/cards.py`: create, update fields, move status, assign/unassign a resource, add a note, and set location.
  - The transitions allowed are any forward move, plus a backward move one step (for mistakes). Moving to `complete`
    requires a `resolution`.
  - Set `assigned_at`, `in_route_at`, and `completed_at` on the first entry to each status. Assigning a resource
    while the card is `requested` moves it to `assigned`.
  - Seats: `ride.*` cards' `party_size` counts against the assigned SAG's `seats_total`. Over capacity
    is **allowed** but the response includes `warnings: ["SAG 3 over capacity: 5/4 seats"]`.
  - Setting a location from any input fills lat/lon **and** `route_id`/`route_mile_m` when there is
    exactly one candidate. When there are several, keep lat/lon and return the candidates so the UI can ask.
  - `ride.medical` sets `is_medical`. Every change writes `card_events` + `activity_log` entries
    (e.g. "#14 assigned to SAG 3 by KE5ABC") and publishes `card.upsert`, plus `resource.upsert`
    for any resource whose seat usage changed.
- REST: `GET/POST /api/cards`, `PATCH /api/cards/{id}`, `POST /api/cards/{id}/status`,
  `POST /api/cards/{id}/assign`, `POST /api/cards/{id}/notes`, `GET /api/cards/{id}/timeline`.
- Tests: the full lifecycle, timestamps, seat math including over-capacity, timeline entries, and
  publish calls.

### T16: Board UI · H
**Depends on:** T15 (T19 for location search; stub it until then)
- `static/board.html` + `js/board.js`: four columns, drag-and-drop with SortableJS (a drop calls the status
  API, and dropping on Complete opens a resolution picker), and live updates via `ws.js`.
- The card face shows `#number`, type/subtype icon, bib, a short description, location (route + mile, or text),
  the assigned resource, and the age since the last status change.
- **Medical** cards get a red border and badge and sort to the top of each column. Then sort by priority, then age.
- **Aging:** cards change color when they stay in Requested or Assigned longer than the event thresholds.
- **Chime:** play a sound on every new card from another user or from the portal (portal gets a distinct sound),
  with a mute toggle. The browser needs one user click to unlock audio, so show a "click to enable sound" banner.
- The create/edit modal has type, subtype (**shown only for SAG cards**), bib, **party size** (shown for ride
  subtypes), phone, source, description (free text, on every card type), priority, and a location picker with four tabs: Route+mile (route dropdown + mile), Pick on map
  (a small Leaflet map), Search (T19), and Marker (dropdown). When the API returns several route
  candidates, show a "Which pass?" chooser.
- **Assign picker:** lists resources with type, status, last-seen age, and **"seats used/total"** for SAGs,
  with the cards already assigned to each listed under it. Over-capacity SAGs show a warning.
  Show any API `warnings` as a toast.
- A side panel shows the card timeline and an add-note box.
- Filter chips by type, plus a "hide Complete older than N min" toggle.

### T17: Map UI · H
**Depends on:** T07, T08, T04 (T18 for tiles; use direct tiles until then)
- **Put the reusable rendering in `rem_shared/static/js/maplayers.js`:** route polylines, mile ticks,
  markers, resource icons, and stale styling, taking plain data in the ARCHITECTURE "Public JSON API" shapes.
  The volunteer map (T31) reuses it on both the Pi and the VPS. The operator map adds its interactive features on top.
- `static/map.html` + `js/map.js`: Leaflet map; route polylines in route colors with a layer toggle per route;
  mile ticks every 1 mi (5 mi at low zoom) that show route name + mile on hover.
- Resource markers with an icon per type and a label (`SAG 3`). The popup shows trackers, last-seen time,
  source, speed, **seats used/total and assigned cards** for SAGs, and the nearest route + mile
  candidates.
- **Stale:** markers dim and get a "stale" badge after `stale_tracker_min`.
- Optional breadcrumb trail: last 30 minutes, toggled per resource.
- Open cards are drawn as pins (medical pins in red). Clicking one opens the card panel.
- An "Unassigned trackers" panel lists heard but unmapped identifiers, with an "assign to resource" action.
- A combined operations view (`/ops`) shows the map and board side by side with a draggable splitter. This is
  the default net control screen. The board and map pages stay usable on their own.

### T18: Map context menu & markers · H
**Depends on:** T17, T15
- Markers API: CRUD `/api/markers` (kind, name, lat, lon, notes), with publish and activity-log entries.
- Right-click (long-press on touch) menu with: **Add marker here…**, **Create action item here…**
  (opens the T16 card modal with location prefilled and route candidates resolved), **Copy coordinates**,
  **What mile is this?** (shows the candidates).
- Marker icons per kind. Drag to move (with confirmation), edit and delete from the popup.

### T19: Tile proxy & pre-cache · S
**Depends on:** T01
- `GET /tiles/{z}/{x}/{y}.png` serves from the disk cache (`TILE_CACHE_DIR/z/x/y.png`). On a miss it fetches
  the configured `TILE_URL` with a proper User-Agent, stores the tile, and returns it. When offline with no cache, return a
  gray placeholder tile instead of an error.
- `POST /api/tiles/precache` with `{event_id, min_zoom: 10, max_zoom: 16, buffer_km: 2}` computes the tiles
  covering route bounding boxes plus the buffer and runs a background job (rate-limited, resumable). `GET` the job status for a
  progress bar in the admin UI. Show the estimated tile count and disk size before starting.
- **Refuse to pre-cache when TILE_URL points at tile.openstreetmap.org** (ARCHITECTURE §6) with a clear message.
- Set cache-control headers. Add a cache size report and a purge endpoint.

### T20: Search / geocoding · H
**Depends on:** T07, T18
- `GET /api/search?q=` returns merged results of these kinds:
  - **mile:** `parse_mile_query` matches give one result per route (or only the hinted route).
  - **marker / resource / card:** local substring matches (card by `#14` or bib).
  - **place:** Nominatim, proxied through `rem/geocode.py` with a 1 req/s limit, a SQLite cache, a `viewbox` biased
    to the event bounding box, and a 3 s timeout. Skip silently when offline and include `"online": false`.
  - Intersections: try `"A & B, city"`, and if that fails, the Nominatim structured query. Document the limitations.
- Map search box with typeahead. Choosing a result pans to it and drops a temporary pin with a
  "create action item here" button. The card modal Search tab reuses the same component.

---

## Phase 4: Public SAG portal (VPS)

### T21: Field relay app + SAG request portal · S
**Depends on:** T02 (enums in `rem_shared`)
Separate FastAPI app in `portal/` with its own SQLite database. It must run on a small VPS **without** the `rem` package.
It mounts `rem_shared/static` at `/shared`. This task builds the app skeleton and the SAG request portal.
T32 and T33 add the volunteer map mirror and the driver relay to the same app.
- `GET /e/{portal_token}` shows a mobile-first form. If the token is unknown or the portal is closed, show a friendly
  "portal not open, call net control at {phone}" page.
- Fields: bib (required), callback phone (required, validated loosely), nature of request (the
  two-level choices from REQUIREMENTS.md), **number of riders needing a ride** (shown for ride requests,
  default 1), optional free-text, and an optional route picker ("Which route are you riding?",
  from synced route names, which helps resolve mileage).
- Location: browser geolocation plus a small Leaflet map with a draggable pin, so the requester confirms the spot. Online OSM
  tiles are fine on the VPS. If geolocation is denied, fall back to "tap the map" plus a free-text location.
- Rate limiting: max 3 submissions per IP per 10 min, and one *open* request per bib (a repeat
  submission is added as a note to the existing request, and the requester sees its status page).
- After submission, redirect to `/s/{status_token}`, a status page that polls every 15 s and shows
  Received → SAG assigned → Picked up → Complete/Cancelled with the time of each, plus the net control phone.
  **While the status is "SAG assigned"**, show a small map with the requester's pin and the assigned SAG's live
  position (from the T32 mirror; stub until then) with its last-update age. Hide it from "Picked up" onward.
  **No ETA or arrival estimate** (ARCHITECTURE decision).
- Sync endpoints for the Pi (T22) protected by a bearer secret. Vendor Leaflet; no CDN.
- Tests: rate limits, bib dedupe, closed portal, status page.

### T22: Pi ↔ portal sync · S
**Depends on:** T21, T15
- Put the protocol schemas in `rem_shared/sync.py`. All calls go from the Pi to the VPS:
  - `PUT /sync/event`: Pi pushes the active event config (name, token, portal_open, net control phone,
    route names + simplified geometry) on activation or change.
  - `GET /sync/submissions?after=<cursor>&wait=25`: long-poll for new submissions and bib-dedupe notes.
  - `POST /sync/ack`: maps submission ids to card ids and status tokens. Must be idempotent.
  - `POST /sync/status`: batches status changes for portal-originated cards, including
    `assigned_resource_id` so the status page can show that SAG's position from the mirror.
- Design the client as a single sync loop with pluggable "channels" (submissions in, status out). T32
  (map-state out) and T33 (driver feeds out, driver actions in) add channels to it.
- `rem/sync/client.py`: a background loop that runs only when `PORTAL_SYNC_URL` is set. Each submission is turned into a card with
  `source=portal` (location resolved through geometry, route hint applied). Keep the cursor in the DB.
  Back off on errors. Show the link status in the UI header (green, amber, or red with the last-contact time).
- Guarantee: no submission is lost or duplicated across Pi restarts or network drops, enforced through
  `portal_links.remote_submission_id` unique.
- Tests: a fake portal server covering dropped connections, replayed batches, and out-of-order acks.

### T23: Links & QR codes in admin · H
**Depends on:** T22, T27 (T31 and T33 for their links)
- QR codes as SVG, generated server-side with `segno`.
- Event admin page: an open/close portal toggle (synced up), the SAG portal URL + QR, a printable page for
  bib-card inserts, and a regenerate-token action with a warning.
- The **volunteer map** URL + QR (VPS `/map`, plus the Pi LAN `/volunteer` URL) on a printable volunteer briefing sheet.
- **Driver links:** a per-SAG QR (VPS URL when the relay is configured, otherwise the Pi URL) with generate, revoke, and
  print buttons. A "print all driver cards" page has one QR per SAG with the resource name and seats.

---

## Phase 5: Crew, reporting, admin

### T24: SAG driver view (shared page + Pi-local API) · S
**Depends on:** T15, T08
- A shared static page in `rem_shared/static/driver/`, mobile-first, opened via the driver link
  `/d/{driver_token}`. It talks **only** to the ARCHITECTURE "Public JSON API" driver endpoints, so the same page
  works from the Pi and from the VPS relay (T33). Poll every 10 s (no WebSocket, because the relay has none).
- Shows the vehicle's **seats used/total**, its assigned open cards (bib, request type, party size, phone as a
  `tel:` link, location with an "Open in Maps" link, notes), and big buttons for **Picked up** (→ In Route) and
  **Complete** (→ Complete/completed), plus "add note". Drivers cannot create, reassign, or cancel cards.
- Each tap generates a uuid `action_id` and is retried until acknowledged. Show "pending / sent / applied / rejected"
  per action. Queue actions in `localStorage` so a dropped cell connection doesn't lose them.
- Pi side: implement `GET /api/driver/{token}` and `POST /api/driver/{token}/actions` in `rem`, plus
  `services/driver_actions.py` to apply actions **idempotently** (a unique `action_id`). Reject an action when the card
  is no longer assigned to this resource or the transition isn't valid; record the rejection as a timeline note.
  Accepted actions are attributed in the timeline as "via driver link (SAG 3)". T33 reuses this service.
- Tests: duplicate action ids, an action on a reassigned card, a revoked token, and a check that the driver API never
  returns cards of other resources.

### T25: Activity log & exports · H
**Depends on:** T15
- A `/log` page: chronological activity log for the active event with filters (card, resource, operator)
  and a manual-entry box (writes `auto=false`). Live updates come from `log.append` over `ws.js`.
- **Live log for every entry (OPEN_QUESTIONS Q5):** add `rem/services/log.py` with one helper that writes an
  `activity_log` row and publishes `log.append` (`ActivityLogOut`) after commit. Move `cards.log_out()` into it,
  and switch every service that writes log rows (cards, resources/trackers, events, markers, manual entries)
  to the helper. Add a test that every log row written produces exactly one `log.append` after commit.
- Exports: `GET /api/events/{id}/export/log.csv`, `cards.csv`, and an **ICS-214-style PDF or printable HTML**
  (event name, operational period, operator, and time-stamped activity rows). Printable HTML with print CSS
  is fine; it avoids a PDF dependency.

### T26: Post-event stats · H
**Depends on:** T15
- `GET /api/events/{id}/stats` and a `/stats` page: card counts by type and subtype, resolution
  breakdown, median and p90 time from Requested to Assigned, Assigned to In Route, and In Route to Complete
  (a card whose timestamp for either end is null, because it skipped that status, is **left out** of that
  particular stat, not counted as zero; show how many were left out; OPEN_QUESTIONS Q4), cards per
  SAG, riders transported per SAG (sum of party_size), requests by route and mile bucket (5 mi), and a
  requests-per-hour histogram. Simple inline SVG charts, no chart library.

### T27: Admin UI · H
**Depends on:** T05, T07, T08, T09, T03
- `/admin` pages:
  - **Events:** create, edit, activate, archive; units, timezone, and threshold settings.
  - **Routes:** GPX upload (several files), rename, recolor, delete, and a map preview.
  - **Resources:** table with type, name, label, phone, **seats** (required for SAG), driver-link status, and
    trackers (add/remove identifiers inline). Bulk-add form: "SAG 1–6, 4 seats each".
  - **Trackers:** list of trackers with resource, source, and last heard. **Shows only assigned trackers by default**,
    with a "show all" toggle that includes unassigned ones (default `GET /api/trackers?unassigned=false`; toggle drops the
    filter), so an
    admin can map a newly heard identifier to a resource from here.
  - **Ingest sources:** add or edit KISS/APRS-IS/HTTP/Horus configs, with live status from `/api/ingest/status`.
  - **Users:** CRUD and password reset.
  - **Tiles:** pre-cache job controls (T19).

---

## Phase 5b: Field access (volunteer map, relay)

### T31: Volunteer diagnostic map (shared page + Pi-local API) · H
**Depends on:** T17 (for `maplayers.js`), T09
- Pi side: `GET /api/public/map-state`, **with no auth**, in the ARCHITECTURE "Public JSON API" shape. Serve the
  page at `/volunteer`. Build the response in `services/public_state.py` so T32 can reuse it.
  Routes are simplified (Douglas-Peucker, ~5 m tolerance) to keep the payload small.
- **Privacy test (required):** create cards with bibs and phones, then assert none of those values appear
  anywhere in the serialized response.
- A shared page in `rem_shared/static/volunteer/`, mobile-first, polling every 10 s:
  - A map with routes and mile ticks, markers, and resource positions (stale ones dimmed), rendered with `maplayers.js`.
    A "locate me" button shows the viewer's own browser position (shown only on the device, never sent).
  - A **tracker table**: identifier/SSID → resource, source (RF/APRS-IS/HTTP/Horus), last heard
    ("2m ago"), position age, and status (OK / stale / never heard). Assigned resources that have no recent packet
    are listed too. **By default the table shows only trackers assigned to a resource.** A "show all trackers"
    toggle adds a section for **heard but unassigned** identifiers. A search box ("find my SSID") filters
    the table and pans to the result. (The search covers unassigned trackers only while the toggle is on.)
  - `map-state` always includes unassigned trackers (`resource_name: null`); the page does the filtering, so
    the Pi and VPS serve one shape. T32 should include them when measuring snapshot size.
  - A header with the event name, "data as of HH:MM:SS", and a warning banner when `as_of` is older than 60 s.
- It shows no cards, bibs, or phones, and has no create or edit actions.

### T32: Map-state mirror to VPS · S
**Depends on:** T31, T22
- Add a sync channel: the Pi pushes `map-state` to `PUT /sync/map-state` when something changes, coalesced to
  at most once every 5 s and at least once every 30 s as a heartbeat. Send a full snapshot when routes or markers change.
  Otherwise send a delta of resources and trackers (the receiver must handle both. Keep it simple: a full snapshot
  every time is fine if it stays under ~50 KB gzipped, so measure it with the Turkey Roll routes + the simulator).
- VPS: store the latest snapshot and serve it at `GET /api/public/map-state` with the identical shape, and serve the
  shared volunteer page at `/map`.
- The VPS also serves the assigned SAG's position to the T21 status page (look up the resource by
  `assigned_resource_id` in the snapshot).
- Tests: the VPS response equals what the Pi sent, the heartbeat keeps `as_of` fresh, and the privacy test from
  T31 is repeated against the VPS.

### T33: Driver relay through VPS · S
**Depends on:** T24, T22
- Pi → VPS channel: for each resource with a `driver_token`, push its driver feed (the T24 `GET` response) when it
  changes, plus a list of currently valid tokens. Revoked tokens disappear from the VPS on the next push.
- VPS: `GET /api/driver/{token}` serves the latest pushed feed with an "as of" time. `POST /api/driver/{token}/actions`
  queues the action (dedupe on `action_id`) and returns `queued`. Serve the shared driver page at `/d/{token}`.
- VPS → Pi channel: the Pi long-polls queued driver actions, applies them through the T24 service, and acks with the
  result (applied or rejected + reason). The VPS records the result so the driver page shows applied or rejected.
- Purge: card details leave the VPS feed when the card completes or is reassigned, and everything is dropped
  on event archive (ARCHITECTURE "Participant data").
- Tests: the full loop with a fake Pi, a duplicate action, the Pi being offline (actions queue and apply later in order),
  and a revoked token returning 404.

---

## Phase 6: Deployment & docs

### T28: Raspberry Pi deployment · H
**Depends on:** most of Phases 0–3
- `deploy/pi/install.sh`: creates a `rem` user, installs uv, sets up the venv in `/opt/rem`, keeps data in
  `/var/lib/rem`, and adds a systemd unit (`rem.service`) and an optional Direwolf unit example with `direwolf.conf`
  KISS-port notes. The listener binds 0.0.0.0:8080 by default.
- Optional mDNS (`avahi`) so operators can browse to `http://rem.local:8080`.
- `docs/pi-setup.md` covering hotspot Wi-Fi, an offline checklist (pre-cache tiles, create users, test the
  simulator), and SQLite backups (`sqlite3 .backup` cron).

### T29: VPS portal deployment · H
**Depends on:** T21, T22
- `deploy/portal/`: Dockerfile, a `docker-compose.yml` with Caddy (automatic HTTPS), and a volume for the portal DB.
- `docs/portal-setup.md`: DNS, setting the sync secret on both sides, and testing end to end with the simulator,
  covering the SAG portal, the volunteer map mirror, and a driver link.

### T30: README & operator guide · H
**Depends on:** everything, run last
- `README.md` (what it is, quick start, simulator) and `docs/operator-guide.md` (net control workflow:
  entering a radio request, assigning SAGs and reading seats, handling multi-route mile markers,
  closing with resolutions, and exporting the log).

---

## Suggested execution order

1. T01 → T02 → T03 → T04 (one after another; everything else builds on them)
2. T05, T06, T08 in parallel → T07, T09
3. T10, T12, T14, T15, T19 in parallel → T11, T13 (Horus when you're ready)
4. T16, T17 in parallel → T18 → T20
5. T27, T24, T25, T26, T31 in parallel
6. T21 → T22 → T32, T33 in parallel → T23 (T21 can start any time after T02 if you want it sooner)
7. T28, T29, T30
