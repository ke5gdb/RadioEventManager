# RadioEventManager

Net control software for amateur radio support of bike rides and similar events. Operators log
requests (SAG rides, supplies, traffic, other) as cards on a four-column board, see every SAG,
sweep and lead vehicle on a live map, assign help, and keep an ICS-214 style activity log. Requests
can come in by radio, phone, or from riders themselves through a public web form.

## How it fits together

- **The Pi app (`rem/`)** runs on a Raspberry Pi at net control. It is the only source of truth:
  FastAPI + SQLite, a Leaflet map, a Kanban board, live updates over WebSockets, and position
  ingest from Direwolf (KISS-TCP), APRS-IS, HTTP push or Project Horus. It works with no internet.
- **The field relay (`portal/`)** is an optional small app on a VPS. It serves what people in the
  field need over cell data: the public SAG request form, each requester's live status page, a
  read-only volunteer map, and the SAG driver links. The Pi makes only outbound HTTPS calls to it
  (it pushes event state and pulls submissions and driver taps); the VPS never connects to the Pi.
  The VPS holds disposable copies only.
- **`rem_shared/`** holds the sync protocol, enums, public JSON shapes, and the volunteer-map,
  driver and SAG portal pages that both apps serve.
- **The Pi also serves the SAG request portal itself** at `/e/{portal_token}` (status pages at
  `/s/{status_token}`) for riders on its Wi-Fi/LAN. It needs no VPS and takes requests whenever the
  event is active; the "portal open" checkbox only controls the VPS portal. Both run side by side.

No ETA or arrival-time estimates are shown anywhere in the app, by design.

## Quick start (development machine)

