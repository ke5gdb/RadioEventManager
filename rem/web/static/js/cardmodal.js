// Create/edit card modal with the four-tab location picker (map, search, marker, route+mile).
//
//   const card = await openCardModal(store, { card });                 // edit
//   const card = await openCardModal(store, { location: {lat, lon} }); // create, location prefilled
//
// Resolves with the saved card (CardOut) or null if the user cancelled.
//
// The fields shown depend on the card type (consts.js TYPE_FORM, ARCHITECTURE §4 "Card types"):
// SAG: subtype, bib, party size, phone. Traffic: To, From, Message, Precedence. Supply: Requester
// (a rest-stop resource/marker or free text; picking one fills the location), Item & qty, phone.
// Other: description and phone. The free-text `description` is relabelled per type.

import { get, post, patch } from '/static/js/api.js';
import { h, toast, errorToast, fmtCoords } from '/static/js/util.js';
import { openDialog, chooseDialog } from '/static/js/ui.js';
import { createSearchBox } from '/static/js/search.js';
import {
  CARD_TYPES, SUBTYPES, SOURCES, PRECEDENCES, TYPE_FORM, MARKER_KIND_LABEL, isRide,
} from '/static/js/consts.js';
import { addBaseLayer, createMapLayers } from '/shared/js/maplayers.js';

const opt = (value, label, selected) => h('option', { value, selected: !!selected }, label);

/** Ask which route pass a card is on. Resolves the chosen candidate, or null. */
export function choosePass(store, candidates) {
  const u = store.units();
  return chooseDialog(
    'Which pass?',
    'This point is on more than one stretch of route. Pick the one the rider is on:',
    candidates.map((c) => ({
      value: c,
      label: `${c.route_name} · ${u} ${c.mile.toFixed(1)}`,
      hint: `${Math.round(c.offset_m)} m from the route`,
    })),
  );
}

export function candidateList(store, candidates, onPick, selectedKey) {
  const u = store.units();
  return h('div.candidates', null,
    h('div.hint', null, 'Which pass? This point is near several stretches of route:'),
    candidates.map((c) => {
      const key = `${c.route_id}:${c.mile.toFixed(2)}`;
      return h('label.radio', null,
        h('input', { type: 'radio', name: 'pass', checked: selectedKey === key, onchange: () => onPick(c, key) }),
        ` ${c.route_name} · ${u} ${c.mile.toFixed(1)} `, h('small', null, `(${Math.round(c.offset_m)} m off)`));
    }));
}

// --- location picker ------------------------------------------------------------------------------

