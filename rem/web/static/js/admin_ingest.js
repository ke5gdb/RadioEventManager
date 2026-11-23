// Admin: ingest sources (KISS / APRS-IS / HTTP / Horus ...) with live status. The config form is
// generated from each kind's JSON schema (GET /api/ingest/kinds).

import { get, post, patch, del } from '/static/js/api.js';
import { h, clear, ageShort } from '/static/js/util.js';
import { field, action, table, section } from '/static/js/admin_ui.js';

function resolve(schema, prop) {
  if (prop.$ref) return (schema.$defs || {})[prop.$ref.split('/').pop()] || prop;
  const alt = (prop.anyOf || []).find((a) => a.type && a.type !== 'null');
  return alt ? { ...prop, ...alt } : prop;
}

/** Build inputs for the config schema; returns {nodes, read(), } where read() yields the config dict. */
function configForm(schema, config) {
  const props = schema.properties || {};
  const inputs = [];
  const nodes = [];
  for (const [key, raw] of Object.entries(props)) {
    const p = resolve(schema, raw);
    const cur = config[key] ?? raw.default ?? '';
    const label = (raw.title || key) + (raw.description ? ` (${raw.description})` : '');
    let f;
    let read;
    if (p.enum) {
      f = field(label, { type: 'select', value: cur, options: p.enum.map((v) => [v, v]) });
      read = () => f.input.value;
    } else if (p.type === 'boolean') {
      f = field(label, { type: 'checkbox', value: cur });
      read = () => f.input.checked;
    } else if (p.type === 'integer' || p.type === 'number') {
      f = field(label, { type: 'number', value: cur, step: p.type === 'integer' ? 1 : 'any' });
      read = () => (f.input.value === '' ? undefined : Number(f.input.value));
    } else if (p.type === 'string') {
      const secret = /key|pass|secret|token/i.test(key);
      f = field(label, { type: secret ? 'password' : 'text', value: cur });
      read = () => (f.input.value === '' ? undefined : f.input.value);
    } else {
      // Lists / objects: edit as JSON.
      f = field(`${label} (JSON)`, { value: cur === '' ? '' : JSON.stringify(cur) });
      read = () => (f.input.value.trim() === '' ? undefined : JSON.parse(f.input.value));
    }
    inputs.push([key, read]);
    nodes.push(f);
  }
  return {
    nodes,
    read() {
      const out = {};
      for (const [k, r] of inputs) {
        const v = r();
        if (v !== undefined) out[k] = v;
      }
      return out;
    },
  };
}

export async function mountIngest(root) {
  const kinds = await get('/api/ingest/kinds');
  const schemaOf = (k) => (kinds.find((x) => x.kind === k) || { config_schema: {} }).config_schema;
  const formHost = h('div');
  const statusHost = h('div');
  root.append(statusHost, formHost);

  function edit(src) {
    const kind = field('Kind', { type: 'select', value: src?.kind || kinds[0]?.kind, options: kinds.map((k) => [k.kind, k.kind]) });
    const name = field('Name', { value: src?.name, required: true });
    const enabled = field('Enabled', { type: 'checkbox', value: src ? src.enabled : true });
    const cfgHost = h('div.formgrid');
    let form;
    const drawCfg = () => {
      form = configForm(schemaOf(kind.input.value), src && src.kind === kind.input.value ? src.config : {});
      clear(cfgHost).append(...form.nodes);
    };
    kind.input.addEventListener('change', drawCfg);
    drawCfg();
    const save = action(async () => {
      const body = { name: name.input.value.trim(), kind: kind.input.value, enabled: enabled.input.checked, config: form.read() };
      if (src) await patch(`/api/ingest/sources/${src.id}`, body);
      else await post('/api/ingest/sources', body);
      clear(formHost);
      await refresh();
    }, 'Saved');
    clear(formHost).append(section(src ? `Edit ${src.name}` : 'New ingest source',
      h('div.formgrid', null, name, kind, enabled),
      h('fieldset', null, h('legend', null, 'Configuration'), cfgHost),
      h('div.actions', null, h('button', { type: 'button', onclick: () => clear(formHost) }, 'Cancel'),
        h('button.primary', { type: 'button', onclick: save }, 'Save'))));
    formHost.scrollIntoView({ block: 'nearest' });
  }

  async function refresh() {
    const [sources, status] = await Promise.all([get('/api/ingest/sources'), get('/api/ingest/status')]);
    const st = new Map(status.sources.filter((s) => s.id != null).map((s) => [s.id, s]));
    const inMemory = status.sources.filter((s) => s.id == null);
    const row = (s, src) => h('tr', null,
      h('td', null, s.name), h('td', null, s.kind),
      h('td', null, h('span', { class: 'state ' + s.state }, s.state), s.last_error ? h('div.error', null, s.last_error) : null,
        s.detail ? h('div.muted', null, s.detail) : null),
      h('td', null, `${s.packets} / ${s.positions} / ${s.errors}`),
      h('td', null, s.last_packet_at ? `${ageShort(s.last_packet_at)} ago` : 'never'),
      h('td.rowactions', null, src ? [
        h('button', { type: 'button', onclick: () => edit(src) }, 'Edit'),
        h('button', { type: 'button', onclick: action(async () => {
          await patch(`/api/ingest/sources/${src.id}`, { enabled: !src.enabled });
          await refresh();
        }) }, src.enabled ? 'Disable' : 'Enable'),
        h('button.danger', { type: 'button', onclick: action(async () => {
          if (!confirm(`Delete ingest source "${src.name}"?`)) return;
          await del(`/api/ingest/sources/${src.id}`);
          await refresh();
        }) }, 'Delete'),
      ] : null));
    const rows = [
      ...sources.map((src) => row(st.get(src.id) || {
        name: src.name, kind: src.kind, state: src.enabled ? 'unknown' : 'disabled', packets: 0, positions: 0, errors: 0,
      }, src)),
      ...inMemory.map((s) => row(s, null)),
    ];
    const d = status.dispatcher;
    clear(statusHost).append(section('Ingest sources',
      rows.length ? table(['Name', 'Kind', 'State', 'Packets / positions / errors', 'Last packet', ''], rows)
        : h('p.muted', null, 'No ingest sources configured.'),
      h('p.hint', null, `Dispatcher: ${d.accepted} accepted, ${d.duplicates} duplicates, ${d.no_event} with no active event, ` +
        `${d.invalid} invalid, ${d.trackers_created} trackers created, ${d.failures} failures.`),
      h('button.primary', { type: 'button', onclick: () => edit(null) }, 'Add source')));
  }

  await refresh();
  const timer = setInterval(() => {
    if (!root.isConnected || !statusHost.isConnected) { clearInterval(timer); return; }
    if (!formHost.children.length) refresh().catch(() => {});
  }, 5000);
}
