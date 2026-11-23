// Admin: GPX upload (several files), rename, recolor, delete, and a map preview.

import { get, patch, del } from '/static/js/api.js';
import { h, clear, toast } from '/static/js/util.js';
import { action, table, section, noEvent } from '/static/js/admin_ui.js';
import { addBaseLayer } from '/shared/js/maplayers.js';

export async function mountRoutes(root, ctx) {
  if (!ctx.event) { root.append(noEvent()); return; }
  const eid = ctx.event.id;
  let map = null;

  async function render() {
    const routes = await get(`/api/events/${eid}/routes`);
    clear(root);
    const unit = ctx.event.units;
    const entries = []; // {r, name, color, vis} for Save All
    const isDirty = (e) => e.name.value.trim() !== e.r.name || e.color.value.toLowerCase() !== String(e.r.color).toLowerCase()
      || e.vis.checked !== !!e.r.visible;
    const saveAllBtn = h('button.primary', { type: 'button', disabled: true }, 'Save All');
    const refreshSaveAll = () => { saveAllBtn.disabled = !entries.some(isDirty); };
    const rows = routes.map((r) => {
      const name = h('input', { value: r.name, oninput: refreshSaveAll });
      const color = h('input', { type: 'color', value: r.color, oninput: refreshSaveAll });
      const vis = h('input', { type: 'checkbox', checked: r.visible, title: 'Visible', onchange: refreshSaveAll });
      entries.push({ r, name, color, vis });
      return h('tr', null, h('td', null, name), h('td', null, color), h('td', null, vis),
        h('td', null, `${r.length.toFixed(1)} ${unit}`), h('td', null, r.source_filename || ''),
        h('td.rowactions', null,
          h('button', { type: 'button', onclick: action(async () => {
            await patch(`/api/routes/${r.id}`, { name: name.value.trim(), color: color.value, visible: vis.checked });
            await render();
          }, 'Saved') }, 'Save'),
          h('button.danger', { type: 'button', onclick: action(async () => {
            if (!confirm(`Delete route "${r.name}"?`)) return;
            await del(`/api/routes/${r.id}`);
            await render();
          }) }, 'Delete')));
    });
    saveAllBtn.onclick = async () => {
      saveAllBtn.disabled = true;
      let ok = 0; const failed = [];
      for (const e of entries.filter(isDirty)) { // sequential
        const body = { name: e.name.value.trim(), color: e.color.value, visible: e.vis.checked };
        try {
          await patch(`/api/routes/${e.r.id}`, body);
          Object.assign(e.r, body); // new baseline; failed rows keep their edits
          ok += 1;
        } catch (err) { failed.push(err?.message || String(err)); }
      }
      if (failed.length) toast(`Saved ${ok}, ${failed.length} failed: ${failed[0]}`, 'warn');
      else toast(`Saved ${ok} route${ok === 1 ? '' : 's'}`);
      refreshSaveAll();
    };
    const files = h('input', { type: 'file', accept: '.gpx', multiple: true });
    const upload = action(async () => {
      if (!files.files.length) throw new Error('Choose one or more GPX files first');
      const fd = new FormData();
      for (const f of files.files) fd.append('files', f);
      const res = await fetch(`/api/events/${eid}/routes`, { method: 'POST', body: fd, credentials: 'same-origin' });
      const data = await res.json().catch(() => null);
      if (!res.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : `Upload failed (${res.status})`);
      for (const w of data.warnings || []) toast(w, 'warn');
      toast(`Uploaded ${data.routes.length} route(s)`);
      await render();
    });
    const preview = h('div.minimap.routepreview');
    root.append(section(`Routes for ${ctx.event.name}`,
      routes.length ? table(['Name', 'Color', 'Visible', 'Length', 'File', ''], rows) : h('p.muted', null, 'No routes yet.'),
      routes.length ? h('div.row', null, saveAllBtn) : null,
      h('div.row', null, files, h('button.primary', { type: 'button', onclick: upload }, 'Upload GPX'))),
    section('Preview', preview));
    drawPreview(preview, routes);
  }

  function drawPreview(el, routes) {
    if (map) map.remove();
    map = L.map(el);
    addBaseLayer(L, map);
    const lines = routes.filter((r) => r.geometry.length > 1)
      .map((r) => L.polyline(r.geometry, { color: r.color, weight: 4, opacity: r.visible ? 0.9 : 0.35 })
        .bindTooltip(r.name).addTo(map));
    if (lines.length) map.fitBounds(L.featureGroup(lines).getBounds(), { padding: [20, 20] });
    else map.setView([39, -98], 4);
  }

  await render();
}