function locationPicker(store, card, initial) {
  const state = {
    dirty: false,
    lat: card?.lat ?? initial?.lat ?? null,
    lon: card?.lon ?? initial?.lon ?? null,
    route_id: card?.route_id ?? null,
    route_mile_m: card?.route_mile_m ?? null,
    marker_id: card?.marker_id ?? null,
    pass: null, // chosen candidate
    candidates: [],
    mode: 'map',
  };
  const units = store.units();
  const summary = h('div.loc-summary');
  const passBox = h('div');
  const panels = {};
  let miniMap = null;
  let pin = null;

  function describe() {
    if (state.dirty && state.route_id != null && state.mileInput != null && state.lat == null) {
      const r = store.route(state.route_id);
      return `${r ? r.name : 'Route'} ${units} ${state.mileInput}`;
    }
    if (state.marker_id != null && store.state.markers.get(state.marker_id)) {
      return `Marker: ${store.state.markers.get(state.marker_id).name}`;
    }
    if (state.pass) return `${state.pass.route_name} ${units} ${state.pass.mile.toFixed(1)}`;
    if (!state.dirty && card) {
      const t = store.cardLocation({ ...card, location_text: null });
      if (t) return t;
    }
    if (state.lat != null) return fmtCoords(state.lat, state.lon);
    return 'No location set';
  }

  function refresh() {
    summary.textContent = 'Location: ' + describe();
    passBox.replaceChildren();
    if (state.candidates.length > 1) {
      const key = state.pass ? `${state.pass.route_id}:${state.pass.mile.toFixed(2)}` : null;
      passBox.append(candidateList(store, state.candidates, (c) => { state.pass = c; refresh(); }, key));
    }
  }

  async function resolveCandidates() {
    state.candidates = [];
    state.pass = null;
    if (state.lat == null) { refresh(); return; }
    try {
      const found = await get(`/api/geo/locate?lat=${state.lat}&lon=${state.lon}`);
      state.candidates = found;
      if (found.length === 1) state.pass = found[0];
    } catch { /* offline or no routes: the server resolves on save */ }
    refresh();
  }

  function placePin(lat, lon, pan = false) {
    if (!miniMap) return; // placed from state.lat when the map is created
    if (pin) pin.setLatLng([lat, lon]); else pin = L.marker([lat, lon]).addTo(miniMap);
    if (pan) miniMap.setView([lat, lon], Math.max(miniMap.getZoom(), 14));
  }

  function setPoint(lat, lon, extra = {}) {
    Object.assign(state, { dirty: true, lat, lon, route_id: null, route_mile_m: null, marker_id: null, mileInput: null }, extra);
    resolveCandidates();
  }

  // Tab: pick on map
  const mapEl = h('div.minimap');
  panels.map = h('div.tabpanel', null, h('p.hint', null, 'Click the map to place the pin.'), mapEl);
  function initMiniMap() {
    if (miniMap) { miniMap.invalidateSize(); return; }
    if (!mapEl.isConnected) return; // dialog not in the page yet; show() retries
    miniMap = L.map(mapEl, { zoomControl: true });
    addBaseLayer(L, miniMap);
    const layers = createMapLayers(L, miniMap, { units, layerControl: false });
    layers.setRoutes(store.state.routes);
    if (!layers.fitToRoutes()) miniMap.setView([39.5, -98.35], 4);
    if (state.lat != null) { placePin(state.lat, state.lon); miniMap.setView([state.lat, state.lon], 14); }
    miniMap.on('click', (e) => { placePin(e.latlng.lat, e.latlng.lng); setPoint(e.latlng.lat, e.latlng.lng); });
  }

  // Tab: search (same component as the map's search box)
  function pickResult(r) {
    if (r.marker_id != null || (r.kind === 'marker' && r.id != null)) {
      const id = r.marker_id ?? r.id;
      Object.assign(state, { dirty: true, marker_id: id, route_id: null, lat: null, lon: null, candidates: [], pass: null, mileInput: null });
      refresh();
    } else if (r.route_id != null && r.mile != null) {
      Object.assign(state, {
        dirty: true, route_id: r.route_id, mileInput: r.mile, marker_id: null, lat: null, lon: null,
        candidates: [], pass: null,
      });
      mileIn.value = r.mile; routeSel.value = r.route_id;
      refresh();
    } else if (r.lat != null && r.lon != null) {
      placePin(r.lat, r.lon, true);
      setPoint(r.lat, r.lon);
    }
  }
  const searchBox = createSearchBox({ onPick: pickResult });
  panels.search = h('div.tabpanel', null, searchBox.el);

  // Tab: marker
  const markerSel = h('select', null, opt('', '— choose a marker —', state.marker_id == null),
    [...store.state.markers.values()].map((m) =>
      opt(m.id, `${m.name} (${MARKER_KIND_LABEL[m.kind] || m.kind})`, m.id === state.marker_id)));
  function chooseMarker(id) {
    const m = store.state.markers.get(Number(id));
    if (!m) return;
    markerSel.value = String(m.id);
    Object.assign(state, {
      dirty: true, marker_id: m.id, route_id: null, mileInput: null, lat: m.lat, lon: m.lon,
    });
    resolveCandidates();
  }
  markerSel.addEventListener('change', () => { if (markerSel.value) chooseMarker(markerSel.value); });
  panels.marker = h('div.tabpanel', null,
    store.state.markers.size ? markerSel : h('p.hint', null, 'No markers yet. Right-click the map to add one.'));

  // Tab: route + mile
  const routeSel = h('select', null,
    store.state.routes.map((r) => opt(r.id, r.name, r.id === state.route_id)));
  const mileIn = h('input', { type: 'number', min: 0, step: 0.1, placeholder: `Mile (${units})`, inputmode: 'decimal' });
  if (card?.route_mile != null) mileIn.value = card.route_mile.toFixed(1);
  const applyRoute = () => {
    const mile = parseFloat(mileIn.value);
    if (!routeSel.value || Number.isNaN(mile)) return;
    Object.assign(state, {
      dirty: true, route_id: Number(routeSel.value), mileInput: mile, marker_id: null,
      lat: null, lon: null, candidates: [], pass: null, route_mile_m: null,
    });
    refresh();
  };
  routeSel.addEventListener('change', applyRoute);
  mileIn.addEventListener('input', applyRoute);
  panels.route = h('div.tabpanel', null,
    store.state.routes.length
      ? h('div.row', null, routeSel, mileIn)
      : h('p.hint', null, 'No routes loaded for this event.'));

  const TABS = [['map', 'Pick on map'], ['search', 'Search'], ['marker', 'Marker'], ['route', 'Route + mile']];
  const tabBar = h('div.tabs', { role: 'tablist' }, TABS.map(([key, label]) =>
    h('button', { type: 'button', role: 'tab', dataset: { tab: key }, onclick: () => show(key) }, label)));
  const body = h('div.tabbody', null, TABS.map(([key]) => panels[key]));
  function show(key) {
    state.mode = key;
    for (const b of tabBar.children) b.classList.toggle('active', b.dataset.tab === key);
    for (const [k, p] of Object.entries(panels)) p.hidden = k !== key;
    if (key === 'map') {
      // The dialog may still be getting laid out (or only now unhidden): size the map once it is.
      setTimeout(initMiniMap, 0);
      setTimeout(() => { if (!miniMap) initMiniMap(); miniMap?.invalidateSize(); }, 250);
    }
  }

  // New cards open on Pick on map. An existing card opens on the tab matching its location.
  function initialTab() {
    if (!card) return 'map';
    if (card.marker_id != null) return 'marker';
    if (card.route_id != null && card.route_mile_m != null) return 'route';
    return 'map';
  }
  show(initialTab());

  // A prefilled point (e.g. from the map's right-click menu): keep it and resolve the passes.
  if (!card && state.lat != null) { state.dirty = true; show('map'); resolveCandidates(); }
  refresh();

  return {
    el: h('div.locpicker', null, tabBar, body, summary, passBox),
    get dirty() { return state.dirty; },
    state,
    destroy() { miniMap?.remove(); miniMap = null; },
    /** Fill from a marker (e.g. a Supply requester); the operator can still change it. */
    setMarker(id) { chooseMarker(id); show('marker'); },
    /** Fill from a point (e.g. a Supply requester resource's position). */
    setPoint(lat, lon) { placePin(lat, lon, true); setPoint(lat, lon); show('map'); },
    /** LocationIn fields from the picker (without location_text). */
    toLocation() {
      if (state.marker_id != null) {
        return { marker_id: state.marker_id };
      }
      if (state.route_id != null && state.mileInput != null && state.lat == null) {
        return { route_id: state.route_id, mile: state.mileInput };
      }
      if (state.lat != null) {
        const loc = { lat: state.lat, lon: state.lon };
        if (state.pass) { loc.route_id = state.pass.route_id; loc.mile = state.pass.mile; }
        return loc;
      }
      return {};
    },
  };
}

