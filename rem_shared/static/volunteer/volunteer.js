// Volunteer diagnostic map (T31). Read-only; polls /api/public/map-state every 10 s.
// Shows routes, markers, resources and a tracker table. No cards, bibs or phones exist in the data.
import { addBaseLayer, createMapLayers, ageText } from '/shared/js/maplayers.js';

const POLL_MS = 10000;
const WARN_AFTER_S = 60;
let fetchedAt = Date.now(); // viewer-clock time of the last successful fetch
const $ = (id) => document.getElementById(id);

const map = L.map('vm-map');
map.setView([39, -98], 4);
addBaseLayer(L, map);
const layers = createMapLayers(L, map, { units: 'mi' });

let state = null;
let fitted = false;
let query = '';
let locateMarker = null;

function fmtClock(d) { return d.toLocaleTimeString([], { hour12: false }); }

// Status of a tracker row: OK, stale, or never heard.
function trackerStatus(t, staleMin, now) {
  if (!t.last_seen_at) return 'never';
  return (now - new Date(t.last_seen_at).getTime()) / 60000 > staleMin ? 'stale' : 'ok';
}

function buildRows() {
  const now = Date.now();
  const staleMin = state.event?.stale_tracker_min ?? 10;
  const showAll = $('vm-all').checked;
  const q = query.trim().toLowerCase();
  const assigned = [];
  const unassigned = [];
  for (const t of state.trackers) {
    (t.resource_name ? assigned : unassigned).push({
      id: t.identifier, resource: t.resource_name, source: t.source_kind,
      seen: t.last_seen_at, lat: t.lat, lon: t.lon, status: trackerStatus(t, staleMin, now),
    });
  }
  // Resources with no tracker at all are listed too, as never heard.
  const withTracker = new Set(state.trackers.map((t) => t.resource_name).filter(Boolean));
  for (const r of state.resources) {
    if (withTracker.has(r.name)) continue;
    assigned.push({ id: '(no tracker)', resource: r.name, source: '', seen: r.last_seen_at,
      lat: r.lat, lon: r.lon, status: r.last_seen_at ? (r.stale ? 'stale' : 'ok') : 'never' });
  }
  const match = (row) => !q || `${row.id} ${row.resource || ''}`.toLowerCase().includes(q);
  return { assigned: assigned.filter(match), unassigned: showAll ? unassigned.filter(match) : [] };
}

const SOURCE = { aprs: 'RF/APRS-IS', http: 'HTTP', horus: 'Horus' };
const STATUS = { ok: 'OK', stale: 'stale', never: 'never heard' };

function renderRow(tb, row) {
  const tr = document.createElement('tr');
  if (row.lat != null && row.lon != null) {
    tr.className = 'vm-click';
    tr.addEventListener('click', () => map.setView([row.lat, row.lon], Math.max(map.getZoom(), 15)));
  }
  const cells = [row.id, row.resource || '(unassigned)', SOURCE[row.source] || row.source,
    ageText(row.seen), row.lat != null ? ageText(row.seen) : 'no position'];
  for (const c of cells) { const td = document.createElement('td'); td.textContent = c; tr.append(td); }
  const td = document.createElement('td');
  const span = document.createElement('span');
  span.className = `vm-st ${row.status}`;
  span.textContent = STATUS[row.status];
  td.append(span);
  tr.append(td);
  tb.append(tr);
}

function renderTable() {
  if (!state) return;
  const { assigned, unassigned } = buildRows();
  const tb = $('vm-rows');
  tb.replaceChildren();
  for (const row of assigned) renderRow(tb, row);
  if (unassigned.length) {
    const tr = document.createElement('tr');
    tr.className = 'vm-section';
    const td = document.createElement('td');
    td.colSpan = 6;
    td.textContent = 'Heard but not assigned to a resource';
    tr.append(td);
    tb.append(tr);
    for (const row of unassigned) renderRow(tb, row);
  }
  $('vm-empty').hidden = assigned.length + unassigned.length > 0;
}

function renderHeader() {
  $('vm-event').textContent = state.event?.name || 'Volunteer map';
  let asOf;
  let age;
  if (state.received_at && state.server_now) {
    // VPS copy: age = server_now - received_at (VPS clock only), plus the time since this fetch
    // on the viewer's own clock, so neither the Pi's clock nor the phone's absolute time matters.
    const sinceFetch = Math.max(0, (Date.now() - fetchedAt) / 1000);
    age = (new Date(state.server_now) - new Date(state.received_at)) / 1000 + sinceFetch;
    asOf = new Date(Date.now() - age * 1000);
  } else {
    asOf = new Date(state.as_of);
    age = (Date.now() - asOf.getTime()) / 1000;
  }
  $('vm-asof').textContent = `data as of ${fmtClock(asOf)}`;
  const banner = $('vm-banner');
  banner.hidden = age <= WARN_AFTER_S;
  banner.textContent = `Warning: data is ${Math.round(age)} s old. Positions may not be current.`;
}

function render() {
  renderHeader();
  layers.setUnits(state.event?.units === 'km' ? 'km' : 'mi');
  layers.setRoutes(state.routes);
  layers.setMarkers(state.markers);
  layers.setResources(state.resources);
  if (!fitted && state.routes.length) fitted = layers.fitToRoutes();
  renderTable();
}

async function poll() {
  try {
    const r = await fetch('/api/public/map-state', { cache: 'no-store' });
    if (!r.ok) throw new Error(r.status);
    state = await r.json();
    fetchedAt = Date.now();
    render();
  } catch {
    // Keep showing the last data; the banner reflects its age.
    if (state) renderHeader();
    else $('vm-asof').textContent = 'cannot load data';
  }
}

// Search: filters the table and pans to the first match that has a position.
$('vm-search').addEventListener('input', (e) => {
  query = e.target.value;
  renderTable();
  if (!query.trim() || !state) return;
  const { assigned, unassigned } = buildRows();
  const hit = [...assigned, ...unassigned].find((r) => r.lat != null && r.lon != null);
  if (hit) map.setView([hit.lat, hit.lon], Math.max(map.getZoom(), 15));
});
$('vm-all').addEventListener('change', renderTable);

// "Locate me": the viewer's own position, drawn on this device only and never sent anywhere.
$('vm-locate').addEventListener('click', () => {
  // Browsers only allow geolocation on https (or localhost); over plain http they refuse silently.
  if (!window.isSecureContext) {
    alert("Your phone can't share its location over this link (it needs https). The public map link can.");
    return;
  }
  if (!navigator.geolocation) return;
  navigator.geolocation.getCurrentPosition((pos) => {
    const ll = [pos.coords.latitude, pos.coords.longitude];
    if (locateMarker) locateMarker.setLatLng(ll);
    else locateMarker = L.circleMarker(ll, { radius: 8, color: '#fff', weight: 2, fillColor: '#1d6fb8', fillOpacity: 1 }).addTo(map);
    map.setView(ll, Math.max(map.getZoom(), 15));
  }, (err) => {
    alert(err && err.code === 1
      ? 'Location permission is off for this site. Allow it in your browser settings and try again.'
      : "Couldn't get your location. Try again in a moment.");
  }, { enableHighAccuracy: true, timeout: 15000 });
});

poll();
setInterval(() => { if (!document.hidden) poll(); }, POLL_MS);
setInterval(() => { if (state) { renderHeader(); renderTable(); } }, 15000);
