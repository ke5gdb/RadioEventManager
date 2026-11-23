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

## 2b. Running behind nginx instead of Caddy

Use this when the VPS already runs nginx for other sites, so Caddy can't have ports 80/443. The
portal listens only on `127.0.0.1:8090`, and nginx terminates HTTPS and forwards to it. The files are
in `deploy/portal/`:

| File | What it is |
|---|---|
| `docker-compose.nginx.yml` | The portal alone (no Caddy), published on loopback only |
| `nginx-portal.conf` | An nginx site with the settings the portal needs |

### With Docker (recommended)

```sh
cd ~/RadioEventManager/deploy/portal
cp portal.env.example .env
openssl rand -hex 32                     # paste as PORTAL_SYNC_SECRET in .env (PORTAL_DOMAIN is unused)
docker compose -f docker-compose.nginx.yml up -d --build
curl -s http://127.0.0.1:8090/api/health # {"ok":true,...}

# 1. Certificate first: the site file points at it, so nginx won't load the site until it exists.
#    The nginx plugin answers Let's Encrypt through your running nginx (port 80 must reach it).
sudo certbot certonly --nginx -d YOUR.HOST.NAME --deploy-hook "systemctl reload nginx"

# 2. The site: HTTPS on 443, and port 80 only redirects to it.
sudo cp nginx-portal.conf /etc/nginx/sites-available/rem-portal
sudo sed -i 's/portal.example.org/YOUR.HOST.NAME/g' /etc/nginx/sites-available/rem-portal
sudo ln -s /etc/nginx/sites-available/rem-portal /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

`nginx-portal.conf` serves the portal **only over HTTPS**:

- **Port 80** answers every request with a redirect to `https://`.
- **Port 443** has the certificate, TLS 1.2/1.3 and an HSTS header (6 months, this host only).

certbot's timer renews the certificate automatically. The `--deploy-hook` reloads nginx after each
renewal, so the new certificate is actually used; check renewal with `sudo certbot renew --dry-run`.
If you get certificates some other way, point `ssl_certificate` and `ssl_certificate_key` at them.

On distributions without `sites-available` (RHEL, Alpine, the official nginx packages), copy the
file to `/etc/nginx/conf.d/rem-portal.conf` instead. Every later `docker compose` command needs the
same `-f docker-compose.nginx.yml`, including the backup commands in section 5.

### Without Docker (systemd)

```sh
sudo useradd --system --home /opt/rem-portal --shell /usr/sbin/nologin remportal
sudo git clone <repo-url> /opt/rem-portal && cd /opt/rem-portal
sudo uv sync --frozen --no-dev            # needs Python 3.11+; installs the rem-portal command
sudo chown -R remportal: /opt/rem-portal
```

`/etc/rem-portal.env` (mode 0640, group `remportal`):

```ini
PORTAL_SYNC_SECRET=paste-the-shared-secret
PORTAL_TRUST_PROXY_HEADERS=true
PORTAL_DATABASE_URL=sqlite:////var/lib/rem-portal/portal.db
PORTAL_FALLBACK_PHONE=
```

`/etc/systemd/system/rem-portal.service`:

```ini
[Unit]
Description=RadioEventManager field relay
After=network.target

[Service]
User=remportal
WorkingDirectory=/opt/rem-portal
EnvironmentFile=/etc/rem-portal.env
StateDirectory=rem-portal
ExecStartPre=/opt/rem-portal/.venv/bin/rem-portal init-db
# One process only; never add --workers (see "One worker only" above).
ExecStart=/opt/rem-portal/.venv/bin/rem-portal run --host 127.0.0.1 --port 8090
Restart=always

[Install]
WantedBy=multi-user.target
```

Then run `sudo systemctl daemon-reload && sudo systemctl enable --now rem-portal`, and set up nginx
and certbot as above.

### What any reverse proxy must do

Caddy does all of this by default. With nginx, these are the settings in `nginx-portal.conf`:

- **Serve the portal at the root of its own host name.** The pages and APIs use absolute paths (`/e/`,
  `/s/`, `/map`, `/d/`, `/shared/`, `/api/`, `/sync/`), so the portal can't live under a sub-path such
  as `example.org/portal/`. Use a subdomain.
- **Use HTTPS, and only HTTPS.** Riders' phones only share location with a secure page, and the Pi
  sends the sync secret on every call. Plain HTTP should only redirect, never proxy to the portal. Set
  `REM_PORTAL_SYNC_URL` on the Pi to the `https://` address.
- **Overwrite `X-Forwarded-For` with the client address** (`proxy_set_header X-Forwarded-For
  $remote_addr;`). With `PORTAL_TRUST_PROXY_HEADERS=true`, the portal rate-limits on the **last**
  entry of that header. If the proxy appended to a header the client sent, a client could pick its own
  address. Only set the flag when the portal is reachable through the proxy alone: bind it to
  `127.0.0.1` and don't publish 8090.
- **Allow long requests.** The Pi holds `/sync/submissions` and `/sync/driver/actions` open for up to
  30 s. Set read and send timeouts of at least 60 s; the example uses 90 s and turns off response
  buffering so answers reach the Pi immediately.
- **Allow request bodies of a few MB.** The Pi pushes the volunteer-map snapshot compressed with gzip;
  the portal accepts up to 4 MB once it's unpacked. nginx's default `client_max_body_size` of 1 MB is
  too small for a large event, so the example sets 8 MB. nginx passes the compressed body through
  unchanged, which is what the portal expects.
- **Don't cache anything.** Status pages, the map and driver feeds are live, and the portal already
  sends `Cache-Control: no-store` where it matters. Don't add `proxy_cache` to this site.
- **No WebSockets are needed.** The public pages poll.

**Behind Cloudflare or another CDN:** the last `X-Forwarded-For` hop nginx sees is then the CDN, so
every rider would share one rate limit. Restore the real client address first, with nginx's
`real_ip` module (`set_real_ip_from` for the CDN's ranges plus `real_ip_header CF-Connecting-IP`), so
that `$remote_addr` is the rider again. Also make sure the CDN doesn't buffer or time out the 30 s
`/sync/*` requests.

### Check it

```sh
curl -s https://YOUR.HOST.NAME/api/health          # through nginx, over HTTPS
curl -sI https://YOUR.HOST.NAME/map | head -1      # 200 (the page; its data needs the Pi's first push)
```

On the Pi, set `REM_PORTAL_SYNC_URL=https://YOUR.HOST.NAME` and the same secret (section 3). The link
indicator in the operator header should turn green within a minute.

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
- Update: `git pull && docker compose up -d --build` (the volume keeps the database). Behind nginx,
  add `-f docker-compose.nginx.yml`, or for systemd run `git pull && uv sync --frozen --no-dev`, then
  `systemctl restart rem-portal`.
- nginx answers **413 Request Entity Too Large** on `PUT /sync/map-state`: raise `client_max_body_size`
  (see section 2b).
- nginx answers **504 Gateway Timeout** on `/sync/submissions` or `/sync/driver/actions`, or the Pi's link
  indicator keeps turning amber: raise `proxy_read_timeout` to at least 60 s.
- **Everyone is rate-limited together behind nginx:** check that `PORTAL_TRUST_PROXY_HEADERS=true` is
  set, that nginx sets `X-Forwarded-For $remote_addr` (not `$proxy_add_x_forwarded_for` behind a
  CDN), and, behind Cloudflare, that `real_ip` is configured.
- **502 Bad Gateway** from nginx: the portal isn't listening on `127.0.0.1:8090`
  (`docker compose -f docker-compose.nginx.yml ps`, or `systemctl status rem-portal`).