// --- supply requester -------------------------------------------------------------------------------

/** Rest-stop resources and markers to pick a Supply requester from, plus free text. */
function requesterPicker(store, card, picker) {
  const linkedRes = card?.requester_resource_id ?? null;
  const linkedMarker = card?.requester_marker_id ?? null;
  const resources = store.resourcesList()
    .filter((r) => r.type === 'rest_stop' || r.id === linkedRes)
    .sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
  const markers = [...store.state.markers.values()]
    .filter((m) => m.kind === 'rest_stop' || m.id === linkedMarker)
    .sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true }));
  const sel = h('select', { 'aria-label': 'Pick a rest stop' },
    opt('', resources.length || markers.length ? '— pick a rest stop —' : '— no rest stops —', linkedRes == null && linkedMarker == null),
    resources.length > 0 && h('optgroup', { label: 'Rest-stop resources' },
      resources.map((r) => opt(`r:${r.id}`, r.name, r.id === linkedRes))),
    markers.length > 0 && h('optgroup', { label: 'Rest-stop markers' },
      markers.map((m) => opt(`m:${m.id}`, m.name, m.id === linkedMarker))));
  const text = h('input', { type: 'text', maxLength: 100, value: card?.requester_name || '', placeholder: 'e.g. Rest stop 3' });
  sel.addEventListener('change', () => {
    const [kind, raw] = sel.value.split(':');
    const id = Number(raw);
    if (kind === 'r') {
      const r = store.state.resources.get(id);
      if (r) {
        text.value = r.name;
        if (r.last_lat != null) picker.setPoint(r.last_lat, r.last_lon);
      }
    } else if (kind === 'm') {
      const m = store.state.markers.get(id);
      if (m) { text.value = m.name; picker.setMarker(m.id); }
    }
  });
  return {
    el: h('div.requester-row', null, sel, text),
    text,
    values() {
      const [kind, raw] = sel.value.split(':');
      return {
        requester_name: text.value.trim() || null,
        requester_resource_id: kind === 'r' ? Number(raw) : null,
        requester_marker_id: kind === 'm' ? Number(raw) : null,
      };
    },
  };
}

