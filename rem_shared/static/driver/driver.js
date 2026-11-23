// SAG driver view (T24). Shared page: served at /d/{token} by the Pi and by the VPS relay (T33).
// Talks only to GET /api/driver/{token} and POST /api/driver/{token}/actions (rem_shared/public.py).
// Polls every 10 s (the relay has no WebSocket). Taps are queued in localStorage with a uuid
// action_id and retried in order until the server answers, so a dropped cell link loses nothing.

const POLL_MS = 10000;
const RETRY_MS = 5000;
const OFFLINE_AFTER_S = 30;
const KEEP_DONE_MS = 2 * 60 * 60 * 1000; // finished taps stay listed for 2 h
const MAX_KEPT = 30;

const token = decodeURIComponent(location.pathname.split('/').filter(Boolean).pop() || '');
const API = `/api/driver/${encodeURIComponent(token)}`;
const STORE_KEY = `rem.driver.actions.${token}`;
const $ = (id) => document.getElementById(id);

const SUBTYPE_LABEL = {
  'ride.mechanical': 'Ride: mechanical',
  'ride.tapping_out': 'Ride: tapping out',
  'ride.medical': 'Ride: MEDICAL',
  'ride.other': 'Ride: other',
  'assist.air': 'Assist: air',
  'assist.tube': 'Assist: tube',
  'assist.tools': 'Assist: tools',
  'assist.other': 'Assist: other',
};
const KIND_LABEL = { picked_up: 'Picked up', complete: 'Complete', note: 'Note' };
const STATUS_LABEL = { pending: 'pending', sent: 'sent', applied: 'applied', rejected: 'rejected' };

let feed = null;
let lastOk = 0; // ms of the last successful feed fetch
let linkDead = false;
let flushing = false;
let retryTimer = null;
const drafts = {}; // card id -> note text being typed

// --- tiny DOM helper -------------------------------------------------------------------------

function h(tag, attrs, ...kids) {
  const [name, ...classes] = tag.split('.');
  const el = document.createElement(name);
  if (classes.length) el.className = classes.join(' ');
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'class') el.className += ' ' + v;
    else if (k in el && k !== 'list') el[k] = v;
    else el.setAttribute(k, v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    el.append(kid instanceof Node ? kid : String(kid));
  }
  return el;
}

const clock = (d) => new Date(d).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });

// --- the action queue ------------------------------------------------------------------------