Needs Python 3.11+ and [uv](https://docs.astral.sh/uv/).

    uv sync
    uv run rem init-db                          # create/upgrade the SQLite database (./data/rem.db)
    uv run rem create-user --callsign W1XYZ --role admin    # prompts for a password
    uv run rem run                              # http://localhost:8080  (--host, --port, --reload)

Sign in at `/login`, then in **Admin** create an event, import route GPX files, add resources, and
activate the event. `uv run rem --help` lists the commands (`run`, `init-db`, `create-user`,
`simulate`). Run the tests with `uv run pytest -q` and lint with `uv run ruff check`.

Operator pages: `/board`, `/map`, `/ops` (map and board together), `/log`, `/stats`, `/admin`.
Public volunteer map on the Pi: `/volunteer`.

## Docs

- [`docs/operator-guide.md`](docs/operator-guide.md): the net control workflow, for radio operators.
- [`docs/pi-setup.md`](docs/pi-setup.md): installing on a Raspberry Pi (systemd service, Direwolf,
  mDNS, backups, offline checklist).
- [`docs/portal-setup.md`](docs/portal-setup.md): deploying the VPS field relay and linking it to
  the Pi.
- [`ARCHITECTURE.md`](ARCHITECTURE.md), [`REQUIREMENTS.md`](REQUIREMENTS.md), `TASKS.md`,
  `OPEN_QUESTIONS.md`: design decisions and background.

## Settings

The Pi app reads `REM_*` environment variables (or a `.env` file); see `rem/config.py`.

| Variable | Default / purpose |
|---|---|
| `REM_DATABASE_URL` | `sqlite:///./data/rem.db` |
| `REM_SECRET_KEY` | Signs login cookies. Change it from `change-me`; changing it logs everyone out. |
| `REM_TILE_URL`, `REM_TILE_ATTRIBUTION`, `REM_TILE_CACHE_DIR`, `REM_TILE_PRECACHE_RATE`, `REM_TILE_PRECACHE_MAX_TILES` | Map tiles (see [Map tiles](#map-tiles)). |
| `REM_NOMINATIM_URL`, `REM_CONTACT_URL` | Address search server and the contact URL put in its User-Agent. |
| `REM_PORTAL_SYNC_URL` | Base URL of the VPS portal, e.g. `https://portal.example.org`. Empty (default) turns portal sync off; the header then shows no portal light and admin shows no portal links. |
| `REM_PORTAL_SYNC_SECRET` | Shared secret; must equal `PORTAL_SYNC_SECRET` on the VPS. A wrong secret shows as the portal light going red (401). |

On the Pi these live in `/etc/rem/rem.env` (see `docs/pi-setup.md`).

## Position sources

Configure sources in the admin UI (Ingest sources) or via `POST /api/ingest/sources`
(`GET /api/ingest/kinds` lists each kind's config schema).

| kind | config | notes |
|---|---|---|
| `kiss_tcp` | `host`, `port` | Direwolf KISS-TCP (default 127.0.0.1:8001). |
| `aprs_is` | `callsign` (required), `host`, `port`, `passcode` (default `-1`), `route_filter`, `extra_filter` | Receive-only. Filter = `b/` the event's assigned APRS trackers + `r/` around its routes; resent automatically when trackers change. |
| `http` | `api_keys: [..]` (8+ chars each) | `POST /api/ingest/position` with `X-API-Key`. Body: `{identifier, lat, lon, alt_m?, course?, speed_mps?, timestamp?}` or an array; OwnTracks `{"_type":"location", tid, lat, lon, ...}` also works. |
| `horus_udp` | `host` (0.0.0.0), `port` (55672) | Project Horus `PAYLOAD_SUMMARY` broadcasts. |

## Demo / simulator

Activate an event, then:

    uv run rem simulate --event 1 [--interval 5] [--speedup 4] [--card-every 10] [--seed N]

This creates demo resources (SAG 1-4 with two trackers and 3-4 seats each, Sweep, Lead; trackers
`SIM<n>-<m>`), imports the bundled Turkey Roll GPX routes if the event has none, and starts the web
server with simulated vehicles moving along random routes at 15-25 mph (`--host`/`--port` as for
`run`). `--card-every MIN` adds a random SAG/assist card every MIN minutes. It runs inside the server
process so positions reach open browsers over the websocket. Re-running is safe (idempotent). On a
Pi, stop the `rem` service first (it uses the same port) and use a throwaway event.

## Map tiles

All maps load tiles through the Pi's caching proxy at `/tiles/{z}/{x}/{y}.png`. Tiles are stored in
`REM_TILE_CACHE_DIR` (default `./data/tiles`) and fetched from `REM_TILE_URL` on a cache miss. If
there's no network and no cached copy, the proxy returns a gray placeholder tile.

**Pre-cache the event area before going offline** (Admin → Tiles, or the API):

1. `POST /api/tiles/precache/estimate` with `{event_id, min_zoom: 10, max_zoom: 16, buffer_km: 2}`
   shows the tile count and disk size.
2. `POST /api/tiles/precache` with the same body starts the download.
3. `GET /api/tiles/precache` reports progress. The download is rate-limited by
   `REM_TILE_PRECACHE_RATE` (requests/s, default 4) and capped at `REM_TILE_PRECACHE_MAX_TILES`
   (default 100000).

The job skips tiles already on disk. After a cancel, a restart or a network failure,
`POST /api/tiles/precache/resume` picks up where it stopped. `GET /api/tiles/cache` reports cache
size, and `DELETE /api/tiles/cache[?zoom=N]` purges the cache. For the Turkey Roll routes the
defaults (z10-16, 2 km buffer) come to about 3,500 tiles, roughly 50 MB.

The default `REM_TILE_URL` is `tile.openstreetmap.org`. That server's
[tile usage policy](https://operations.osmfoundation.org/policies/tiles/) forbids bulk
downloading, so **pre-caching is refused while it's configured**. On-demand browsing through the
cache still works. To pre-cache, point `REM_TILE_URL` at a provider whose terms allow offline
caching (a paid or self-hosted tile server). Put any API key in the URL's query string; the admin
API redacts it.

Also set `REM_TILE_ATTRIBUTION` (HTML) to the credit line your provider's terms require. Every map
shows it in the bottom-right corner. Data from OpenStreetMap must always credit "© OpenStreetMap
contributors", so most providers ask for something like
`Maps &copy; Provider, Data &copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors`.
The default is the OpenStreetMap credit alone.

## Field relay (VPS)

`portal/` is a separate FastAPI app for a small VPS. It doesn't need the `rem` package (only
`rem_shared`) and keeps its own SQLite database. It serves the public SAG request form at
`/e/{portal_token}`, each requester's live status page at `/s/{status_token}`, the volunteer map at
`/map`, and driver links at `/d/{token}`. The Pi pushes the event to it and pulls submissions and
driver actions over `/sync/*` (protocol: `rem_shared/sync.py`). Deployment with Docker and Caddy,
or behind an existing nginx (Docker or systemd), is in [`docs/portal-setup.md`](docs/portal-setup.md).

    PORTAL_SYNC_SECRET=<same as REM_PORTAL_SYNC_SECRET on the Pi> uv run rem-portal run --port 8090

On the Pi, set `REM_PORTAL_SYNC_URL` and `REM_PORTAL_SYNC_SECRET` (above) and restart; the portal
light in the page header shows the link state. Requests made on the Pi's own portal stay on the Pi
and are never pushed to the VPS.

Settings use the `PORTAL_` prefix:

| Variable | Purpose |
|---|---|
| `PORTAL_DATABASE_URL` | Default `sqlite:///./data/portal.db`. |
| `PORTAL_SYNC_SECRET` | Shared secret. When empty, `/sync/*` returns 503. |
| `PORTAL_TILE_URL`, `PORTAL_TILE_ATTRIBUTION` | Tiles and credit for the portal's maps. |
| `PORTAL_TRUST_PROXY_HEADERS` | Set it behind Caddy or nginx so rate limits use the client IP (the last `X-Forwarded-For` entry; the proxy must overwrite that header). Never set it if the portal is reachable without a proxy. |
| `PORTAL_RATE_LIMIT_COUNT`, `PORTAL_RATE_LIMIT_WINDOW_MIN` | Per-IP limit, default 3 per 10 min. |
| `PORTAL_TEST_MODE` | Default false; a global override (see below). |
| `PORTAL_PURGE_AFTER_HOURS` | Default 24: card details are purged from the VPS this long after completion. |

**Test mode.** Normally use the per-event "Portal test mode" checkbox in the Pi admin Events tab
instead of the global flag: it syncs to the VPS with the event, needs no VPS restart, and is on for
that event only. Effective test mode is the env flag OR the event's flag. For demos where everyone
shares one public IP it turns the per-IP limit off, shows a "TEST MODE: rate limits off" banner on
the request and status pages, logs a startup warning and sets `test_mode` in
`GET /api/portal/{token}`. Bib dedupe and the portal open/closed check stay on. Leave it off in
production.

**Sync behaviour worth knowing.** Submissions from a bib that already has an open request are added
to that card as a note instead of a second card. If that card is already complete on the Pi, the Pi
opens a new card linked to the old one. Status updates to the VPS carry a per-card sequence number,
so they are ordered by that rather than by the Pi's clock.
