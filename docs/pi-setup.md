# Raspberry Pi setup

RadioEventManager's main app runs on a Raspberry Pi at net control. This guide covers installing
it, networking (cell hotspot Wi-Fi), an optional Direwolf APRS decoder, mDNS, backups, and a
checklist for running the event with no internet.

## What you need

- Raspberry Pi 4 or 5 (2 GB RAM is plenty) with a good power supply. A small UPS or USB power
  bank with pass-through charging lets it ride through power blips.
- **64-bit Raspberry Pi OS Bookworm** (Lite is fine) or newer. It ships Python 3.11, which the
  installer requires. 32-bit images lack prebuilt wheels for some dependencies.
- A good quality SD card (A1/A2 rated) or a USB SSD.
- Optional: a radio plus USB sound card interface for receiving APRS with Direwolf.

## 1. Prepare the Pi

1. Flash the OS with Raspberry Pi Imager. In its settings, set a hostname (`rem` gives you
   `http://rem.local:8080`), enable SSH, create your login user, set the time zone, and add the
   Wi-Fi network you'll set up with (see [Networking](#3-networking) for event-day Wi-Fi).
2. Boot, log in over SSH, and update: `sudo apt update && sudo apt full-upgrade -y`.
3. Get the code onto the Pi, for example `git clone <repo-url> ~/RadioEventManager`, or copy the
   folder over with `scp -r`/a USB stick.

## 2. Install

From the copy of the repository on the Pi:

```sh
cd ~/RadioEventManager
sudo bash deploy/pi/install.sh --mdns            # add --direwolf and/or --hostname rem as needed
```

