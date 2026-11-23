// The operator map: routes, markers, resources, open-card pins, breadcrumbs, unassigned trackers.
// Rendering of routes/markers/resources comes from the shared /shared/js/maplayers.js; this module
// adds the operator-only features on top.
//
//   mountMap(rootElement, { store })  -> { map, invalidate(), panel, destroy() }

import { get, patch } from '/static/js/api.js';
import { h, clear, toast, errorToast, ageShort, ageMin, fmtCoords } from '/static/js/util.js';
import {
  cardIcon, cardTypeLabel, STATUS_LABEL, subtypeShort, isSnoozed, truncate,
} from '/static/js/consts.js';
import { createCardPanel } from '/static/js/cardpanel.js';
import { installMapMenu, markerPopup, confirmMoveMarker } from '/static/js/mapmenu.js';
import { createSearchBox } from '/static/js/search.js';
import { openDialog } from '/static/js/ui.js';
import { operatorName } from '/static/js/resname.js';
import { openCardModal } from '/static/js/cardmodal.js';
import {
  addBaseLayer, createMapLayers, pinIcon, popupRows, ageText, resourceGlyph, headingText,
} from '/shared/js/maplayers.js';

const PIN_COLOR = { requested: '#d98200', assigned: '#1d6fb8', in_route: '#2e8b57' };
const MEDICAL_RED = '#c62828';
const TRAIL_MINUTES = 30;