const IS_MAC = /Mac|iPhone|iPad/i.test(navigator.platform || navigator.userAgent || '');

/**
 * Segmented radio group for the card type. Roving tabindex; Left/Right/Up/Down move and select.
 * Exposes `.value`, `.focus()` and calls `onChange(value)` when the selection changes.
 */
function typeRadioGroup(initial, onChange) {
  const btns = CARD_TYPES.map((t) => h('button', {
    type: 'button', role: 'radio', 'aria-checked': 'false', tabindex: '-1', dataset: { value: t.value },
  }, t.label));
  const el = h('div.segmented', { role: 'radiogroup', 'aria-label': 'Card type' }, btns);
  let value = null;
  function select(v, { focus = false, notify = true } = {}) {
    const changed = v !== value;
    value = v;
    for (const b of btns) {
      const on = b.dataset.value === v;
      b.setAttribute('aria-checked', String(on));
      b.tabIndex = on ? 0 : -1;
      b.classList.toggle('active', on);
      if (on && focus) b.focus();
    }
    if (changed && notify) onChange(v);
  }
  el.addEventListener('click', (e) => {
    const b = e.target.closest('button[role=radio]');
    if (b) select(b.dataset.value);
  });
  el.addEventListener('keydown', (e) => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const dir = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
    if (!dir) return;
    e.preventDefault();
    const i = btns.findIndex((b) => b.dataset.value === value);
    select(btns[(i + dir + btns.length) % btns.length].dataset.value, { focus: true });
  });
  select(initial, { notify: false });
  return {
    el,
    get value() { return value; },
    focus() { btns.find((b) => b.dataset.value === value)?.focus(); },
  };
}

// --- the modal -------------------------------------------------------------------------------------

