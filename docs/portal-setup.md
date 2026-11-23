# VPS portal setup

The field relay (`portal/`) runs on a small VPS and gives the public three things: the SAG request
portal (`/e/{token}`) with each requester's status page (`/s/{token}`), a read-only volunteer map
mirror (`/map`), and driver links (`/d/{token}`). The Pi at net control pushes the event to it and
pulls submissions and driver taps over `/sync/*`, authenticated with a shared secret. The Pi stays
the source of truth; the VPS only holds a relay copy.

## What you need

- A VPS with Docker and the Docker Compose plugin (1 vCPU / 512 MB is enough), ports 80 and 443 open.
- A domain or subdomain you can add a DNS record to, for example `portal.example.org`.

## 1. DNS

Create an `A` record (and `AAAA` if the VPS has IPv6) for the host name pointing at the VPS's public
address. Wait until it resolves (`dig +short portal.example.org`) before first start, because Caddy
requests the HTTPS certificate on startup and Let's Encrypt must reach the host on ports 80/443.

## 2. Deploy

```sh
git clone <repo-url> ~/RadioEventManager      # or copy the folder over
cd ~/RadioEventManager/deploy/portal
cp portal.env.example .env
openssl rand -hex 32                           # paste as PORTAL_SYNC_SECRET in .env
nano .env                                      # also set PORTAL_DOMAIN
docker compose up -d --build
docker compose logs -f
```

Check `https://portal.example.org/api/health`. The portal database lives in the `portal-data` Docker
volume (`/data/portal.db` in the container), so it survives rebuilds and restarts. The first start
creates it; there are no migrations. A database created by a build older than the feed-entry
autoincrement fix must be thrown away (`docker compose down -v`, then start again). Nothing has been
deployed with the old version, so a first deployment needs nothing special.

Things the deployment relies on (already set in the files here):

- **One worker only.** Bib de-duplication uses an in-process lock and the long-polls use in-process
  wake-ups. Don't add `--workers` or run more than one `portal` container.
- **`PORTAL_TRUST_PROXY_HEADERS=true`** (set in `docker-compose.yml`) makes the per-IP rate limit use
  the client address from the last `X-Forwarded-For` entry. Caddy overwrites that header with the
  real client IP, and the portal container is not published, so it can't be spoofed. Never set this
  if the portal is reachable without a proxy.
- **Timeouts and bodies.** The Pi long-polls `/sync/submissions` and the driver-actions endpoint for up
  to about 30 s, and pushes the gzip-encoded map state. Caddy has no response timeout by default and no
  request body limit; the Caddyfile only adds generous 90 s upstream timeouts. If you put another
  proxy or CDN in front, allow 60 s idle requests and bodies of a few MB.
- Map tiles are loaded by browsers directly from OpenStreetMap; the VPS has no tile cache.
- To get Let's Encrypt expiry notices, add a global block `{ email you@example.org }` at the top of the Caddyfile.

Clock sync is not set up here; the Pi handles its own time.

## 3. Pi side

On the Pi, edit `/etc/rem/rem.env` (see `deploy/pi/rem.env.example`):

```
REM_PORTAL_SYNC_URL='https://portal.example.org'
REM_PORTAL_SYNC_SECRET='<the same value as PORTAL_SYNC_SECRET on the VPS>'
```

then `sudo systemctl restart rem`. The secret must be identical on both sides. If it is wrong the Pi's
header shows the portal link as failing (401); if the VPS secret is empty `/sync/*` answers 503. The
Pi only needs outbound HTTPS to the VPS, and it keeps working offline: sync resumes when the internet
returns.

To rotate the secret, change it in `.env` and run `docker compose up -d` on the VPS, then change it on
the Pi and restart `rem`.

## 4. Demo and test mode

The portal limits each IP to 3 submissions per 10 minutes. At a demo or training session where everyone
shares one public IP, turn the limit off:

- **Per event (preferred):** on the Pi, Admin, Events, edit the event and tick "Portal test mode". It
  syncs to the VPS with the event, needs no restart, and applies to that event only. Untick it when done.
- **Global:** `PORTAL_TEST_MODE=true` in `.env`, then `docker compose up -d`. This affects every event
  until you turn it off again.

Effective test mode is the global flag OR the event's flag. It turns the per-IP limit off, shows a
"TEST MODE" banner on the request and status pages and logs a warning at startup. Bib de-duplication and
the portal open/closed check stay on. Leave it off for real events.

## 5. Backups

The portal copy is disposable: the Pi holds the authoritative data and re-pushes the event. Even so, a
backup is cheap. Take a consistent snapshot of the SQLite file with Python's online backup (the image
has no `sqlite3` CLI):

```sh
cd ~/RadioEventManager/deploy/portal
docker compose exec -T portal python -c "
import sqlite3
s = sqlite3.connect('/data/portal.db'); d = sqlite3.connect('/data/backup.db')
s.backup(d); d.close()"
docker compose cp portal:/data/backup.db ./portal-$(date +%F).db
docker compose exec -T portal rm /data/backup.db
```

To restore, stop the stack (`docker compose down`, without `-v`), copy the file over `/data/portal.db` in
the volume, make it owned by uid 10001, and start again:

```sh
docker volume ls    # find the volume, usually portal_portal-data
docker run --rm -v portal_portal-data:/data -v "$PWD":/b alpine \
  sh -c 'cp /b/portal-DATE.db /data/portal.db && chown 10001 /data/portal.db'
```

Card details are purged from the VPS 24 hours after completion by design, so old backups hold little.

## 6. End-to-end test with the simulator

1. Pi: confirm `REM_PORTAL_SYNC_URL`/`SECRET` are set and the header shows the portal link as connected.
2. Pi: make or pick an event with a route and set it active. Tick "Portal test mode" on it so you can
   submit several times from your own IP. Open the portal for the event so the pages are live.
3. Pi: run the simulator against that event (it runs the server itself, so stop the `rem` service first):

       sudo systemctl stop rem
       uv run rem simulate --event 1 --speedup 4

4. **SAG portal.** On a phone using mobile data, open the event's request link
   (`https://portal.example.org/e/<token>`; scan the QR code under Admin → Events → "Links & QR codes", which also
   shows the URL). It should show the TEST MODE banner. Submit a request. Within a few seconds a new card appears on the Pi. Open the status link
   you were given (`/s/<token>`), assign a SAG to the card on the Pi and watch the status page update.
   Closing the card with a resolution should show on the status page too.
5. **Volunteer map mirror.** Open `https://portal.example.org/map` (the QR code and URL are under Admin → Events → "Links & QR codes",
   "Volunteer map"). The
   simulated vehicles should move along the routes and the page should keep refreshing. Stop the
   simulator and the markers should go stale rather than vanish.
6. **Driver link.** On the Pi, go to Admin → Resources and click "Generate" in the SAG's "Driver link" column,
   then "QR / Print" and scan the code (or use "Print all driver cards" under the table) so
   `https://portal.example.org/d/<token>` opens on a phone. Tap one of the action buttons; the Pi should receive the action within a few seconds
   and show it on the card.
7. Unplug the Pi's internet briefly and plug it back in: the header should go from connected to
   failing and recover, with nothing lost.
8. Clean up: untick "Portal test mode", stop the simulator and start `rem` again.

## Troubleshooting

- `docker compose logs caddy`: certificate errors almost always mean DNS isn't pointing at the VPS yet
  or ports 80/443 are blocked.
- `docker compose logs portal`: startup prints a warning when test mode is on.
- Rate limit hits everyone at once: `TRUST_PROXY_HEADERS` isn't applied (check
  `docker compose exec portal env | grep PORTAL`) or requests aren't going through Caddy.
- Update: `git pull && docker compose up -d --build` (the volume keeps the database).
