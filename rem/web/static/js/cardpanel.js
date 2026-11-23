// Card detail side panel (timeline + add-note) and the resource assign picker.
// Shared by the board and the map (clicking a card pin opens the same panel).

import { get, post } from '/static/js/api.js';
import { h, clear, toast, errorToast, ageShort, ageMin, fmtTime } from '/static/js/util.js';
import { openDialog } from '/static/js/ui.js';
import {
  STATUS_LABEL, cardIcon, cardTypeLabel, RESOLUTIONS, PRECEDENCES, TYPE_FORM, isSnoozed, countdown,
} from '/static/js/consts.js';
import { openCardModal } from '/static/js/cardmodal.js';
import {
  resourceGlyph, addBaseLayer, createMapLayers, pinIcon, haversine, unitMeters,
} from '/shared/js/maplayers.js';
import { operatorName, operatorExtra } from '/static/js/resname.js';

// --- assign picker ------------------------------------------------------------------------------

function seatsText(r) {
  return r.seats_total != null ? `${r.seats_used}/${r.seats_total} seats` : null;
}

/** Choose a resource for `card`. Resolves true if something was assigned. */
export function openAssignPicker(store, card) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (v) => { done = true; dlg.close(); resolve(v); };
    const seatsNeeded = card.subtype && card.subtype.startsWith('ride.') ? card.party_size : 0;

    async function pick(resourceId) {
      try {
        const res = await post(`/api/cards/${card.id}/assign`, { resource_id: resourceId });
        for (const w of res.warnings || []) toast(w, 'warn');
        store.applyCard(res);
        finish(true);
      } catch (e) {
        errorToast(e);
      }
    }

    const list = h('div.assign-list');
    const mapEl = h('div.assign-map');
    const mapNote = h('div.assign-map-note', { hidden: true }, 'No location on this card');
    const hasCardPos = card.lat != null && card.lon != null;
    const rows = new Map(); // resource id -> row element
    let map = null;
    let layers = null;
    let fitted = false;
    let hl = null; // highlighted resource id (hover/focus on either side)
    let cardPin = null;

    const stale = (r) => !r.last_seen_at
      || ageMin(r.last_seen_at) > (store.state.event?.settings?.stale_tracker_min ?? 10);
    const hasPos = (r) => r.last_lat != null && r.last_lon != null;
    const distText = (r) => {
      if (!hasCardPos || !hasPos(r)) return null;
      const u = store.units();
      const d = haversine([card.lat, card.lon], [r.last_lat, r.last_lon]) / unitMeters(u);
      return `${d.toFixed(d < 10 ? 1 : 0)} ${u === 'km' ? 'km' : 'mi'}`;
    };

    function applyHighlight() {
      for (const [id, el] of rows) el.classList.toggle('hl', id === hl);
      if (!layers) return;
      for (const r of store.resourcesList()) {
        const m = layers.getResourceMarker(r.id);
        if (!m) continue;
        const root = m.getElement()?.querySelector('.ml-res');
        root?.classList.toggle('hl', r.id === hl);
        root?.classList.toggle('cur', r.id === card.assigned_resource_id);
        m.setZIndexOffset(r.id === hl ? 1500 : r.id === card.assigned_resource_id ? 1000 : 500);
      }
    }
    function setHl(id) { if (hl !== id) { hl = id; applyHighlight(); } }

    function cardPinIcon() {
      const red = card.is_medical || card.subtype === 'ride.medical' || card.precedence === 'emergency';
      const label = card.type === 'sag' ? (card.bib || `#${card.number}`) : `#${card.number}`;
      const base = pinIcon(L, { color: red ? '#c62828' : '#1d6fb8', text: '' });
      const wrapEl = h('div.cardpin', null, base.options.html, h('span.cardpin-label' + (red ? '.red' : ''), null, label));
      return L.divIcon({ className: 'ml-ico', html: wrapEl, iconSize: [26, 26], iconAnchor: [13, 26] });
    }

    function renderMap() {
      if (!map) return;
      layers.setRoutes(store.state.routes.map((r) => ({
        id: r.id, name: r.name, color: r.color, visible: r.visible, geometry: r.geometry,
      })));
      const res = store.resourcesList().filter(hasPos);
      layers.setResources(res.map((r) => ({
        id: r.id, name: r.name, type: r.type, label: r.name, lat: r.last_lat, lon: r.last_lon,
        last_seen_at: r.last_seen_at, stale: stale(r), seats_total: r.seats_total, seats_used: r.seats_used,
        course: r.last_course, speed_mps: r.last_speed,
      })), { onClick: (r) => { if (r.id !== card.assigned_resource_id) pick(r.id); } });
      for (const r of res) {
        const m = layers.getResourceMarker(r.id);
        if (!m || m._assignWired) continue;
        m._assignWired = true;
        m.unbindPopup();
        m.on('mouseover', () => setHl(r.id));
        m.on('mouseout', () => setHl(null));
      }
      if (!fitted) {
        fitted = true;
        const pts = res.map((r) => [r.last_lat, r.last_lon]);
        if (hasCardPos) pts.push([card.lat, card.lon]);
        if (pts.length > 1) map.fitBounds(L.latLngBounds(pts), { padding: [30, 30], maxZoom: 16 });
        else if (pts.length === 1) map.setView(pts[0], 14);
        else if (!layers.fitToRoutes()) map.setView([39.5, -98.35], 4);
      }
      applyHighlight();
    }

    function initMap() {
      if (!mapEl.isConnected || typeof L === 'undefined') return;
      map = L.map(mapEl, { zoomControl: true });
      addBaseLayer(L, map);
      layers = createMapLayers(L, map, { units: store.units(), layerControl: false });
      if (hasCardPos) {
        cardPin = L.marker([card.lat, card.lon], { icon: cardPinIcon(), zIndexOffset: 2000, keyboard: false }).addTo(map);
      } else {
        mapNote.hidden = false;
      }
      map.invalidateSize();
      renderMap();
      setTimeout(() => { map?.invalidateSize(); }, 250);
    }

    const render = () => {
      clear(list);
      rows.clear();
      const resources = store.resourcesList().sort((a, b) =>
        (a.type === 'sag' ? 0 : 1) - (b.type === 'sag' ? 0 : 1) || a.name.localeCompare(b.name, undefined, { numeric: true }));
      for (const r of resources) {
        const cards = r.assigned_card_ids.map((id) => store.state.cards.get(id)).filter(Boolean);
        const over = r.seats_total != null && r.seats_used > r.seats_total;
        // Keep this a real boolean: seatsNeeded is 0 for seatless cards, and a bare 0 would be
        // rendered as the text "0" by `(over || wouldOver) && h(...)` below.
        const wouldOver = r.seats_total != null && seatsNeeded > 0
          && r.seats_used + seatsNeeded > r.seats_total && r.id !== card.assigned_resource_id;
        const item = h('div.assign-item' + (over ? '.over' : '') + (r.id === hl ? '.hl' : ''), {
          onmouseenter: () => setHl(r.id),
          onmouseleave: () => setHl(null),
          onfocusin: () => setHl(r.id),
          onfocusout: () => setHl(null),
        },
          h('button.assign-btn', { type: 'button', disabled: r.id === card.assigned_resource_id, onclick: () => pick(r.id) },
            h('span.glyph', null, resourceGlyph(r.type)),
            h('strong', null, r.name),
            operatorExtra(r) && h('span.muted', null, operatorExtra(r)),
            r.vehicle_desc && h('span.muted', null, ` · ${r.vehicle_desc}`),
            h('span.pill.' + r.status, null, r.status.replace('_', ' ')),
            seatsText(r) && h('span.pill.seats' + (over ? '.warn' : ''), null, seatsText(r)),
            h('span.muted', null, `seen ${r.last_seen_at ? ageShort(r.last_seen_at) + ' ago' : 'never'}`),
            distText(r) && h('span.pill.dist', { title: 'Straight-line distance from the card' }, distText(r)),
            r.id === card.assigned_resource_id && h('em', null, ' (current)')),
          (over || wouldOver) && h('div.warnline', null,
            over ? `Over capacity: ${r.seats_used}/${r.seats_total} seats`
              : `Adding ${seatsNeeded} would exceed capacity (${r.seats_used}/${r.seats_total})`),
          cards.length > 0 && h('ul.assigned', null, cards.map((c) =>
            h('li', null, `#${c.number} ${cardTypeLabel(c)}`, c.bib && ` · bib ${c.bib}`,
              c.recipient && ` · to ${c.recipient}`,
              c.type === 'supply' && c.requester_name && ` · ${c.requester_name}`,
              c.party_size > 1 && c.subtype?.startsWith('ride.') && ` · ${c.party_size} riders`))));
        rows.set(r.id, item);
        list.append(item);
      }
      if (!resources.length) list.append(h('p.hint', null, 'No resources yet. Add some in Admin.'));
    };
    render();
    const onResources = () => { render(); renderMap(); };
    const off = store.on('resources', onResources);

    const dlg = openDialog({
      title: `Assign #${card.number}`,
      onClose: () => {
        off();
        if (map) { map.remove(); map = null; layers = null; cardPin = null; }
        if (!done) resolve(false);
      },
      content: [
        h('div.assign-layout', null,
          h('div.assign-mapwrap', null, mapEl, mapNote),
          list),
        h('div.actions', null,
          card.assigned_resource_id != null && h('button', { type: 'button', onclick: () => pick(null) }, 'Unassign'),
          h('button', { type: 'button', onclick: () => finish(false) }, 'Cancel')),
      ],
    });
    dlg.el.classList.add('assign-dlg');
    initMap();
  });
}

