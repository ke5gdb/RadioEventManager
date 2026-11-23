// Admin: events (create, edit, activate, archive) with units, timezone and threshold settings.

import { get, post, patch, del } from '/static/js/api.js';
import { h, clear } from '/static/js/util.js';
import { field, action, table, section } from '/static/js/admin_ui.js';
import { linksSection } from '/static/js/admin_links.js';

const SETTINGS = [
  ['stale_tracker_min', 'Stale tracker (min)'],
  ['aging_requested_min', 'Requested card ages after (min)'],
  ['aging_assigned_min', 'Assigned card ages after (min)'],
];

function zones() {
  try { return Intl.supportedValuesOf('timeZone'); } catch { return []; }
}

export async function mountEvents(root, ctx) {
  async function render() {
    const events = await get('/api/events');
    await ctx.loadEvent();
    clear(root);
    const rows = events.map((e) => h('tr', null,
      h('td', null, e.name, e.status === 'active' ? h('strong', null, ' (active)') : ''),
      h('td', null, e.date || ''), h('td', null, e.status), h('td', null, e.timezone), h('td', null, e.units),
      h('td.rowactions', null,
        h('button', { type: 'button', onclick: () => edit(e) }, 'Edit'),
        e.status !== 'active' && e.status !== 'archived'
          ? h('button', { type: 'button', onclick: action(async () => {
            await post(`/api/events/${e.id}/activate`);
            await render();
          }, 'Activated') }, 'Activate') : null,
        e.status !== 'archived'
          ? h('button', { type: 'button', onclick: action(async () => {
            if (!confirm(`Archive "${e.name}"?`)) return;
            await post(`/api/events/${e.id}/archive`);
            await render();
          }, 'Archived') }, 'Archive') : null,
        h('button.danger', { type: 'button', onclick: action(async () => {
          if (!confirm(`Delete "${e.name}" and everything in it?`)) return;
          await del(`/api/events/${e.id}`);
          await render();
        }) }, 'Delete'))));
    const host = h('div');
    root.append(
      section('Events', table(['Name', 'Date', 'Status', 'Timezone', 'Units', ''], rows),
        h('button.primary', { type: 'button', onclick: () => edit(null, host) }, 'New event')),
      host);
    const links = await linksSection(ctx, render);
    if (links) root.append(links);
    root._host = host;
  }

  function edit(ev, hostArg) {
    const host = hostArg || root._host;
    const f = {
      name: field('Name', { value: ev?.name, required: true }),
      date: field('Date', { type: 'date', value: ev?.date || '' }),
      timezone: field('Timezone (IANA)', { value: ev?.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone, list: 'tzlist' }),
      units: field('Units', { type: 'select', value: ev?.units || 'mi', options: [['mi', 'Miles'], ['km', 'Kilometers']] }),
      phone: field('Net control phone', { value: ev?.net_control_phone || '' }),
      portal: field('SAG portal open', { type: 'checkbox', value: ev?.portal_open }),
      testMode: field('Portal test mode (turns off portal rate limits; for demos)', { type: 'checkbox', value: ev?.settings?.portal_test_mode }),
    };
    const sets = SETTINGS.map(([k, l]) => [k, field(l, { type: 'number', min: 1, max: 1440, value: ev?.settings?.[k] ?? '' })]);
    const save = action(async () => {
      const settings = { portal_test_mode: f.testMode.input.checked };
      for (const [k, fl] of sets) if (fl.input.value !== '') settings[k] = Number(fl.input.value);
      const body = {
        name: f.name.input.value.trim(),
        date: f.date.input.value || null,
        timezone: f.timezone.input.value.trim(),
        units: f.units.input.value,
        net_control_phone: f.phone.input.value.trim() || null,
        portal_open: f.portal.input.checked,
        settings,
      };
      if (ev) await patch(`/api/events/${ev.id}`, body);
      else await post('/api/events', body);
      await render();
    }, 'Saved');
    clear(host).append(section(ev ? `Edit ${ev.name}` : 'New event',
      h('datalist', { id: 'tzlist' }, zones().map((z) => h('option', { value: z }))),
      h('div.formgrid', null, f.name, f.date, f.timezone, f.units, f.phone, f.portal, f.testMode),
      h('fieldset', null, h('legend', null, 'Thresholds'), h('div.formgrid', null, sets.map(([, fl]) => fl))),
      h('div.actions', null, h('button', { type: 'button', onclick: () => clear(host) }, 'Cancel'),
        h('button.primary', { type: 'button', onclick: save }, 'Save'))));
    host.scrollIntoView({ block: 'nearest' });
  }

  await render();
}
