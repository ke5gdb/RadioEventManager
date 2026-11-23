// Map context menu (right-click, or long-press on touch) and marker create/edit dialogs (T18).

import { get, post, patch, del } from '/static/js/api.js';
import { h, toast, errorToast, fmtCoords } from '/static/js/util.js';
import { openDialog, confirmDialog } from '/static/js/ui.js';
import { MARKER_KIND_LABEL } from '/static/js/consts.js';
import { openCardModal } from '/static/js/cardmodal.js';
import { popupRows } from '/shared/js/maplayers.js';

const LONG_PRESS_MS = 600;
const LONG_PRESS_SLOP_PX = 10;

/** Create (`marker` null, with lat/lon) or edit a marker. Resolves the saved marker or null. */
export function openMarkerDialog({ marker = null, lat, lon }) {
  return new Promise((resolve) => {
    let saved = null;
    const kind = h('select', null, Object.entries(MARKER_KIND_LABEL).map(([v, l]) =>
      h('option', { value: v, selected: (marker?.kind || 'other') === v }, l)));
    const name = h('input', { type: 'text', maxLength: 200, required: true, value: marker?.name || '', placeholder: 'e.g. Rest stop 2' });
    const notes = h('textarea', { rows: 3, maxLength: 2000 });
    notes.value = marker?.notes || '';
    const err = h('p.error', { role: 'alert' });
    const saveBtn = h('button.primary', { type: 'submit' }, marker ? 'Save' : 'Add marker');

    async function save(e) {
      e.preventDefault();
      err.textContent = '';
      if (!name.value.trim()) { err.textContent = 'Name is required.'; return; }
      saveBtn.disabled = true;
      try {
        const body = { kind: kind.value, name: name.value.trim(), notes: notes.value.trim() || null };
        saved = marker
          ? await patch(`/api/markers/${marker.id}`, body)
          : await post('/api/markers', { ...body, lat, lon });
        dlg.close();
      } catch (ex) {
        err.textContent = ex.detail || String(ex);
        saveBtn.disabled = false;
      }
    }

    const dlg = openDialog({
      title: marker ? 'Edit marker' : 'Add marker',
      onClose: () => resolve(saved),
      content: h('form', { onsubmit: save },
        h('label', null, 'Kind', kind),
        h('label', null, 'Name', name),
        h('label', null, 'Notes', notes),
        h('p.hint', null, fmtCoords(marker?.lat ?? lat, marker?.lon ?? lon)),
        err,
        h('div.actions', null, h('button', { type: 'button', onclick: () => dlg.close() }, 'Cancel'), saveBtn)),
    });
  });
}

export async function deleteMarkerWithConfirm(marker) {
  if (!(await confirmDialog(`Delete marker "${marker.name}"? Cards that used it keep their coordinates.`,
    { confirmText: 'Delete', danger: true, title: 'Delete marker' }))) return false;
  try { await del(`/api/markers/${marker.id}`); return true; } catch (e) { errorToast(e); return false; }
}

/** Drag-to-move with a confirmation; `revert()` puts the marker back if declined or failed. */
export async function confirmMoveMarker(marker, latlng, revert) {
  const ok = await confirmDialog(`Move "${marker.name}" to ${fmtCoords(latlng.lat, latlng.lng)}?`,
    { confirmText: 'Move', title: 'Move marker' });
  if (!ok) { revert(); return; }
  try {
    await patch(`/api/markers/${marker.id}`, { lat: latlng.lat, lon: latlng.lng });
  } catch (e) {
    errorToast(e);
    revert();
  }
}

/** The popup content for an operator marker: details plus Edit / Delete. */
export function markerPopup(map, marker) {
  const node = popupRows(marker.name, [['Kind', MARKER_KIND_LABEL[marker.kind] || marker.kind], ['Notes', marker.notes],
    ['Position', fmtCoords(marker.lat, marker.lon)]]);
  node.append(h('div.popup-actions', null,
    h('button', { type: 'button', onclick: () => { map.closePopup(); openMarkerDialog({ marker }); } }, 'Edit'),
    h('button.danger', { type: 'button', onclick: async () => { map.closePopup(); await deleteMarkerWithConfirm(marker); } }, 'Delete')));
  return node;
}

export async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* fall through to the legacy path */ }
  // The Pi is usually reached over plain http on the LAN, where the async clipboard is unavailable.
  const ta = h('textarea', { value: text, style: { position: 'fixed', opacity: '0' } });
  document.body.append(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch { ok = false; }
  ta.remove();
  return ok;
}