/** Resolution picker for dropping a card on Complete. Resolves a resolution value or null. */
export function pickResolution(card) {
  return new Promise((resolve) => {
    let answered = false;
    const choose = (v) => { answered = true; dlg.close(); resolve(v); };
    const dlg = openDialog({
      title: `Close #${card.number}`,
      onClose: () => { if (!answered) resolve(null); },
      content: [
        h('p', null, 'How did this end?'),
        h('div.choices', null, RESOLUTIONS.map((r) =>
          h('button.choice', { type: 'button', onclick: () => choose(r.value) }, h('strong', null, r.label)))),
      ],
    });
  });
}

// --- snooze -------------------------------------------------------------------------------------

const SNOOZE_PRESETS = [5, 10, 15, 30];

async function sendSnooze(store, card, body) {
  const res = await post(`/api/cards/${card.id}/snooze`, body);
  store.applyCard(res);
  return res;
}

/** Wake a snoozed card now. */
export async function unsnoozeCard(store, card) {
  try { store.applyCard(await post(`/api/cards/${card.id}/unsnooze`, {})); } catch (e) { errorToast(e); }
}

/** Snooze `card` for a preset (5/10/15/30 min) or a custom time. Resolves true if snoozed. */
export function openSnoozePicker(store, card) {
  return new Promise((resolve) => {
    let done = false;
    const err = h('p.error', { role: 'alert' });
    const finish = (v) => { done = true; dlg.close(); resolve(v); };
    const go = async (body) => {
      err.textContent = '';
      try { await sendSnooze(store, card, body); finish(true); } catch (e) { err.textContent = e.detail || String(e); }
    };
    const minutesIn = h('input', { type: 'number', min: 1, max: 1440, placeholder: 'min', inputmode: 'numeric', 'aria-label': 'Minutes' });
    const timeIn = h('input', { type: 'time', 'aria-label': 'Until (local time)' });
    const custom = () => {
      const m = parseInt(minutesIn.value, 10);
      if (m > 0) return go({ minutes: m });
      if (timeIn.value) {
        // Local wall-clock time today; if it has already passed, tomorrow.
        const [hh, mm] = timeIn.value.split(':').map(Number);
        const until = new Date();
        until.setHours(hh, mm, 0, 0);
        if (until.getTime() <= Date.now()) until.setDate(until.getDate() + 1);
        return go({ until: until.toISOString() });
      }
      err.textContent = 'Enter minutes or a time.';
      return null;
    };
    const dlg = openDialog({
      title: `Snooze #${card.number}`,
      onClose: () => { if (!done) resolve(false); },
      content: [
        h('p.hint', null, 'The card stays in its column, dimmed at the bottom. When the time is up every board chimes and it comes back.'),
        h('div.snooze-presets', null, SNOOZE_PRESETS.map((m) =>
          h('button.choice', { type: 'button', onclick: () => go({ minutes: m }) }, h('strong', null, `${m} min`)))),
        h('form.snooze-custom', { onsubmit: (e) => { e.preventDefault(); custom(); } },
          'Custom: ', minutesIn, ' min, or until ', timeIn,
          h('button.primary', { type: 'submit' }, 'Snooze')),
        err,
        h('div.actions', null, h('button', { type: 'button', onclick: () => finish(false) }, 'Cancel')),
      ],
    });
  });
}