export function openCardModal(store, { card = null, location = null } = {}) {
  return new Promise((resolve) => {
    let result = null;
    const picker = locationPicker(store, card, location);
    const requester = requesterPicker(store, card, picker);
    const typeGroup = typeRadioGroup(card?.type || 'sag', () => {
      if (f.type.value !== 'sag') f.subtype.value = '';
      syncVisibility();
    });
    const f = {
      type: typeGroup,
      subtype: h('select', null, opt('', '— none —', !card?.subtype),
        SUBTYPES.map((s) => opt(s.value, s.label, card?.subtype === s.value))),
      medical: h('input', { type: 'checkbox', checked: !!card?.is_medical }),
      bib: h('input', { type: 'text', maxLength: 20, value: card?.bib || '', inputmode: 'numeric', placeholder: 'e.g. 214' }),
      party: h('input', { type: 'number', min: 1, max: 99, value: card?.party_size ?? 1 }),
      phone: h('input', { type: 'tel', maxLength: 40, value: card?.callback_phone || '' }),
      recipient: h('input', { type: 'text', maxLength: 100, value: card?.recipient || '', placeholder: 'e.g. Race Director' }),
      from: h('input', { type: 'text', maxLength: 100, value: card?.type === 'traffic' ? card?.requester_name || '' : '', placeholder: 'Who sent it' }),
      requestedBy: h('input', { type: 'text', maxLength: 100, value: card?.type === 'sag' ? card?.requester_name || '' : '', placeholder: 'If someone called it in for the rider' }),
      precedence: h('select', null, PRECEDENCES.map((p) => opt(p.value, p.label, (card?.precedence || 'routine') === p.value))),
      source: h('select', null, SOURCES.map((s) => opt(s.value, s.label, (card?.source || 'radio') === s.value))),
      priority: h('input', { type: 'number', min: -100, max: 100, value: card?.priority ?? 0 }),
      desc: h('textarea', { rows: 3, maxLength: 4000 }),
      locText: h('input', { type: 'text', maxLength: 500, value: card?.location_text || '', placeholder: 'Landmark, address, notes about where' }),
    };
    f.desc.value = card?.description || '';
    const descLabel = h('span');
    const rows = {
      subtype: h('label', null, 'Subtype', f.subtype),
      bib: h('label', null, 'Bib', f.bib),
      party: h('label', null, 'Party size', f.party),
      phone: h('label', null, 'Callback phone', f.phone),
      recipient: h('label', null, 'To', f.recipient),
      from: h('label', null, 'From', f.from),
      requestedBy: h('label', null, 'Requested by (optional)', f.requestedBy),
      precedence: h('label', null, 'Precedence', f.precedence),
      requester: h('label.full', null, 'Requester', requester.el),
      medical: h('label.check', null, f.medical, ' Medical'),
    };
    const locLegend = h('legend', null, 'Location');
    const err = h('p.error', { role: 'alert' });

    const typeForm = () => TYPE_FORM[f.type.value] || TYPE_FORM.other;
    function syncVisibility() {
      const form = typeForm();
      const show = new Set(form.fields);
      const sag = f.type.value === 'sag';
      for (const [k, row] of Object.entries(rows)) row.hidden = !show.has(k);
      rows.party.hidden = !(sag && isRide(f.subtype.value));
      rows.requestedBy.hidden = !sag;
      const rm = sag && f.subtype.value === 'ride.medical';
      if (rm) f.medical.checked = true;
      f.medical.disabled = rm;
      descLabel.textContent = form.desc + (form.descRequired ? ' *' : '');
      f.desc.placeholder = form.descPlaceholder;
      f.desc.required = !!form.descRequired;
      locLegend.textContent = f.type.value === 'traffic' ? 'Location (optional)' : 'Location';
    }
    f.subtype.addEventListener('change', syncVisibility);
    syncVisibility();

    const nonEmpty = (s) => (s.trim() ? s.trim() : null);

    /** Every per-type field, with the ones that don't apply to the chosen type cleared. */
    function fieldValues() {
      const t = f.type.value;
      const show = new Set(typeForm().fields);
      const sag = t === 'sag';
      const req = t === 'supply' ? requester.values()
        : { requester_name: t === 'traffic' ? nonEmpty(f.from.value)
          : (sag ? nonEmpty(f.requestedBy.value) : null), // SAG: "Requested by" (portal-supplied or operator-entered)
        requester_resource_id: null, requester_marker_id: null };
      return {
        type: t,
        subtype: sag ? f.subtype.value || null : null,
        is_medical: show.has('medical') ? f.medical.checked : false,
        priority: parseInt(f.priority.value, 10) || 0,
        bib: sag ? nonEmpty(f.bib.value) : null,
        party_size: sag && isRide(f.subtype.value) ? Math.max(1, parseInt(f.party.value, 10) || 1) : 1,
        callback_phone: show.has('phone') ? nonEmpty(f.phone.value) : null,
        source: f.source.value,
        description: nonEmpty(f.desc.value),
        recipient: t === 'traffic' ? nonEmpty(f.recipient.value) : null,
        precedence: t === 'traffic' ? f.precedence.value : null,
        ...req,
      };
    }

    function locationPayload() {
      const text = nonEmpty(f.locText.value);
      const textChanged = (text || null) !== (card?.location_text || null);
      if (!picker.dirty && !textChanged) return undefined;
      let loc;
      if (picker.dirty) {
        loc = picker.toLocation();
      } else if (card) {
        // Only the free text changed: location replaces everything, so resend the current place.
        loc = {};
        if (card.marker_id != null) loc.marker_id = card.marker_id;
        if (card.lat != null) { loc.lat = card.lat; loc.lon = card.lon; }
        if (card.route_id != null && card.route_mile_m != null) {
          loc.route_id = card.route_id; loc.route_mile_m = card.route_mile_m;
        }
      } else {
        loc = {};
      }
      if (text) loc.location_text = text;
      return loc;
    }

    async function save() {
      if (saveBtn.disabled) return; // already submitting (button click or Ctrl+Enter)
      err.textContent = '';
      const values = fieldValues();
      const form = typeForm();
      if (form.descRequired && !values.description) {
        err.textContent = `${form.desc} is required.`;
        f.desc.focus();
        return;
      }
      const loc = locationPayload();
      saveBtn.disabled = true;
      try {
        let res;
        if (card) {
          const changes = {};
          for (const [k, v] of Object.entries(values)) {
            if ((card[k] ?? null) !== v) changes[k] = v;
          }
          if (loc !== undefined) changes.location = loc;
          res = Object.keys(changes).length ? await patch(`/api/cards/${card.id}`, changes) : card;
        } else {
          const body = Object.fromEntries(Object.entries(values).filter(([, v]) => v !== null));
          if (loc !== undefined && Object.keys(loc).length) body.location = loc;
          res = await post('/api/cards', body);
        }
        result = res;
        dlg.close();
        for (const w of res.warnings || []) toast(w, 'warn');
        if ((res.candidates || []).length > 1 && res.route_id == null && res.lat != null) {
          const c = await choosePass(store, res.candidates);
          if (c) {
            try {
              result = await patch(`/api/cards/${res.id}`, {
                location: {
                  lat: res.lat, lon: res.lon, route_id: c.route_id, mile: c.mile,
                  ...(res.marker_id != null ? { marker_id: res.marker_id } : {}),
                  ...(res.location_text ? { location_text: res.location_text } : {}),
                },
              });
            } catch (e) { errorToast(e); }
          }
        }
        resolve(result);
      } catch (e) {
        err.textContent = e.detail || String(e);
        saveBtn.disabled = false;
      }
    }

    const saveBtn = h('button.primary', { type: 'button', onclick: save }, card ? 'Save' : 'Create card');
    const form = h('form.cardform', { onsubmit: (e) => { e.preventDefault(); save(); } },
      h('div.grid', null,
        h('div.field.typefield', null, h('span', { id: 'cm-type-label' }, 'Type'), f.type.el), rows.subtype,
        rows.recipient, rows.from, rows.requestedBy,
        rows.bib, rows.party,
        rows.phone, h('label', null, 'Source', f.source),
        rows.precedence,
        h('label', null, 'Priority', f.priority), rows.medical),
      rows.requester,
      h('label', null, descLabel, f.desc),
      h('fieldset', null, locLegend, picker.el,
        h('label', null, 'Location notes', f.locText)),
      err,
      h('div.actions', null,
        h('button', { type: 'button', onclick: () => dlg.close() }, 'Cancel'), saveBtn,
        h('span.kbd-hint', { title: 'Submit from anywhere in this form' }, IS_MAC ? '⌘+Enter' : 'Ctrl+Enter')));
    // Ctrl/Cmd+Enter submits from any field (plain Enter in a textarea still inserts a newline).
    form.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        save();
      }
    });

    const dlg = openDialog({
      title: card ? `Edit #${card.number}` : 'New card',
      wide: true,
      content: form,
      onClose: () => { picker.destroy(); resolve(result); },
    });
    // Keyboard-first: start on the type buttons (the first control) so no mouse is needed.
    if (!card) typeGroup.focus();
  });
}
