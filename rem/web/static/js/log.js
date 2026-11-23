// /log: the event activity log (ICS-214 style) with filters, manual entries and exports.
// Live updates arrive as `log.append` over the socket.

import { get, post } from '/static/js/api.js';
import { createStore } from '/static/js/store.js';
import { mountShell } from '/static/js/shell.js';
import { h, clear, errorToast } from '/static/js/util.js';

const store = createStore();
const main = document.getElementById('main');
mountShell(document.getElementById('top'), { store, current: '/log' });

let entries = [];
const filter = { card: '', resource: '', user: '' };
const nameOf = (id) => store.state.resources.get(id)?.name || `#${id}`;

const cardSel = h('select', { 'aria-label': 'Filter by card', onchange: (e) => { filter.card = e.target.value; render(); } });
const resSel = h('select', { 'aria-label': 'Filter by resource', onchange: (e) => { filter.resource = e.target.value; render(); } });
const userSel = h('select', { 'aria-label': 'Filter by operator', onchange: (e) => { filter.user = e.target.value; render(); } });
const tbody = h('tbody');
const count = h('span.muted');
const textIn = h('input', { type: 'text', placeholder: 'Manual log entry', maxLength: 2000, required: true,
  'aria-label': 'Manual log entry' });
const entryCard = h('select', { 'aria-label': 'Related card' });
const entryRes = h('select', { 'aria-label': 'Related resource' });
const exportBar = h('span');

const entryForm = h('form.entry', { onsubmit: async (e) => {
  e.preventDefault();
  const text = textIn.value.trim();
  if (!text) return;
  try {
    const row = await post('/api/log', {
      text,
      card_id: entryCard.value ? Number(entryCard.value) : null,
      resource_id: entryRes.value ? Number(entryRes.value) : null,
    });
    textIn.value = '';
    addEntry(row);
  } catch (err) { errorToast(err); }
} }, textIn, entryCard, entryRes, h('button.primary', { type: 'submit' }, 'Add'));

main.append(
  h('div.bar', null, h('h2', { style: { margin: 0 } }, 'Activity log'), exportBar, count),
  entryForm,
  h('div.bar', null, 'Filter:', cardSel, resSel, userSel),
  h('table', null, h('thead', null, h('tr', null,
    ['Time', 'Operator', 'Related', 'Entry'].map((t) => h('th', null, t)))), tbody));

function addEntry(row) {
  if (entries.some((r) => r.id === row.id)) return;
  entries.push(row);
  entries.sort((a, b) => (a.at < b.at ? -1 : a.at > b.at ? 1 : a.id - b.id));
  render();
}

function fillSelect(sel, first, items, keep) {
  const prev = keep ?? sel.value;
  clear(sel).append(h('option', { value: '' }, first),
    ...items.map(([v, label]) => h('option', { value: v }, label)));
  sel.value = items.some(([v]) => String(v) === String(prev)) ? prev : '';
}

function refreshOptions() {
  const cards = store.cardsList().sort((a, b) => a.number - b.number).map((c) => [c.id, `#${c.number}`]);
  const res = store.resourcesList().sort((a, b) => a.name.localeCompare(b.name)).map((r) => [r.id, r.name]);
  const users = new Map();
  for (const r of entries) if (r.user_id != null) users.set(r.user_id, r.user_callsign || `user ${r.user_id}`);
  fillSelect(cardSel, 'All cards', cards);
  fillSelect(resSel, 'All resources', res);
  fillSelect(userSel, 'All operators', [...users]);
  fillSelect(entryCard, 'No card', cards);
  fillSelect(entryRes, 'No resource', res);
}

function render() {
  const tz = store.state.event?.timezone;
  const rows = entries.filter((r) =>
    (!filter.card || r.card_id === Number(filter.card))
    && (!filter.resource || r.resource_id === Number(filter.resource))
    && (!filter.user || r.user_id === Number(filter.user)));
  const fmt = (iso) => {
    try { return new Date(iso).toLocaleString([], { timeZone: tz }); } catch { return new Date(iso).toLocaleString(); }
  };
  clear(tbody).append(...rows.map((r) => {
    const related = [];
    if (r.card_id != null) related.push(`card ${store.state.cards.get(r.card_id) ? '#' + store.state.cards.get(r.card_id).number : r.card_id}`);
    if (r.resource_id != null) related.push(nameOf(r.resource_id));
    return h('tr' + (r.auto ? '' : '.manual'), null,
      h('td', null, fmt(r.at)), h('td', null, r.user_callsign || (r.auto ? 'system' : '')),
      h('td', null, related.join(', ')), h('td', null, r.text));
  }));
  count.textContent = `${rows.length} of ${entries.length} entries`;
}

async function loadLog() {
  const ev = store.state.event;
  clear(exportBar);
  if (!ev) { entries = []; render(); return; }
  const base = `/api/events/${ev.id}/export`;
  exportBar.append(
    h('a', { href: `${base}/log.csv` }, 'Log CSV'), ' · ',
    h('a', { href: `${base}/cards.csv` }, 'Cards CSV'), ' · ',
    h('a', { href: `${base}/log.html`, target: '_blank', rel: 'noopener' }, 'Printable ICS-214'));
  try {
    entries = await get('/api/log');
  } catch (e) { errorToast(e); return; }
  refreshOptions();
  render();
}

store.on('event', loadLog);
store.on('cards', refreshOptions);
store.on('resources', refreshOptions);
const rt = store.start();
rt.on('log.append', (row) => {
  if (store.state.event && row.event_id === store.state.event.id) { addEntry(row); refreshOptions(); }
});
