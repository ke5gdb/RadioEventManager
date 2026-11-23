// Portal request status page (T21), shared by the VPS and the Pi. Polls /api/portal/status/{token} (10 s, 5 s while a SAG is assigned).
// While the stage is "assigned" it shows the SAG ("SAG 3 · driver Jane D. · white Ford pickup";
// never a callsign) and a small map with the requester's pin and the SAG's last known position with
// its age. No ETA, ever (ARCHITECTURE "Portal feedback"). No request/card number either: riders
// don't need it; the bookmarkable /s/{token} URL is the link to keep.
// "Request another SAG" opens a fresh form for the same event (request_url) with the requester's
// phone and name carried over (saveCarry); "Your requests" lists this device's other requests.
import { addBaseLayer, ageText, applyHeading, resourceIcon } from '/shared/js/maplayers.js';
import { $, findRequest, getJSON, mountHistory, saveCarry, setPhone } from './common.js';

// Poll every 10 s while the request is open, every 5 s while a SAG is assigned (position matters).
// Paused while the tab is hidden; a fetch runs at once when it becomes visible. Failures keep the
// last data on screen, show "Reconnecting...", and back off to at most 30 s.
const POLL_OPEN_MS = 10000;
const POLL_ASSIGNED_MS = 5000;
const POLL_MAX_MS = 30000;
const AGE_TICK_MS = 15000;
const HISTORY_REFRESH_MS = 60000;
const token = decodeURIComponent(location.pathname.split('/').filter(Boolean)[1] || '');
let data = null;
let map = null;
let meLayer = null;
let sagLayer = null;
let fittedOnce = false;
let fittedWithSag = false;

function fmtTime(iso, tz) {
  if (!iso) return '';
  const d = new Date(iso);
  try {
    return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', timeZone: tz });
  } catch {
    return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  }
}

function renderSteps() {
  const ol = $('st-steps');
  const doneKeys = data.steps.filter((s) => s.done).map((s) => s.key);
  const current = doneKeys[doneKeys.length - 1];
  ol.replaceChildren(...data.steps.map((s) => {
    const li = document.createElement('li');
    if (s.done) li.classList.add('done');
    if (s.key === current && s.key !== 'done') li.classList.add('current');
    const dot = document.createElement('span');
    dot.className = 'dot';
    const label = document.createElement('span');
    label.textContent = s.label;
    const t = document.createElement('time');
    if (s.at) { t.dateTime = s.at; t.textContent = fmtTime(s.at, data.timezone); } else if (s.done) t.textContent = '-';
    li.append(dot, label, t);
    return li;
  }));
}

/** "SAG 3 · driver Jane D. · white Ford pickup" while assigned (rider-facing: no callsign). */
function renderSag() {
  const p = $('st-sag');
  const show = data.stage === 'assigned' && (data.sag_name || data.sag_driver_name || data.sag_vehicle);
  p.hidden = !show;
  if (!show) return;
  const name = document.createElement('strong');
  name.textContent = data.sag_name || 'Your SAG';
  const rest = [
    data.sag_driver_name && `driver ${data.sag_driver_name}`,
    data.sag_vehicle,
  ].filter(Boolean);
  p.replaceChildren(name, ...(rest.length ? [document.createTextNode(` · ${rest.join(' · ')}`)] : []));
}

function renderFacts() {
  const rows = [
    ['Request', data.request_label],
    ['Riders', data.is_ride ? String(data.party_size) : null],
    ['Bib', data.bib],
    ['SAG', data.sag_name],
  ];
  const dl = $('st-facts');
  dl.replaceChildren();
  for (const [k, v] of rows) {
    if (v == null || v === '') continue;
    const dt = document.createElement('dt');
    dt.textContent = k;
    const dd = document.createElement('dd');
    dd.textContent = v;
    dl.append(dt, dd);
  }
}

