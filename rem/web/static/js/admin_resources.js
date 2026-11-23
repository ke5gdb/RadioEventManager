// Admin: resources table (with inline trackers and driver-link controls), bulk add, and the trackers list.

import { get, post, patch, del } from '/static/js/api.js';
import { h, clear, ageShort } from '/static/js/util.js';
import { field, action, table, section, noEvent } from '/static/js/admin_ui.js';
import { driverQrButtons, printAllDrivers } from '/static/js/admin_links.js';

const TYPES = [['sag', 'SAG'], ['rest_stop', 'Rest stop'], ['net_control', 'Net control'], ['sweep', 'Sweep'],
  ['medical', 'Medical'], ['lead', 'Lead'], ['chase', 'Chase'], ['other', 'Other']];
const STATUSES = [['available', 'Available'], ['busy', 'Busy'], ['out_of_service', 'Out of service']];
const KINDS = [['aprs', 'APRS'], ['horus', 'Horus'], ['http', 'HTTP']];

const opts = (list, value) => list.map(([v, l]) => h('option', { value: v, selected: v === value }, l));

export async function mountResources(root, ctx) {
  if (!ctx.event) { root.append(noEvent()); return; }

  async function render() {
    const [resources, trackers] = await Promise.all([get('/api/resources'), get('/api/trackers?unassigned=false')]);
    clear(root);
    const byRes = new Map();
    for (const t of trackers) {
      if (t.resource_id != null) byRes.set(t.resource_id, [...(byRes.get(t.resource_id) || []), t]);
    }
    const rows = resources.map((r) => resourceRow(r, byRes.get(r.id) || [], render));
    root.append(
      section(`Resources for ${ctx.event.name}`,
        resources.length
          ? table(['Name', 'Type', 'Label / callsign', 'Driver name', 'Vehicle', 'Phone', 'Seats', 'Status', 'Driver link', 'Trackers', ''], rows)
          : h('p.muted', null, 'No resources yet.'),
        printAllDrivers()),
      addForm(render), bulkForm(render));
  }

  await render();
}

function resourceRow(r, trackers, render) {
  const name = h('input', { value: r.name, size: 12 });
  const type = h('select', null, opts(TYPES, r.type));
  const label = h('input', { value: r.label || '', size: 10 });
  const driver = h('input', { value: r.driver_name || '', size: 10, maxLength: 100, placeholder: 'e.g. Jane D.' });
  const vehicle = h('input', { value: r.vehicle_desc || '', size: 14, maxLength: 200, placeholder: 'e.g. white Ford pickup' });
  const phone = h('input', { value: r.phone || '', size: 12, type: 'tel' });
  const seats = h('input', { type: 'number', min: 0, max: 99, value: r.seats_total ?? '', style: { width: '4rem' } });
  const status = h('select', null, opts(STATUSES, r.status));

  const save = action(async () => {
    const seatVal = seats.value === '' ? null : Number(seats.value);
    if (type.value === 'sag' && seatVal == null) throw new Error('SAG resources need a seat count');
    await patch(`/api/resources/${r.id}`, {
      name: name.value.trim(), type: type.value, label: label.value.trim() || null,
      driver_name: driver.value.trim() || null, vehicle_desc: vehicle.value.trim() || null,
      phone: phone.value.trim() || null, seats_total: seatVal, status: status.value,
    });
    await render();
  }, 'Saved');

  const link = h('td', null,
    r.driver_token ? h('span', null, 'Active ') : h('span.muted', null, 'None '),
    h('button', { type: 'button', onclick: action(async () => {
      if (r.driver_token && !confirm('Generating a new link invalidates the old one. Continue?')) return;
      await post(`/api/resources/${r.id}/driver-link`);
      await render();
    }) }, r.driver_token ? 'Regenerate' : 'Generate'),
    r.driver_token ? h('button', { type: 'button', onclick: action(async () => {
      if (!confirm(`Revoke the driver link for ${r.name}?`)) return;
      await del(`/api/resources/${r.id}/driver-link`);
      await render();
    }) }, 'Revoke') : null,
    driverQrButtons(r));

  const kind = h('select', null, opts(KINDS, 'aprs'));
  const ident = h('input', { placeholder: 'e.g. K5ABC-9', size: 10 });
  const trk = h('td.trackers', null,
    trackers.map((t) => h('span.tag', null, `${t.source_kind}:${t.identifier} `,
      h('button.icon', { type: 'button', title: 'Unassign', onclick: action(async () => {
        await patch(`/api/trackers/${t.id}`, { resource_id: null });
        await render();
      }) }, '×'))),
    h('div.row', null, kind, ident, h('button', { type: 'button', onclick: action(async () => {
      if (!ident.value.trim()) throw new Error('Enter a tracker identifier');
      await post(`/api/resources/${r.id}/trackers`, { source_kind: kind.value, identifier: ident.value.trim() });
      await render();
    }) }, 'Add')));

  return h('tr', null, h('td', null, name), h('td', null, type), h('td', null, label),
    h('td', null, driver), h('td', null, vehicle), h('td', null, phone),
    h('td', null, seats), h('td', null, status), link, trk,
    h('td.rowactions', null,
      h('button.primary', { type: 'button', onclick: save }, 'Save'),
      h('button.danger', { type: 'button', onclick: action(async () => {
        if (!confirm(`Delete resource "${r.name}"?`)) return;
        await del(`/api/resources/${r.id}`);
        await render();
      }) }, 'Delete')));
}