| Option | Effect |
|---|---|
| `--mdns` | Installs `avahi-daemon` and advertises the web UI (`_http._tcp`, port 8080). |
| `--hostname NAME` | Sets the hostname (implies `--mdns`). `--hostname rem` gives `http://rem.local:8080`. |
| `--direwolf` | Installs Direwolf, a `direwolf` system user, `/etc/direwolf.conf` (if missing) and `direwolf.service`. See [Direwolf](#4-direwolf-optional). |
| `--no-backup-cron` | Skips the 15-minute database backup job. |

The installer:

- installs `python3`, `sqlite3`, `rsync`, `curl` and `cron` with apt, and [uv](https://docs.astral.sh/uv/)
  into `/usr/local/bin` if it isn't there;
- creates the `rem` system user;
- copies the app to `/opt/rem` and builds its virtualenv at `/opt/rem/.venv` from `uv.lock`;
- writes `/etc/rem/rem.env` with a random `REM_SECRET_KEY` (only if the file doesn't exist);
- installs `/usr/local/bin/rem`, a wrapper that runs the `rem` CLI as the `rem` user with the
  service's settings;
- creates or migrates the database (`rem init-db`);
- installs and starts `rem.service`, listening on `0.0.0.0:8080`;
- installs `/usr/local/sbin/rem-backup` and `/etc/cron.d/rem-backup`.

It runs as root and needs internet access (apt, uv and Python packages). The repo may have come
from Windows: always run it with `sudo bash …`, which works without the executable bit, and the
installer strips CR line endings from the files it installs. If the script itself was saved with
Windows line endings (`$'\r': command not found`), fix it with
`sed -i 's/\r$//' deploy/pi/install.sh` and run it again.

Then create the first admin account (it prompts for the password):

```sh
sudo rem create-user --callsign W1XYZ --role admin
```

Browse to `http://<pi-address>:8080/` (or `http://rem.local:8080/`) and log in. Create the other
operator accounts under **Admin → Users**, or with `sudo rem create-user --callsign K1ABC`
(role `operator` is the default).

### Files and commands

| Path | Contents |
|---|---|
| `/opt/rem` | Code and virtualenv (owned by root, read-only to the service). |
| `/var/lib/rem/rem.db` | SQLite database (WAL mode, so `rem.db-wal`/`rem.db-shm` sit next to it). |
| `/var/lib/rem/tiles/` | Map tile cache. |
| `/var/lib/rem/backups/` | Automatic database backups. |
| `/etc/rem/rem.env` | Settings (`root:rem`, mode 0640). |
| `/etc/systemd/system/rem.service` | The service unit. |

```sh
systemctl status rem           # is it running?
journalctl -u rem -f           # follow the log
sudo systemctl restart rem     # after editing /etc/rem/rem.env
sudo rem --help                # CLI: run, init-db, create-user, simulate
```

### Settings

`/etc/rem/rem.env` holds `REM_*` environment variables (see `rem/config.py`). The installer sets:

| Variable | Value |
|---|---|
| `REM_DATABASE_URL` | `sqlite:////var/lib/rem/rem.db` |
| `REM_TILE_CACHE_DIR` | `/var/lib/rem/tiles` |
| `REM_SECRET_KEY` | random; signs login cookies (changing it logs everyone out) |

Others you may set (commented out in the file): `REM_TILE_URL`, `REM_TILE_ATTRIBUTION`,
`REM_TILE_PRECACHE_RATE`, `REM_TILE_PRECACHE_MAX_TILES`, `REM_NOMINATIM_URL`,
`REM_CONTACT_URL`, `REM_PORTAL_SYNC_URL`, `REM_PORTAL_SYNC_SECRET`. Both systemd and `/bin/sh` read
the file, so put any value containing spaces, `&`, `?`, `<`, `"` or `$` in **single quotes**
(tile URLs with API keys usually need them).

To use a port other than 8080, run `sudo systemctl edit rem` and add:

```ini
[Service]
ExecStart=
ExecStart=/opt/rem/.venv/bin/rem run --host 0.0.0.0 --port 8081
```

If you use mDNS, change the port in `/etc/avahi/services/rem-http.service` too.

### Upgrading

Update your copy of the repo (`git pull`, or copy the new version over), then re-run the same
`sudo bash deploy/pi/install.sh …` command. It syncs the code and dependencies, stops the service,
backs up the database to `/var/lib/rem/backups/`, applies migrations, and starts the service
again. `/etc/rem/rem.env` is left alone.

## 3. Networking

### Wi-Fi from a cell hotspot (recommended)

The simplest setup: the Pi and the operators' laptops all join the same phone hotspot or cellular
travel router. The Pi gets internet for tiles, address search, APRS-IS and the field relay, and
everyone reaches the Pi over the local Wi-Fi even when the cell signal drops.

Bookworm manages Wi-Fi with NetworkManager. You can add the event hotspot ahead of time, while
it's out of range:

```sh
sudo nmcli connection add type wifi ifname wlan0 con-name event-hotspot \
    ssid "EventHotspot" wifi-sec.key-mgmt wpa-psk wifi-sec.psk "hotspot-password" \
    connection.autoconnect-priority 20
nmcli connection show                  # list saved networks
nmcli device wifi list                 # what's in range
sudo nmcli connection up event-hotspot # connect now
```

Higher `autoconnect-priority` wins when several saved networks are in range.

Things to check before the event:

- **Client isolation.** Some hotspots and travel routers block devices from talking to each other
  ("AP isolation", "privacy separator"). Turn it off, or laptops can't reach the Pi.
- **Finding the Pi.** Phone hotspots hand out a new address each time. Use `http://rem.local:8080`
  (mDNS, below), check the hotspot's connected-device list, or run `hostname -I` on the Pi.
  A travel router that supports DHCP reservations can pin the Pi's address. Android phones don't
  always resolve `.local` names, so write the IP address down too.
- **Ethernet.** If you have a travel router, a cable from the Pi to the router is the most reliable
  link. NetworkManager configures `eth0` by itself.

### Alternative: the Pi as the access point

If there's no router, the Pi can run its own Wi-Fi network. Laptops join it and reach the Pi at
`10.42.0.1`. The Pi's Wi-Fi radio can't be a hotspot client at the same time, so internet has to
come in another way (Ethernet, or a phone on USB tethering, which shows up as `usb0` and is
handled by NetworkManager):

```sh
sudo nmcli device wifi hotspot ifname wlan0 con-name rem-ap ssid "REM-NetControl" password "choose-a-password"
sudo nmcli connection modify rem-ap connection.autoconnect yes connection.autoconnect-priority 100
```

NetworkManager shares the uplink (if any) with the Wi-Fi clients. Delete it with
`sudo nmcli connection delete rem-ap` to go back to client mode.

### mDNS (`rem.local`)

Raspberry Pi OS already runs `avahi-daemon`, which answers for `<hostname>.local`. The `--mdns`
option makes sure it's installed and also advertises the web UI, so DNS-SD browsers list it as
"RadioEventManager on <hostname>". Use `--hostname rem` (or `sudo raspi-config` → System Options →
Hostname) to get `http://rem.local:8080`. Windows 10+, macOS, iOS and most Linux desktops resolve
`.local` names. Android support varies.

### The clock

The app relies on the operating system's normal time sync (NTP) for its timestamps.

The Pi 4 has no real-time clock. When it boots without internet, its clock starts at the last
shutdown time, and every card, log entry and position timestamp is wrong until it syncs. Before
going offline:

- Boot the Pi with internet at the venue and check `timedatectl` shows
  `System clock synchronized: yes`.
- A Pi 5 keeps time across reboots with its RTC battery (sold separately).
- Without either, set the clock by hand before the event starts:
  `sudo date -s "2026-11-26 07:00:00"` (local time).

## 4. Direwolf (optional)

[Direwolf](https://github.com/wb2osz/direwolf) turns a radio and USB sound card into an APRS
receiver. RadioEventManager reads its decoded packets over KISS-TCP.

`install.sh --direwolf` installs the package, creates a `direwolf` system user in the `audio`
group, copies `deploy/pi/direwolf.conf.example` to `/etc/direwolf.conf` (only if there's no
config yet), and installs `deploy/pi/direwolf.service` to `/etc/systemd/system/` (enabled; a unit
there takes precedence over any unit the package ships). Then:

1. Find the sound card: `arecord -l` (card 1, device 0 → `ADEVICE plughw:1,0`).
2. Edit `/etc/direwolf.conf`: set `MYCALL` and `ADEVICE`.
3. `sudo systemctl restart direwolf` and watch it decode: `journalctl -u direwolf -f`.
4. In **Admin → Ingest sources**, add a `kiss_tcp` source with host `127.0.0.1` and port `8001`
   (the defaults). Heard callsigns appear under **Admin → Trackers** (tick "Show all trackers"
   to see ones not yet assigned to a resource).

KISS-port notes (also in the example config):

- `KISSPORT 8001` is the TCP port RadioEventManager connects to.
- Each frame carries a KISS port number, which Direwolf sets to the channel it was heard on
  (channel 0 → KISS port 0). With two radios, both channels arrive on the same TCP port. The
  `kiss_tcp` source accepts all of them unless you set its `kiss_ports` list (e.g. `[0]`).
- The example config is **receive-only**: no PTT, beacons, digipeating or iGate.
- On the desktop image, PipeWire may hold the USB sound card. Use the Lite image, or give the card
  to Direwolf exclusively.

If you only have APRS over the internet, add an `aprs_is` source instead (see the README's
"Position sources").

## 5. Backups

`/etc/cron.d/rem-backup` runs `/usr/local/sbin/rem-backup` every 15 minutes as the `rem` user. It
uses `sqlite3 .backup`, which takes a consistent copy while the server is running, checks the copy
with `PRAGMA quick_check`, and writes `/var/lib/rem/backups/rem-<UTC time>.db.gz`. Copies older
than 3 days are deleted.

```sh
ls -lh /var/lib/rem/backups/                 # recent backups
sudo -u rem /usr/local/sbin/rem-backup       # take one now
```

Change the schedule in `/etc/cron.d/rem-backup`. The script reads `BACKUP_DIR`, `KEEP_DAYS` and
`DB_PATH` from the environment, e.g. `*/5 * * * * rem KEEP_DAYS=7 /usr/local/sbin/rem-backup`.

Those copies live on the same SD card. To survive a card failure, copy them off the Pi too, e.g.
after the event or hourly to a USB stick (as root):

```sh
rsync -a /var/lib/rem/backups/ /media/usb/rem-backups/
```

Restore:

```sh
sudo systemctl stop rem
sudo -u rem sh -c 'gunzip -c /var/lib/rem/backups/rem-20261126T150000Z.db.gz > /var/lib/rem/rem.db'
sudo rm -f /var/lib/rem/rem.db-wal /var/lib/rem/rem.db-shm
sudo rem init-db          # only needed if the backup predates an upgrade
sudo systemctl start rem
```

The tile cache (`/var/lib/rem/tiles/`) isn't backed up. It can be downloaded again.

## 6. Offline checklist

Work through this at home with internet, then again at the venue.

1. **Install and update** while online. Re-run `install.sh` after any code update.
2. **Clock**: see [The clock](#the-clock).
3. **Users**: an admin account (`sudo rem create-user --callsign … --role admin`) and one account per
   operator (Admin → Users). Make sure everyone can log in.
4. **Event**: create it, import the route GPX files, add resources (SAG seats) and assign
   trackers, then **activate** it (Admin → Events).
5. **Pre-cache map tiles.** Set `REM_TILE_URL` (and `REM_TILE_ATTRIBUTION`) in `/etc/rem/rem.env`
   to a provider whose terms allow offline caching. Pre-caching is refused for
   `tile.openstreetmap.org`. Then `sudo systemctl restart rem`, and in **Admin → Tiles** click
   **Estimate** and start the pre-cache. The defaults (zoom 10-16, 2 km buffer) are a few thousand
   tiles, tens of MB. Details are in the README's "Map tiles".
6. **Position sources**: Direwolf (`kiss_tcp`) heard a test beacon. APRS-IS or HTTP push are
   configured if you use them.
7. **Test with the simulator** (below).
8. **Backups**: `ls /var/lib/rem/backups/` shows new files every 15 minutes.
9. **Go offline on purpose**: disconnect the uplink (turn off the hotspot's cellular data or
   unplug Ethernet) and check: logins work, the board updates live on two laptops, a new card
   chimes, the map shows tiles across the whole course, and the volunteer map at
   `http://<pi>:8080/volunteer` loads. Map search says place search is unavailable, while
   mile-marker and local results keep working.
10. **Write down** the Pi's address(es), the Wi-Fi details, and the admin login, and keep them with
    the net control kit.

### Testing with the simulator

The simulator runs its own web server on port 8080, so stop the service first. It adds demo
resources (SAG 1-4, Sweep, Lead; trackers `SIM<n>-<m>`) to the event you give it, so use a
throwaway event:

1. In Admin → Events, create an event named "Test" and activate it.
2. Run:

   ```sh
   sudo systemctl stop rem
   sudo rem simulate --event <test-event-id> --speedup 4 --card-every 5
   ```

   Open the board and map in a browser and watch the vehicles move and cards arrive. Press
   Ctrl+C to stop.
3. `sudo systemctl start rem`, re-activate the real event, and delete the Test event.

## Uninstall

```sh
sudo systemctl disable --now rem
sudo systemctl disable --now direwolf     # if you installed it
sudo rm -f /etc/systemd/system/rem.service /etc/systemd/system/direwolf.service \
    /etc/cron.d/rem-backup /etc/avahi/services/rem-http.service \
    /usr/local/bin/rem /usr/local/sbin/rem-backup
sudo systemctl daemon-reload
sudo rm -rf /opt/rem            # code only
# Data and settings: /var/lib/rem and /etc/rem (remove only once you've kept a backup).
```