function renderMap() {
  const show = data.stage === 'assigned' && (data.requester || data.sag);
  $('st-mapcard').hidden = !show;
  if (!show) return;
  $('st-sag-title').textContent = data.sag_name ? `${data.sag_name} is assigned to you` : 'A SAG is assigned to you';
  if (!map) {
    map = L.map('st-map');
    map.setView(data.requester || [data.sag.lat, data.sag.lon], 14);
    addBaseLayer(L, map);
  }
  // Markers are created once and moved in place; the rider's pan and zoom are left alone.
  if (data.requester) {
    if (meLayer) meLayer.setLatLng(data.requester);
    else meLayer = L.marker(data.requester).bindTooltip('Pickup spot').addTo(map);
  } else if (meLayer) {
    map.removeLayer(meLayer);
    meLayer = null;
  }
  let sagAppeared = false;
  if (data.sag) {
    const ll = [data.sag.lat, data.sag.lon];
    const res = { type: 'sag', name: data.sag_name || 'SAG', course: data.sag.course, speed_mps: data.sag.speed_mps };
    if (sagLayer) {
      sagLayer.setLatLng(ll);
      applyHeading(sagLayer.getElement(), res); // turn/show/hide the heading arrow in place
    } else {
      sagLayer = L.marker(ll, { icon: resourceIcon(L, res) }).addTo(map);
      sagAppeared = true;
    }
  } else if (sagLayer) {
    map.removeLayer(sagLayer);
    sagLayer = null;
  }
  renderSagAge();
  // Fit once when the pin first appears, and once when the SAG first appears; never again.
  const pts = [];
  if (data.requester) pts.push(data.requester);
  if (data.sag) pts.push([data.sag.lat, data.sag.lon]);
  if (!fittedOnce || (sagAppeared && !fittedWithSag)) {
    fittedOnce = true;
    if (data.sag) fittedWithSag = true;
    if (pts.length > 1) map.fitBounds(L.latLngBounds(pts), { padding: [30, 30], maxZoom: 16 });
    else if (pts.length) map.setView(pts[0], 15);
  }
  setTimeout(() => map.invalidateSize(), 0);
}

/** "SAG 3 position updated 2 min ago." Also re-run on a timer so the age keeps ticking. */
function renderSagAge() {
  if (!data || $('st-mapcard').hidden) return;
  $('st-sag-age').textContent = data.sag
    ? `${data.sag_name || 'SAG'} position updated ${ageText(data.sag.last_seen_at)}.`
    : "The SAG's position isn't available right now.";
}

function render() {
  $('st-missing').hidden = true;
  $('st-main').hidden = false;
  $('st-details').hidden = false;
  $('st-event').textContent = data.event_name;
  document.title = `Request status - ${data.event_name}`;
  $('st-title').textContent = data.bib ? `Your request for bib ${data.bib}` : 'Your request';
  const stage = $('st-stage');
  stage.textContent = data.stage_label;
  stage.className = `pt-stage ${data.stage}`;
  renderSteps();
  renderSag();
  renderFacts();
  renderMap();
  setPhone($('st-phone'), data.net_control_phone, 'number not listed');
  $('st-another').hidden = !data.request_url;
  $('st-checked').textContent = new Date().toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', second: '2-digit' });
}

/** A fresh form for the same event: carry over phone + name (never the bib); location only on request. */
function requestAnother() {
  if (!data || !data.request_url) return;
  saveCarry(findRequest(token));
  location.href = `${data.request_url}#another`;
}

let timer = null;
let failures = 0;
let stopped = false; // complete, cancelled or not found: one final render, then no more polling
let inFlight = false;

function nextDelay() {
  if (failures) return Math.min(POLL_MAX_MS, POLL_ASSIGNED_MS * 2 ** failures);
  return data && data.stage === 'assigned' ? POLL_ASSIGNED_MS : POLL_OPEN_MS;
}

function schedule() {
  clearTimeout(timer);
  timer = null;
  if (stopped || document.hidden) return;
  timer = setTimeout(poll, nextDelay());
}

async function poll() {
  clearTimeout(timer);
  timer = null;
  if (stopped || inFlight) return;
  inFlight = true;
  try {
    const fresh = await getJSON(`/api/portal/status/${encodeURIComponent(token)}`);
    failures = 0;
    $('st-offline').hidden = true;
    data = fresh;
    try {
      render();
    } catch (err) {
      console.error('status render failed', err); // a render bug must not look like a dead connection
    }
    if (data.stage === 'complete' || data.stage === 'cancelled') stopped = true;
  } catch (e) {
    if (e.status === 404) {
      stopped = true;
      $('st-offline').hidden = true;
      $('st-main').hidden = true;
      $('st-details').hidden = true;
      $('st-mapcard').hidden = true;
      $('st-missing').hidden = false;
    } else {
      failures += 1;
      $('st-offline').hidden = false; // keep showing the last data
    }
  } finally {
    inFlight = false;
  }
  schedule();
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    clearTimeout(timer);
    timer = null;
  } else if (!stopped) {
    poll();
    refreshHistory();
  }
});

$('st-another').addEventListener('click', requestAnother);
const refreshHistory = mountHistory($('pt-history'), { current: token });
setInterval(refreshHistory, HISTORY_REFRESH_MS);
setInterval(renderSagAge, AGE_TICK_MS);
poll();