function addForm(render) {
  const f = {
    name: field('Name', { required: true }),
    type: field('Type', { type: 'select', value: 'sag', options: TYPES }),
    label: field('Label / callsign'),
    driver: field('Driver name (riders see it)'),
    vehicle: field('Vehicle (e.g. white Ford pickup)'),
    phone: field('Phone', { type: 'tel' }),
    seats: field('Seats (required for SAG)', { type: 'number', min: 0, max: 99 }),
  };
  return section('Add resource',
    h('div.formgrid', null, f.name, f.type, f.label, f.driver, f.vehicle, f.phone, f.seats),
    h('button.primary', { type: 'button', onclick: action(async () => {
      const seats = f.seats.input.value === '' ? null : Number(f.seats.input.value);
      if (f.type.input.value === 'sag' && seats == null) throw new Error('SAG resources need a seat count');
      await post('/api/resources', {
        name: f.name.input.value.trim(), type: f.type.input.value, label: f.label.input.value.trim() || null,
        driver_name: f.driver.input.value.trim() || null, vehicle_desc: f.vehicle.input.value.trim() || null,
        phone: f.phone.input.value.trim() || null, seats_total: seats,
      });
      await render();
    }, 'Added') }, 'Add'));
}

function bulkForm(render) {
  const f = {
    type: field('Type', { type: 'select', value: 'sag', options: TYPES }),
    prefix: field('Name prefix', { value: 'SAG' }),
    from: field('From', { type: 'number', min: 1, value: 1 }),
    to: field('To', { type: 'number', min: 1, value: 6 }),
    seats: field('Seats each', { type: 'number', min: 0, max: 99, value: 4 }),
  };
  const preview = h('p.hint');
  const names = () => {
    const a = Number(f.from.input.value);
    const b = Number(f.to.input.value);
    const out = [];
    for (let i = a; i <= b && out.length < 100; i++) out.push(`${f.prefix.input.value.trim()} ${i}`);
    return out;
  };
  const upd = () => {
    const n = names();
    preview.textContent = n.length ? `Creates: ${n.join(', ')}` : '';
  };
  for (const x of Object.values(f)) x.input.addEventListener('input', upd);
  upd();
  return section('Bulk add',
    h('p.hint', null, 'For example, SAG 1 to 6, 4 seats each.'),
    h('div.formgrid', null, f.type, f.prefix, f.from, f.to, f.seats), preview,
    h('button.primary', { type: 'button', onclick: action(async () => {
      const list = names();
      if (!list.length) throw new Error('Nothing to create: check the range');
      const type = f.type.input.value;
      const seats = f.seats.input.value === '' ? null : Number(f.seats.input.value);
      if (type === 'sag' && seats == null) throw new Error('SAG resources need a seat count');
      for (const name of list) await post('/api/resources', { name, type, seats_total: seats });
      await render();
    }, 'Created') }, 'Create'));
}

export async function mountTrackers(root, ctx) {
  if (!ctx.event) { root.append(noEvent()); return; }
  let showAll = false;

  async function render() {
    // Assigned trackers only by default; "show all" drops the filter.
    const url = showAll ? '/api/trackers' : '/api/trackers?unassigned=false';
    const [trackers, resources] = await Promise.all([get(url), get('/api/resources')]);
    clear(root);
    const rows = trackers.map((t) => {
      const sel = h('select', null,
        h('option', { value: '', selected: t.resource_id == null }, '(unassigned)'),
        resources.map((r) => h('option', { value: r.id, selected: r.id === t.resource_id }, r.name)));
      sel.addEventListener('change', action(async () => {
        await patch(`/api/trackers/${t.id}`, { resource_id: sel.value === '' ? null : Number(sel.value) });
        await render();
      }, 'Saved'));
      return h('tr', null, h('td', null, t.identifier), h('td', null, sel), h('td', null, t.source_kind),
        h('td', null, t.last_seen_at ? `${ageShort(t.last_seen_at)} ago` : 'never'));
    });
    const toggle = h('input', { type: 'checkbox', checked: showAll });
    toggle.addEventListener('change', () => { showAll = toggle.checked; render(); });
    root.append(section('Trackers',
      h('label.check', null, toggle, 'Show all trackers (include heard but unassigned)'),
      rows.length ? table(['Identifier', 'Resource', 'Source', 'Last heard'], rows)
        : h('p.muted', null, showAll ? 'No trackers heard yet.' : 'No assigned trackers. Turn on "show all" to map new ones.'),
      h('button', { type: 'button', onclick: render }, 'Refresh')));
  }

  await render();
}