function uuid() {
  if (globalThis.crypto?.randomUUID) {
    try { return crypto.randomUUID(); } catch { /* insecure context (plain http on the LAN) */ }
  }
  const b = crypto.getRandomValues(new Uint8Array(16));
  b[6] = (b[6] & 0x0f) | 0x40;
  b[8] = (b[8] & 0x3f) | 0x80;
  const hex = [...b].map((x) => x.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

let memoryQueue = []; // used when localStorage is unavailable

function loadQueue() {
  try {
    const raw = localStorage.getItem(STORE_KEY);
    if (raw) return JSON.parse(raw);
    return [];
  } catch {
    return memoryQueue;
  }
}

function saveQueue(q) {
  const now = Date.now();
  // Drop old finished taps; never drop one that hasn't been answered yet.
  let kept = q.filter((a) => !isDone(a) || now - (a.done_at || a.created_at) < KEEP_DONE_MS);
  while (kept.length > MAX_KEPT) {
    const i = kept.findIndex(isDone);
    if (i < 0) break;
    kept.splice(i, 1);
  }
  memoryQueue = kept;
  try { localStorage.setItem(STORE_KEY, JSON.stringify(kept)); } catch { /* private mode etc. */ }
  return kept;
}

function isDone(a) { return a.status === 'applied' || a.status === 'rejected'; }

function enqueue(card, kind, note) {
  const q = loadQueue();
  q.push({
    action_id: uuid(), card_id: card.id, card_number: card.number, kind,
    note: note || null, created_at: Date.now(), status: 'pending', reason: null,
  });
  saveQueue(q);
  render();
  flush();
}

function settle(actionId, status, reason) {
  const q = loadQueue();
  const a = q.find((x) => x.action_id === actionId);
  if (!a || a.status === status) return false;
  if (isDone(a)) return false;
  a.status = status;
  a.reason = reason || null;
  if (isDone(a)) a.done_at = Date.now();
  saveQueue(q);
  return true;
}

function scheduleRetry() {
  clearTimeout(retryTimer);
  retryTimer = setTimeout(flush, RETRY_MS);
}

// Send pending taps one at a time, oldest first (order matters: "Picked up" before "Complete").
async function flush() {
  if (flushing || linkDead) return;
  flushing = true;
  let answered = false;
  try {
    for (;;) {
      const next = loadQueue().find((a) => a.status === 'pending');
      if (!next) break;
      let res;
      try {
        res = await fetch(`${API}/actions`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            action_id: next.action_id, card_id: next.card_id, kind: next.kind,
            ...(next.note ? { note: next.note } : {}),
          }),
          cache: 'no-store',
        });
      } catch {
        scheduleRetry(); // offline: try again shortly
        break;
      }
      if (res.ok) {
        const body = await res.json().catch(() => ({}));
        const status = body.status === 'queued' ? 'sent' : body.status || 'sent';
        if (settle(next.action_id, status, body.reason) && isDone({ status })) answered = true;
      } else if (res.status === 404) {
        markLinkDead();
        break;
      } else if (res.status >= 500 || res.status === 408 || res.status === 429) {
        scheduleRetry();
        break;
      } else {
        const body = await res.json().catch(() => ({}));
        const detail = typeof body.detail === 'string' ? body.detail : `error ${res.status}`;
        settle(next.action_id, 'rejected', detail);
      }
      render();
    }
  } finally {
    flushing = false;
    render();
  }
  if (answered) poll(); // show the card's new state now, not at the next tick
}

function markLinkDead() {
  linkDead = true;
  const q = loadQueue();
  for (const a of q) {
    if (!isDone(a)) { a.status = 'rejected'; a.reason = 'This driver link is no longer valid'; a.done_at = Date.now(); }
  }
  saveQueue(q);
  render();
}

// --- polling ---------------------------------------------------------------------------------

async function poll() {
  try {
    const res = await fetch(API, { cache: 'no-store' });
    if (res.status === 404) { feed = null; markLinkDead(); return; }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    feed = await res.json();
    lastOk = Date.now();
    linkDead = false;
    // Results the server already has (e.g. relayed taps that were "sent", or answers we missed).
    for (const r of feed.actions || []) {
      if (r.status === 'applied' || r.status === 'rejected') settle(r.action_id, r.status, r.reason);
    }
  } catch {
    // keep showing the last data; the banner says how old it is
  }
  render();
  flush();
}

// --- rendering -------------------------------------------------------------------------------

function seatsText(r) {
  if (r.seats_total == null) return '';
  return `${r.seats_used}/${r.seats_total} seats`;
}

function whatText(c) {
  if (c.subtype) return SUBTYPE_LABEL[c.subtype] || c.subtype;
  if (c.type === 'traffic') return c.recipient ? `Traffic to ${c.recipient}` : 'Traffic';
  if (c.type === 'supply') return c.requester_name ? `Supply for ${c.requester_name}` : 'Supply';
  return c.type.charAt(0).toUpperCase() + c.type.slice(1);
}

// Label of the free-text field per card type (ARCHITECTURE §4 "Card types").
const DESC_LABEL = { traffic: 'Message', supply: 'Item & qty' };

function locationParts(c) {
  const parts = [];
  if (c.route_name != null && c.route_mile != null) {
    parts.push(`${c.route_name} ${feed.event.units} ${Number(c.route_mile).toFixed(1)}`);
  }
  if (c.marker_name) parts.push(`at ${c.marker_name}`);
  if (c.location_text) parts.push(c.location_text);
  return parts.join(' · ');
}