export function mountMap(root, { store }) {
  const mapEl = h('div.mapel');
  const panelHost = h('div.panelhost');
  const trackerPanel = h('div.trackerpanel', { hidden: true });
  const wrap = h('div.mapwrap', null, mapEl, trackerPanel, panelHost);
  root.append(wrap);

  const map = L.map(mapEl, { zoomControl: true }).setView([39.5, -98.35], 4);
  addBaseLayer(L, map);
  const layers = createMapLayers(L, map, { units: store.units() });
  let fitted = false;
  const panel = createCardPanel(store, panelHost);
  installMapMenu(L, map, store, wrap);

  // --- resources -------------------------------------------------------------------------------
  const trails = new Map(); // resource id -> {line, enabled}
  const pins = new Map(); // card id -> L.Marker

  function isStale(r) {
    const min = store.state.event?.settings?.stale_tracker_min ?? 10;
    return !r.last_seen_at || ageMin(r.last_seen_at) > min;
  }

  const toPublic = (r) => ({
    id: r.id, name: r.name, type: r.type, label: r.label, lat: r.last_lat, lon: r.last_lon,
    last_seen_at: r.last_seen_at, stale: isStale(r), seats_total: r.seats_total, seats_used: r.seats_used,
    course: r.last_course, speed_mps: r.last_speed,
  });

  function resourcePopup(pub) {
    const r = store.state.resources.get(pub.id) || pub;
    const u = store.units();
    const trackers = store.state.trackers
      ? [...store.state.trackers.values()].filter((t) => t.resource_id === r.id) : [];
    const lastTracker = trackers.find((t) => t.id === r.last_tracker_id);
    const speed = r.last_speed != null
      ? (u === 'km' ? `${(r.last_speed * 3.6).toFixed(0)} km/h` : `${(r.last_speed * 2.23694).toFixed(0)} mph`)
      : null;
    const rows = [
      ['Type', r.type + (r.label ? ` · ${r.label}` : '')],
      ['Driver', r.driver_name || null],
      ['Vehicle', r.vehicle_desc || null],
      ['Status', r.status.replace('_', ' ')],
      ['Last seen', ageText(r.last_seen_at)],
      ['Source', lastTracker ? `${lastTracker.source_kind} (${lastTracker.identifier})` : null],
      ['Speed', speed],
      ['Heading', headingText(toPublic(r), u)],
      ['Trackers', trackers.length ? trackers.map((t) => `${t.identifier} (${ageShort(t.last_seen_at)} ago)`).join(', ') : 'none'],
    ];
    if (r.seats_total != null) rows.push(['Seats', `${r.seats_used}/${r.seats_total}`]);
    const nearest = h('span', { style: { whiteSpace: 'pre-line' } }, '…');
    rows.push(['Nearest route', nearest]);
    const node = popupRows(r.name, rows);
    if (isStale(r)) node.append(h('div.ml-stale', null, 'Stale: no recent position'));
    const cards = r.assigned_card_ids.map((id) => store.state.cards.get(id)).filter(Boolean);
    if (cards.length) {
      node.append(h('div.popup-cards', null, h('b', null, 'Assigned cards'),
        h('ul', null, cards.map((c) => h('li', null,
          h('a', { href: '#', onclick: (e) => { e.preventDefault(); panel.show(c.id); } }, `#${c.number}`),
          ` ${cardTypeLabel(c)}`, c.bib && ` · bib ${c.bib}`, c.recipient && ` · to ${c.recipient}`,
          c.type === 'supply' && c.requester_name && ` · ${c.requester_name}`)))));
    }
    const trailChk = h('input', { type: 'checkbox', checked: !!trails.get(r.id)?.enabled,
      onchange: (e) => setTrail(r.id, e.target.checked) });
    node.append(h('label.check', null, trailChk, ` Trail (last ${TRAIL_MINUTES} min)`));
    if (r.last_lat != null) {
      get(`/api/geo/locate?lat=${r.last_lat}&lon=${r.last_lon}`).then((found) => {
        nearest.textContent = found.length
          ? found.slice(0, 4).map((c) => `${c.route_name} ${u} ${c.mile.toFixed(1)}`).join('\n') : 'off route';
      }, () => { nearest.textContent = 'unavailable'; });
    }
    return node;
  }

  function renderResources() {
    layers.setResources(store.resourcesList().map(toPublic), { popup: resourcePopup });
  }

  // --- breadcrumb trails -----------------------------------------------------------------------
  async function setTrail(id, on) {
    let t = trails.get(id);
    if (!on) {
      if (t) { t.enabled = false; map.removeLayer(t.line); }
      return;
    }
    if (!t) { t = { line: L.polyline([], { color: '#222', weight: 3, dashArray: '2 6', opacity: 0.8 }), enabled: true }; trails.set(id, t); }
    t.enabled = true;
    try {
      const rows = await get(`/api/resources/${id}/positions?minutes=${TRAIL_MINUTES}`);
      t.line.setLatLngs(rows.map((p) => [p.lat, p.lon]));
      t.line.addTo(map);
    } catch (e) { errorToast(e); }
  }

  function extendTrails(r) {
    const t = trails.get(r?.id);
    if (!t?.enabled || r.last_lat == null) return;
    const pts = t.line.getLatLngs();
    const last = pts[pts.length - 1];
    if (!last || last.lat !== r.last_lat || last.lng !== r.last_lon) t.line.addLatLng([r.last_lat, r.last_lon]);
  }

  // --- markers & routes ------------------------------------------------------------------------
  function renderMarkers() {
    layers.setMarkers([...store.state.markers.values()], {
      popup: (m) => markerPopup(map, m),
      draggable: true,
      onMoved: (m, latlng, revert) => confirmMoveMarker(m, latlng, revert),
    });
  }

  function renderRoutes() {
    layers.setUnits(store.units()); // miles <-> km changes the tick spacing
    layers.setRoutes(store.state.routes.map((r) => ({
      id: r.id, name: r.name, color: r.color, visible: r.visible, geometry: r.geometry,
    })));
    if (!fitted && store.state.routes.length) fitted = layers.fitToRoutes();
  }

  // --- open card pins --------------------------------------------------------------------------
  // Operator map only (the volunteer map shows no cards): each pin carries a compact label —
  // SAG: the bib (or "#14"); Traffic: "To: …"; Supply: the requester — and a tooltip (hover, or
  // tap on touch) computed each time it opens. Medical and Emergency pins and labels are red.
  const urgent = (c) => c.is_medical || c.subtype === 'ride.medical' || c.precedence === 'emergency';

  function pinLabel(c) {
    if (c.type === 'sag') return c.bib || `#${c.number}`;
    if (c.type === 'traffic' && c.recipient) return `To: ${truncate(c.recipient, 18)}`;
    if (c.type === 'supply' && c.requester_name) return truncate(c.requester_name, 18);
    return `#${c.number}`;
  }

  function cardPinIcon(c) {
    const label = pinLabel(c);
    const red = urgent(c);
    const base = pinIcon(L, { color: red ? MEDICAL_RED : PIN_COLOR[c.status], text: label === `#${c.number}` ? '' : String(c.number) });
    const wrapEl = h('div.cardpin' + (isSnoozed(c) ? '.snoozed' : ''), null,
      base.options.html, h('span.cardpin-label' + (red ? '.red' : ''), null, label));
    return L.divIcon({ className: 'ml-ico', html: wrapEl, iconSize: [26, 26], iconAnchor: [13, 26] });
  }

  function pinTooltip(id) {
    const c = store.state.cards.get(id);
    if (!c) return '';
    const waiting = `waiting ${ageShort(c.created_at)}`;
    const status = STATUS_LABEL[c.status] + (isSnoozed(c) ? ' · snoozed' : '');
    let lines;
    if (c.type === 'sag') {
      lines = [
        h('b', null, c.bib ? `Bib ${c.bib}` : `#${c.number} (no bib)`),
        waiting,
        subtypeShort(c.subtype) || 'SAG request',
      ];
    } else if (c.type === 'traffic') {
      lines = [
        h('b', null, `#${c.number} Traffic${c.recipient ? ` to ${c.recipient}` : ''}`),
        c.precedence && c.precedence !== 'routine' && h('span', { style: { color: MEDICAL_RED, fontWeight: 700 } }, c.precedence.toUpperCase()),
        c.description && truncate(c.description, 80),
        waiting,
      ];
    } else if (c.type === 'supply') {
      lines = [
        h('b', null, `#${c.number} Supply${c.requester_name ? ` · ${c.requester_name}` : ''}`),
        c.description && truncate(c.description, 80),
        waiting,
      ];
    } else {
      lines = [h('b', null, `#${c.number} ${cardTypeLabel(c)}`), c.description && truncate(c.description, 80), waiting];
    }
    return h('div.cardtip', null, `${cardIcon(c)} `, lines.filter(Boolean).flatMap((x, i) => (i ? [h('br'), x] : [x])),
      h('br'), h('small', null, status), c.is_medical && [' ', h('span.badge.medical', null, 'MEDICAL')]);
  }

  function renderPins() {
    const seen = new Set();
    for (const c of store.cardsList()) {
      if (c.status === 'complete' || c.lat == null) continue;
      seen.add(c.id);
      const icon = cardPinIcon(c);
      const z = urgent(c) ? 900 : isSnoozed(c) ? 100 : 300;
      let m = pins.get(c.id);
      if (!m) {
        m = L.marker([c.lat, c.lon], { icon, zIndexOffset: z, keyboard: false });
        m.on('click', () => panel.show(c.id));
        // A function: Leaflet re-evaluates it every time the tooltip opens ("waiting" stays right).
        m.bindTooltip(() => pinTooltip(c.id), { direction: 'top', offset: [0, -24] });
        m.addTo(map);
        pins.set(c.id, m);
      } else {
        m.setLatLng([c.lat, c.lon]);
        m.setIcon(icon);
        m.setZIndexOffset(z);
        if (m.isTooltipOpen()) m.getTooltip().update();
      }
    }
    for (const [id, m] of pins) {
      if (!seen.has(id)) { map.removeLayer(m); pins.delete(id); }
    }
  }
  // Keep an open tooltip's "waiting" time live, and snoozed pins un-dimming on time.
  const pinTick = setInterval(() => { if (!document.hidden && pins.size) renderPins(); }, 15000);

  // --- unassigned trackers panel ---------------------------------------------------------------
  const trackerBtn = h('button.trackerbtn', { type: 'button', onclick: () => setTrackerPanel(trackerPanel.hidden) }, 'Unassigned trackers');
  const TrackerControl = L.Control.extend({
    onAdd() {
      const c = L.DomUtil.create('div', 'leaflet-bar trackercontrol');
      c.append(trackerBtn);
      L.DomEvent.disableClickPropagation(c);
      return c;
    },
  });
  new TrackerControl({ position: 'topright' }).addTo(map);

  // Panel open => a marker for every unassigned tracker with a position. Panel closed => only the
  // ones the operator pinned ("Pin" button). Markers are created once and updated in place.
  const trkMarkers = new Map(); // tracker id -> L.Marker
  const pinnedTrackers = new Set(); // tracker ids kept on the map when the panel is closed
  const trackerIcon = L.divIcon({ className: 'trkpin', html: '<span>?</span>', iconSize: [22, 22], iconAnchor: [11, 11] });

  function trackerTip(t) {
    return `${t.identifier} · ${t.source_kind} · heard ${t.last_seen_at ? `${ageShort(t.last_seen_at)} ago` : 'never'}`;
  }

  function setHighlight(id, on) {
    const el = trkMarkers.get(id)?.getElement();
    if (el) el.classList.toggle('hl', on);
  }

  function syncTrackerMarkers(unassigned) {
    const open = !trackerPanel.hidden;
    const want = new Set();
    for (const t of unassigned) {
      if (t.last_lat == null || t.last_lon == null) continue;
      if (!open && !pinnedTrackers.has(t.id)) continue;
      want.add(t.id);
      const m = trkMarkers.get(t.id);
      if (m) {
        m.setLatLng([t.last_lat, t.last_lon]);
        m.setTooltipContent(trackerTip(t));
      } else {
        trkMarkers.set(t.id, L.marker([t.last_lat, t.last_lon], { icon: trackerIcon, zIndexOffset: 500, keyboard: false })
          .bindTooltip(trackerTip(t), { direction: 'top', offset: [0, -12] })
          .on('click', () => openTrackerAssign(t.id)).addTo(map));
      }
    }
    for (const [id, m] of trkMarkers) {
      if (!want.has(id)) { map.removeLayer(m); trkMarkers.delete(id); }
    }
    for (const id of [...pinnedTrackers]) { // assigned / deleted trackers drop their pin
      const t = store.state.trackers.get(id);
      if (!t || t.resource_id != null) pinnedTrackers.delete(id);
    }
  }

  function zoomToTracker(t) {
    const m = trkMarkers.get(t.id);
    if (!m) return;
    map.setView([t.last_lat, t.last_lon], Math.max(map.getZoom(), 14));
    setHighlight(t.id, true);
    setTimeout(() => setHighlight(t.id, false), 2500);
  }

  const naturalCmp = (a, b) => String(a.identifier).localeCompare(String(b.identifier), undefined, { numeric: true, sensitivity: 'base' });

  // Panel skeleton, built once; rows are reused and patched in place, keyed by tracker id.
  const trkList = h('ul');
  const trkEmpty = h('p.hint', null, 'Every heard tracker is assigned.');
  trackerPanel.append(
    h('header', null, h('b', null, 'Heard, not mapped to a resource'),
      h('button.icon', { type: 'button', onclick: () => setTrackerPanel(false), 'aria-label': 'Close' }, '×')),
    trkEmpty, trkList);
  const trkRows = new Map(); // tracker id -> row record
  let resKey = null; // signature of the resource options currently in the selects

  function setTrackerPanel(open) {
    trackerPanel.hidden = !open;
    renderTrackers();
  }

  function fillOptions(row, resources) {
    const sel = row.sel;
    const prev = sel.value;
    sel.replaceChildren(h('option', { value: '' }, 'Assign to…'),
      ...resources.map((r) => h('option', { value: r.id }, r.name)));
    if (resources.some((r) => String(r.id) === prev)) sel.value = prev;
    row.optKey = resKey;
  }

  function makeRow(t, resources) {
    const row = { id: t.id, optKey: null };
    row.name = h('strong', null, t.identifier);
    row.src = h('small');
    row.age = h('small');
    row.pos = h('button', { type: 'button', onclick: () => {
      const cur = store.state.trackers.get(t.id);
      if (!cur) return;
      if (pinnedTrackers.has(t.id)) pinnedTrackers.delete(t.id); else pinnedTrackers.add(t.id);
      renderTrackers();
      if (cur.last_lat != null) zoomToTracker(cur);
    }, title: 'Keep this marker on the map after the panel is closed' });
    row.zoom = h('button', { type: 'button', onclick: () => {
      const cur = store.state.trackers.get(t.id);
      if (cur && cur.last_lat != null) zoomToTracker(cur);
    } }, 'Zoom');
    row.sel = h('select');
    row.sel.addEventListener('blur', () => { if (row.dirty) { row.dirty = false; fillOptions(row, currentResources()); } });
    row.li = h('li', null,
      h('div', null, row.name, ' ', row.src, ' · ', row.age),
      h('div.assign', null, row.zoom, row.pos, row.sel,
        h('button', { type: 'button', onclick: async () => {
          if (!row.sel.value) return;
          try { await assignTracker(t.id, Number(row.sel.value)); } catch (e) { errorToast(e); }
        } }, 'Assign')));
    // Clicking the row (but not one of its controls) opens the assign prompt.
    row.li.classList.add('clickable');
    row.li.tabIndex = 0;
    row.li.title = 'Click to assign this tracker to a resource';
    row.li.addEventListener('click', (e) => {
      if (e.target.closest('button, select, option, input, a')) return;
      openTrackerAssign(t.id);
    });
    row.li.addEventListener('keydown', (e) => {
      if (e.target === row.li && e.key === 'Enter') { e.preventDefault(); openTrackerAssign(t.id); }
    });
    row.li.addEventListener('mouseenter', () => setHighlight(t.id, true));
    row.li.addEventListener('mouseleave', () => setHighlight(t.id, false));
    fillOptions(row, resources);
    return row;
  }

  const currentResources = () => store.resourcesList().sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));

  /** The one API call that maps a tracker to a resource (panel Assign button and the prompt). */
  const assignTracker = (trackerId, resourceId) => patch(`/api/trackers/${trackerId}`, { resource_id: resourceId });

  // --- assign prompt: click an unassigned tracker (marker or panel row) ---------------------------
  let trkDlg = null; // { id, close }

  function openTrackerAssign(id) {
    const t = store.state.trackers.get(id);
    if (!t || t.resource_id != null) return;
    trkDlg?.close();
    let chosen = null;
    let busy = false;
    const items = new Map(); // resource id -> button
    const resources = store.resourcesList().sort((a, b) =>
      (a.type === 'sag' ? 0 : 1) - (b.type === 'sag' ? 0 : 1) || a.name.localeCompare(b.name, undefined, { numeric: true }));
    const err = h('p.error', { role: 'alert', hidden: true });
    const assignBtn = h('button.primary', { type: 'button', disabled: true, onclick: () => submit() }, 'Assign');

    function choose(rid) {
      chosen = rid;
      for (const [k, b] of items) { b.classList.toggle('sel', k === rid); b.setAttribute('aria-checked', String(k === rid)); }
      assignBtn.disabled = busy || chosen == null;
    }
    async function submit() {
      if (chosen == null || busy) return;
      const r = store.state.resources.get(chosen);
      busy = true;
      assignBtn.disabled = true;
      err.hidden = true;
      try {
        await assignTracker(id, chosen);
        toast(`${t.identifier} assigned to ${r?.name ?? 'resource'}`);
        dlg.close();
      } catch (e) {
        err.textContent = e?.message || String(e);
        err.hidden = false;
      } finally {
        busy = false;
        assignBtn.disabled = chosen == null;
      }
    }

    const list = h('div.assign-list', { role: 'radiogroup', 'aria-label': 'Resources' });
    for (const r of resources) {
      const b = h('button.assign-btn', {
        type: 'button', role: 'radio', 'aria-checked': 'false',
        onclick: () => choose(r.id),
        ondblclick: () => { choose(r.id); submit(); },
      },
      h('span.glyph', null, resourceGlyph(r.type)),
      h('strong', null, operatorName(r)),
      h('span.muted', null, r.type),
      h('span.pill.' + r.status, null, String(r.status).replace('_', ' ')));
      items.set(r.id, b);
      list.append(h('div.assign-item', null, b));
    }
    if (!resources.length) list.append(h('p.hint', null, 'No resources yet.'));
    list.addEventListener('keydown', (e) => {
      if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
      const btns = [...items.values()];
      const i = btns.indexOf(document.activeElement);
      if (i < 0) return;
      e.preventDefault();
      const n = btns[Math.max(0, Math.min(btns.length - 1, i + (e.key === 'ArrowDown' ? 1 : -1)))];
      n.focus();
      choose([...items.keys()][btns.indexOf(n)]);
    });

    const dlg = openDialog({
      title: 'Assign tracker',
      onClose: () => { if (trkDlg?.id === id) trkDlg = null; },
      content: [
        h('p', null, h('strong', null, t.identifier), ` · ${t.source_kind} · heard ${t.last_seen_at ? `${ageShort(t.last_seen_at)} ago` : 'never'}`),
        list,
        err,
        h('p.hint', null, h('a', { href: '/admin#resources' }, 'Create new resource…')),
        h('div.actions', null, assignBtn, h('button', { type: 'button', onclick: () => dlg.close() }, 'Cancel')),
      ],
    });
    dlg.el.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); submit(); }
    });
    trkDlg = { id, close: () => dlg.close() };
    items.values().next().value?.focus();
  }

  function renderTrackers() {
    const list = [...store.state.trackers.values()].filter((t) => t.resource_id == null).sort(naturalCmp);
    trackerBtn.textContent = `Unassigned trackers (${list.length})`;
    syncTrackerMarkers(list);
    if (trkDlg && store.state.trackers.get(trkDlg.id)?.resource_id != null) trkDlg.close(); // assigned elsewhere
    if (trackerPanel.hidden) return;
    const resources = currentResources();
    const key = resources.map((r) => `${r.id}:${r.name}`).join('|');
    const optsChanged = key !== resKey;
    resKey = key;
    const ids = new Set(list.map((t) => t.id));
    for (const [id, row] of trkRows) {
      if (!ids.has(id)) { row.li.remove(); trkRows.delete(id); }
    }
    list.forEach((t, i) => {
      let row = trkRows.get(t.id);
      if (!row) { row = makeRow(t, resources); trkRows.set(t.id, row); }
      else if (optsChanged) {
        if (document.activeElement === row.sel) row.dirty = true; else fillOptions(row, resources);
      }
      const set = (el, txt) => { if (el.textContent !== txt) el.textContent = txt; };
      set(row.name, t.identifier);
      set(row.src, t.source_kind);
      set(row.age, t.last_seen_at ? `${ageShort(t.last_seen_at)} ago` : 'never');
      const has = t.last_lat != null;
      row.zoom.hidden = !has;
      row.pos.hidden = !has;
      set(row.pos, pinnedTrackers.has(t.id) ? 'Unpin' : 'Pin');
      if (trkList.children[i] !== row.li) trkList.insertBefore(row.li, trkList.children[i] || null);
    });
    trkEmpty.hidden = list.length > 0;
  }

  // --- search box (T20) ------------------------------------------------------------------------
  // Choosing a result pans there and drops a temporary pin offering "Create action item here".
  let searchPin = null;
  function clearSearchPin() { if (searchPin) { map.removeLayer(searchPin); searchPin = null; } }

  function showSearchResult(r) {
    if (r.lat == null || r.lon == null) { toast('That result has no map position.', 'warn'); return; }
    clearSearchPin();
    map.setView([r.lat, r.lon], Math.max(map.getZoom(), 15));
    const node = h('div.ml-popup', null,
      h('h4', null, r.label),
      r.detail && h('p', null, r.detail),
      h('small', null, fmtCoords(r.lat, r.lon)),
      h('div.popup-actions', null,
        h('button.primary', { type: 'button', onclick: () => { clearSearchPin(); openCardModal(store, { location: { lat: r.lat, lon: r.lon } }); } }, 'Create action item here'),
        h('button', { type: 'button', onclick: clearSearchPin }, 'Remove pin')));
    searchPin = L.marker([r.lat, r.lon], { zIndexOffset: 1000, title: r.label }).addTo(map).bindPopup(node, { minWidth: 200 }).openPopup();
    if (r.card_id != null) panel.show(r.card_id);
  }

  const searchBox = createSearchBox({ onPick: showSearchResult });
  const SearchControl = L.Control.extend({
    onAdd() {
      const c = L.DomUtil.create('div', 'searchcontrol');
      c.append(searchBox.el);
      L.DomEvent.disableClickPropagation(c);
      L.DomEvent.disableScrollPropagation(c);
      return c;
    },
  });
  new SearchControl({ position: 'topleft' }).addTo(map);

  // --- wiring ----------------------------------------------------------------------------------
  const offs = [
    store.on('routes', renderRoutes),
    store.on('event', () => { renderRoutes(); renderResources(); renderPins(); }),
    store.on('resources', (r) => { renderResources(); extendTrails(r); renderTrackers(); }),
    store.on('markers', renderMarkers),
    store.on('cards', renderPins),
    store.on('trackers', renderTrackers),
  ];
  const staleTimer = setInterval(() => { if (!document.hidden) renderResources(); }, 30000);

  renderRoutes(); renderMarkers(); renderResources(); renderPins(); renderTrackers();

  return {
    map,
    panel,
    invalidate: () => map.invalidateSize(),
    destroy() { offs.forEach((o) => o()); trkMarkers.clear(); clearInterval(staleTimer); clearInterval(pinTick); map.remove(); root.replaceChildren(); },
  };
}