// --- the side panel -----------------------------------------------------------------------------

const PRECEDENCE_LABEL = Object.fromEntries(PRECEDENCES.map((p) => [p.value, p.label]));

function timelineText(e) {
  const d = e.data || {};
  const clock = (iso) => (iso ? new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '');
  switch (e.kind) {
    case 'created': return 'Created';
    case 'status': {
      const to = STATUS_LABEL[d.to] || d.to;
      const text = d.to === 'complete' ? `${to} (${d.resolution})` : `${STATUS_LABEL[d.from] || d.from} → ${to}`;
      return d.snooze_cleared ? `${text} (snooze cleared)` : text;
    }
    case 'snoozed': return `Snoozed ${d.minutes} min (until ${clock(d.until)})`;
    case 'unsnoozed': return 'Unsnoozed';
    case 'snooze_expired': return `Snooze ended${d.snoozed_by ? ` (snoozed by ${d.snoozed_by})` : ''}`;
    case 'assigned': return d.previous_resource_name
      ? `Reassigned from ${d.previous_resource_name} to ${d.resource_name}` : `Assigned to ${d.resource_name}`;
    case 'unassigned': return `Unassigned${d.resource_name ? ' from ' + d.resource_name : ''}`;
    case 'note': return d.text;
    case 'edited': return `Edited: ${Object.keys(d.changes || d).join(', ')}`;
    case 'located': return 'Location updated';
    default: return e.kind;
  }
}