function mapsUrl(c) {
  return `https://www.google.com/maps/search/?api=1&query=${c.lat},${c.lon}`;
}

// Taps for a card that haven't been answered yet (the feed can't reflect them yet).
function unansweredFor(cardId, q) {
  return q.filter((a) => a.card_id === cardId && (a.status === 'pending' || a.status === 'sent'));
}

function renderCard(c, q) {
  const mine = unansweredFor(c.id, q);
  const completing = mine.some((a) => a.kind === 'complete');
  const pickingUp = c.status === 'assigned' && mine.some((a) => a.kind === 'picked_up');
  let statusBadge;
  if (completing) statusBadge = h('span.dv-badge.pending', null, 'Complete (sending)');
  else if (pickingUp) statusBadge = h('span.dv-badge.pending', null, 'Picked up (sending)');
  else if (c.status === 'in_route') statusBadge = h('span.dv-badge.in_route', null, 'Picked up');
  else statusBadge = h('span.dv-badge', null, 'Assigned');

  const loc = locationParts(c);
  const isRide = (c.subtype || '').startsWith('ride.');
  const noteBox = h('textarea', {
    rows: 1, placeholder: 'Add a note for us', value: drafts[c.id] || '',
    'data-card': c.id, oninput: (e) => { drafts[c.id] = e.target.value; },
  });
  const sendNote = () => {
    const text = (drafts[c.id] || '').trim();
    if (!text) return;
    drafts[c.id] = '';
    enqueue(c, 'note', text);
  };

  const emergency = c.precedence === 'emergency';
  return h(`article.dv-card${c.is_medical || emergency ? '.medical' : ''}`, null,
    h('div.dv-card-head', null,
      h('span.dv-num', null, `#${c.number}`),
      c.is_medical ? h('span.dv-badge.medical', null, 'Medical') : null,
      emergency ? h('span.dv-badge.medical', null, 'Emergency') : null,
      c.precedence === 'priority' ? h('span.dv-badge.pending', null, 'Priority') : null,
      statusBadge),
    h('div.dv-what', null, whatText(c),
      isRide ? ` · ${c.party_size} rider${c.party_size === 1 ? '' : 's'}` : ''),
    c.bib ? h('div.dv-row', null, h('b', null, 'Bib'), c.bib) : null,
    c.type === 'traffic' && c.requester_name ? h('div.dv-row', null, h('b', null, 'From'), c.requester_name) : null,
    c.callback_phone ? h('div.dv-row', null, h('b', null, 'Phone'),
      h('a.dv-phone', { href: `tel:${c.callback_phone.replace(/[^\d+]/g, '')}` }, c.callback_phone)) : null,
    loc ? h('div.dv-row', null, h('b', null, 'Where'), loc) : null,
    c.lat != null && c.lon != null ? h('div.dv-row', null,
      h('a', { href: mapsUrl(c), target: '_blank', rel: 'noreferrer noopener' }, 'Open in Maps'),
      ` (${c.lat.toFixed(5)}, ${c.lon.toFixed(5)})`) : null,
    c.description ? h('p.dv-desc', null,
      DESC_LABEL[c.type] ? [h('b', null, `${DESC_LABEL[c.type]}: `), c.description] : c.description) : null,
    c.notes?.length ? h('ul.dv-notes', null, c.notes.map((n) => h('li', null,
      h('time', null, clock(n.at)), n.by ? h('span.by', null, n.by) : null, n.text))) : null,
    h('div.dv-actions', null,
      h('button.dv-btn', {
        type: 'button',
        disabled: c.status !== 'assigned' || pickingUp || completing,
        onclick: () => enqueue(c, 'picked_up'),
      }, 'Picked up'),
      h('button.dv-btn.complete', {
        type: 'button',
        disabled: completing,
        onclick: () => { if (confirm(`Mark #${c.number} complete?`)) enqueue(c, 'complete'); },
      }, 'Complete')),
    h('div.dv-note', null, noteBox,
      h('button.dv-btn.small', { type: 'button', onclick: sendNote }, 'Add note')),
  );
}