/** Show every route pass near a point in a map popup. */
export async function showMileHere(L, map, store, latlng) {
  const node = h('div.ml-popup', null, h('h4', null, 'What mile is this?'), h('p', null, 'Looking up…'));
  const popup = L.popup({ minWidth: 200 }).setLatLng(latlng).setContent(node).openOn(map);
  try {
    const found = await get(`/api/geo/locate?lat=${latlng.lat}&lon=${latlng.lng}`);
    const u = store.units();
    node.replaceChildren(h('h4', null, 'What mile is this?'),
      found.length
        ? h('ul.candlist', null, found.map((c) => h('li', null,
          h('span.swatch', { style: { background: c.color } }), ` ${c.route_name} · ${u} ${c.mile.toFixed(1)} `,
          h('small', null, `(${Math.round(c.offset_m)} m off)`))))
        : h('p', null, 'Not near any route.'),
      h('small', null, fmtCoords(latlng.lat, latlng.lng)));
    popup.update();
  } catch (e) {
    node.replaceChildren(h('p.error', null, e.detail || 'Lookup failed'));
  }
}

export function installMapMenu(L, map, store, host) {
  const menu = h('ul.mapmenu', { role: 'menu', hidden: true });
  host.append(menu);
  let lastOpened = 0;

  function close() { menu.hidden = true; }

  function open(latlng, point) {
    if (Date.now() - lastOpened < 400) return; // long-press + native contextmenu both fire
    lastOpened = Date.now();
    const items = [
      ['📍 Add marker here…', () => openMarkerDialog({ lat: latlng.lat, lon: latlng.lng })],
      ['📝 Create action item here…', () => openCardModal(store, { location: { lat: latlng.lat, lon: latlng.lng } })],
      ['📋 Copy coordinates', async () => {
        const text = `${latlng.lat.toFixed(6)}, ${latlng.lng.toFixed(6)}`;
        toast((await copyText(text)) ? `Copied ${text}` : `Copy failed. Coordinates: ${text}`);
      }],
      ['🧭 What mile is this?', () => showMileHere(L, map, store, latlng)],
    ];
    menu.replaceChildren(...items.map(([label, fn]) =>
      h('li', { role: 'menuitem', tabindex: 0,
        onclick: () => { close(); fn(); },
        onkeydown: (e) => { if (e.key === 'Enter') { close(); fn(); } } }, label)));
    menu.hidden = false;
    // Keep the menu inside the map.
    const size = map.getSize();
    menu.style.left = `${Math.max(4, Math.min(point.x, size.x - menu.offsetWidth - 4))}px`;
    menu.style.top = `${Math.max(4, Math.min(point.y, size.y - menu.offsetHeight - 4))}px`;
    menu.firstChild.focus();
  }

  map.on('contextmenu', (e) => { e.originalEvent?.preventDefault?.(); open(e.latlng, e.containerPoint); });
  // The touch that opened the menu may still deliver a click or pointer event; don't let it close it.
  const closeLater = () => { if (Date.now() - lastOpened > 500) close(); };
  map.on('movestart zoomstart click mousedown', closeLater);
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') close(); });
  document.addEventListener('pointerdown', (e) => { if (!menu.contains(e.target)) closeLater(); }, true);

  // Long-press for touch screens (iOS Safari doesn't synthesize contextmenu for the map).
  const el = map.getContainer();
  let timer = null;
  let start = null;
  const cancel = () => { clearTimeout(timer); timer = null; };
  el.addEventListener('touchstart', (e) => {
    cancel();
    if (e.touches.length !== 1 || e.target.closest('.leaflet-control, .leaflet-marker-icon, .leaflet-popup')) return;
    const t = e.touches[0];
    start = { x: t.clientX, y: t.clientY };
    timer = setTimeout(() => {
      const rect = el.getBoundingClientRect();
      const pt = L.point(start.x - rect.left, start.y - rect.top);
      open(map.containerPointToLatLng(pt), pt);
    }, LONG_PRESS_MS);
  }, { passive: true });
  el.addEventListener('touchmove', (e) => {
    const t = e.touches[0];
    if (start && t && Math.hypot(t.clientX - start.x, t.clientY - start.y) > LONG_PRESS_SLOP_PX) cancel();
  }, { passive: true });
  el.addEventListener('touchend', cancel, { passive: true });
  el.addEventListener('touchcancel', cancel, { passive: true });

  return { close };
}