/**
 * Show the panel for a card inside `host` (a positioned element). Returns {close, show(id)}.
 * opts.onClose is called when the user closes it.
 */
export function createCardPanel(store, host, { onClose } = {}) {
  const root = h('aside.cardpanel', { hidden: true });
  const view = h('div.panelview'); // re-rendered on every change
  // The note form lives outside `view` so typing (and focus) survive live updates.
  const noteIn = h('input', { type: 'text', placeholder: 'Add a note…', maxLength: 2000 });
  const noteForm = h('form.noteform', { onsubmit: addNote }, noteIn, h('button', { type: 'submit' }, 'Add'));
  root.append(view, noteForm);
  host.append(root);

  async function addNote(ev) {
    ev.preventDefault();
    const text = noteIn.value.trim();
    if (!text || cardId == null) return;
    noteIn.disabled = true;
    try { await post(`/api/cards/${cardId}/notes`, { text }); noteIn.value = ''; } catch (e) { errorToast(e); }
    noteIn.disabled = false;
    noteIn.focus();
  }
  let cardId = null;
  let timeline = [];
  let timelineFor = null;

  const tz = () => store.state.event?.timezone;

  function render() {
    clear(view);
    const c = store.state.cards.get(cardId);
    if (!c) { root.hidden = true; return; }
    root.hidden = false;
    const res = c.assigned_resource_id != null ? store.state.resources.get(c.assigned_resource_id) : null;
    const form = TYPE_FORM[c.type] || TYPE_FORM.other;
    const fact = (label, value) => value && [h('dt', null, label), h('dd', null, value)];
    const snoozed = isSnoozed(c);
    const open = c.status !== 'complete';
    view.append(
      h('header', null,
        h('h3', null, cardIcon(c), ` #${c.number} `,
          c.is_medical && h('span.badge.medical', null, 'MEDICAL'),
          c.precedence === 'emergency' && h('span.badge.emergency', null, 'EMERGENCY'),
          c.precedence === 'priority' && h('span.badge.priority', null, 'PRIORITY')),
        h('button.icon', { type: 'button', title: 'Close panel', onclick: close }, '×')),
      h('dl.facts', null,
        h('dt', null, 'Type'), h('dd', null, cardTypeLabel(c)),
        h('dt', null, 'Status'), h('dd', null, STATUS_LABEL[c.status] + (c.resolution ? ` (${c.resolution})` : '') +
          ` · ${ageShort(c.status_changed_at)}`),
        snoozed && [h('dt', null, 'Snoozed'), h('dd.snoozeline', null,
          `💤 ${countdown(c.snoozed_until)} left (until ${fmtTime(c.snoozed_until, tz())}${c.snoozed_by_callsign ? `, by ${c.snoozed_by_callsign}` : ''})`)],
        c.type === 'traffic' && [
          fact('To', c.recipient || '—'),
          fact('From', c.requester_name || '—'),
          fact('Precedence', PRECEDENCE_LABEL[c.precedence] || 'Routine'),
        ],
        c.type === 'supply' && fact('Requester', c.requester_name || '—'),
        c.type === 'sag' && c.requester_name && fact('Requested by', c.requester_name),
        fact('Bib', c.bib),
        c.subtype?.startsWith('ride.') && fact('Party', String(c.party_size)),
        c.callback_phone && fact('Phone', h('a', { href: `tel:${c.callback_phone}` }, c.callback_phone)),
        h('dt', null, 'Source'), h('dd', null, c.source),
        h('dt', null, 'Where'), h('dd', null, store.cardLocation(c) || '—'),
        h('dt', null, 'Assigned'), h('dd', null, res ? `${operatorName(res)}${res.seats_total != null ? ` (${res.seats_used}/${res.seats_total} seats)` : ''}` : '—'),
        c.description && [h('dt', null, c.type === 'sag' || c.type === 'other' ? 'Details' : form.desc), h('dd.desc', null, c.description)]),
      h('div.actions', null,
        h('button', { type: 'button', onclick: () => openCardModal(store, { card: c }) }, 'Edit'),
        open && h('button', { type: 'button', onclick: () => openAssignPicker(store, c) },
          c.assigned_resource_id != null ? 'Reassign…' : 'Assign…'),
        open && h('button', { type: 'button', onclick: () => openSnoozePicker(store, c) }, snoozed ? '💤 Snooze again…' : '💤 Snooze…'),
        open && snoozed && h('button', { type: 'button', onclick: () => unsnoozeCard(store, c) }, 'Unsnooze')),
      h('h4', null, 'Timeline'),
      h('ol.timeline', null, timelineFor === c.id ? timeline.map((e) =>
        h('li', null, h('time', null, fmtTime(e.at, tz())), ' ', h('b', null, e.user_callsign || e.data?.by || 'system'), ': ', timelineText(e))) : h('li.hint', null, 'Loading…')),
    );
  }

  async function loadTimeline(id) {
    try {
      const rows = await get(`/api/cards/${id}/timeline`);
      if (cardId === id) { timeline = rows; timelineFor = id; render(); }
    } catch (e) { errorToast(e); }
  }

  function close() {
    cardId = null;
    root.hidden = true;
    clear(view);
    noteIn.value = '';
    onClose?.();
  }

  store.on('cards', (c) => { if (cardId != null && (!c || c.id === cardId)) render(); });
  // Keep the snooze countdown roughly live while the panel is open.
  setInterval(() => {
    const c = cardId != null ? store.state.cards.get(cardId) : null;
    if (c && !document.hidden && c.snoozed_until) render();
  }, 5000);
  store.on('resources', () => { if (cardId != null) render(); });
  store.on('timeline', (d) => {
    if (d.card_id !== cardId || timelineFor !== cardId) return;
    if (!timeline.some((e) => e.id === d.entry.id)) timeline.push(d.entry);
    render();
  });

  return {
    show(id) {
      if (id !== cardId) { timeline = []; timelineFor = null; }
      cardId = id;
      render();
      loadTimeline(id);
    },
    close,
    get cardId() { return cardId; },
  };
}