function renderTaps(q) {
  const list = $('dv-taps');
  list.replaceChildren(...[...q].reverse().map((a) => h('li', null,
    h('span', null, `${clock(a.created_at)} #${a.card_number} ${KIND_LABEL[a.kind] || a.kind}`,
      a.note ? `: ${a.note}` : '',
      a.reason ? h('span.dv-reason', null, a.reason) : null),
    h(`span.dv-st.${a.status}`, null, STATUS_LABEL[a.status] || a.status))));
  $('dv-taps-empty').hidden = q.length > 0;
}

function renderBanner(q) {
  const banner = $('dv-banner');
  const waiting = q.filter((a) => a.status === 'pending').length;
  let text = '';
  let bad = false;
  if (linkDead) {
    text = 'This driver link is not valid (it may have been revoked). Please call us.';
    bad = true;
  } else if (!lastOk || (Date.now() - lastOk) / 1000 > OFFLINE_AFTER_S) {
    text = lastOk ? `No connection. Showing data from ${clock(lastOk)}.` : 'Connecting…';
    if (waiting) text += ` ${waiting} tap${waiting === 1 ? '' : 's'} saved, will send when back online.`;
  } else if (waiting) {
    text = `Sending ${waiting} tap${waiting === 1 ? '' : 's'}…`;
  }
  banner.textContent = text;
  banner.hidden = !text;
  banner.classList.toggle('bad', bad);
}

function render() {
  const q = loadQueue();
  renderBanner(q);
  renderTaps(q);
  if (!feed) {
    $('dv-cards').replaceChildren();
    $('dv-empty').hidden = true;
    return;
  }
  const r = feed.resource;
  document.title = `${r.name} — driver`;
  $('dv-name').textContent = r.label ? `${r.name} (${r.label})` : r.name;
  // The crew's own name and vehicle, if net control set them (what riders are told to look for).
  const who = [r.driver_name, r.vehicle_desc].filter(Boolean).join(' · ');
  $('dv-driver').textContent = who ? `Driver: ${who}` : '';
  $('dv-driver').hidden = !who;
  const seats = $('dv-seats');
  seats.textContent = seatsText(r);
  seats.classList.toggle('over', r.seats_total != null && r.seats_used > r.seats_total);
  $('dv-event').textContent = feed.event.name;
  $('dv-asof').textContent = `as of ${clock(feed.as_of)}`;
  const nc = $('dv-nc');
  nc.hidden = !feed.event.net_control_phone;
  if (feed.event.net_control_phone) {
    nc.href = `tel:${feed.event.net_control_phone.replace(/[^\d+]/g, '')}`;
    nc.textContent = `Call us: ${feed.event.net_control_phone}`;
  }

  // Re-rendering replaces the note boxes, so keep focus and caret in the one being typed in.
  const active = document.activeElement;
  const focusCard = active?.dataset?.card;
  const caret = focusCard ? [active.selectionStart, active.selectionEnd] : null;
  $('dv-cards').replaceChildren(...feed.cards.map((c) => renderCard(c, q)));
  $('dv-empty').hidden = feed.cards.length > 0;
  if (focusCard) {
    const box = document.querySelector(`textarea[data-card="${focusCard}"]`);
    if (box) { box.focus(); box.setSelectionRange(...caret); }
  }
}

// --- start -----------------------------------------------------------------------------------

window.addEventListener('online', () => { clearTimeout(retryTimer); flush(); poll(); });
document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
setInterval(poll, POLL_MS);
setInterval(() => renderBanner(loadQueue()), 5000);
render();
poll();
