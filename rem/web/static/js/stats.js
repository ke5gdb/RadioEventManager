// /stats: post-event statistics with inline SVG charts (no chart library).

import { api } from '/static/js/api.js';
import { createStore } from '/static/js/store.js';
import { mountShell } from '/static/js/shell.js';
import { h } from '/static/js/util.js';

const SVGNS = 'http://www.w3.org/2000/svg';

function svg(tag, attrs, ...kids) {
  const e = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) e.setAttribute(k, v);
  for (const k of kids) e.append(k);
  return e;
}
const text = (x, y, s, attrs) => { const t = svg('text', { x, y, ...attrs }); t.textContent = s; return t; };

/** Bar chart. bars: [{label, count}] */
export function barChart(bars, { width = 640, height = 200, title = '' } = {}) {
  const pad = { l: 30, r: 8, t: 8, b: 44 };
  const max = Math.max(1, ...bars.map((b) => b.count));
  const slot = (width - pad.l - pad.r) / Math.max(1, bars.length);
  const bw = Math.max(1, slot * 0.8);
  const ph = height - pad.t - pad.b;
  const root = svg('svg', { viewBox: `0 0 ${width} ${height}`, role: 'img', 'aria-label': title });
  root.append(svg('line', { x1: pad.l, y1: pad.t + ph, x2: width - pad.r, y2: pad.t + ph, stroke: '#888' }));
  root.append(text(pad.l - 4, pad.t + 8, max, { 'text-anchor': 'end' }), text(pad.l - 4, pad.t + ph, 0, { 'text-anchor': 'end' }));
  const every = Math.ceil(bars.length / 16);
  bars.forEach((b, i) => {
    const bh = (b.count / max) * ph;
    const x = pad.l + i * slot + (slot - bw) / 2;
    const r = svg('rect', { class: 'bar', x, y: pad.t + ph - bh, width: bw, height: bh });
    r.append(svg('title', {}, document.createTextNode(`${b.label}: ${b.count}`)));
    root.append(r);
    if (i % every === 0) {
      const t = text(x + bw / 2, pad.t + ph + 12, b.label, { 'text-anchor': 'end',
        transform: `rotate(-40 ${x + bw / 2} ${pad.t + ph + 12})` });
      root.append(t);
    }
  });
  return root;
}

export function fmtDur(s) {
  if (s == null) return '—';
  const m = Math.round(s / 60);
  if (m < 1) return `${Math.round(s)}s`;
  return m < 60 ? `${m}m` : `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;
}

const table = (head, rows) => h('table', null,
  h('thead', null, h('tr', null, head.map((c, i) => h('th' + (i ? '.n' : ''), null, c)))),
  h('tbody', null, rows.map((r) => h('tr', null, r.map((c, i) => h('td' + (i ? '.n' : ''), null, c))))));

function render(root, s) {
  root.replaceChildren();
  const sec = (title, ...kids) => root.append(h('section', null, h('h2', null, title), ...kids));
  const none = (msg = 'No data.') => h('p.muted', null, msg);

  sec('Summary', h('p', null, `${s.total_cards} cards, ${s.open_cards} still open.`));

  sec('Cards by type and subtype', s.by_type.length
    ? table(['Type / subtype', 'Cards'], s.by_type.flatMap((t) => [
      [h('strong', null, t.type), h('strong', null, t.count)],
      ...Object.entries(t.subtypes).map(([k, n]) => ['\u00a0\u00a0' + k, n]),
    ])) : none());

  const res = Object.entries(s.resolutions);
  sec('Resolutions', res.length ? table(['Resolution', 'Cards'], res) : none());

  sec('Time between stages (median and 90th percentile)',
    table(['Stage', 'Median', 'p90', 'Cards used', 'Left out'],
      Object.values(s.durations).map((d) => [d.label, fmtDur(d.median_s), fmtDur(d.p90_s), d.count, d.left_out])),
    h('p.muted', null, 'Cards that skipped a status have no timestamp for it and are left out of that stage only.'));

  sec('Cards per SAG', s.per_sag.length
    ? table(['SAG', 'Cards', 'Riders transported'], s.per_sag.map((r) => [r.name, r.cards, r.riders_transported]))
    : none());

  sec(`Requests by route and mile (${s.mile_bucket_mi} mile buckets)`,
    ...(s.by_route.length ? s.by_route.map((r) => h('div', null, h('h3', null, r.name),
      barChart(r.buckets.map((b) => ({ label: `${b.from_mi}-${b.to_mi}`, count: b.count })),
        { title: `Requests by mile on ${r.name}`, height: 180 }))) : [none()]),
    s.no_route_location ? h('p.muted', null, `${s.no_route_location} cards have no route location.`) : null);

  sec(`Requests per hour (${s.timezone})`, s.per_hour.length
    ? barChart(s.per_hour.map((p) => ({ label: p.label, count: p.count })), { title: 'Requests per hour' })
    : none());
}

const store = createStore();
mountShell(document.getElementById('top'), { store, current: '/stats' });
const main = document.getElementById('main');
main.append(h('p.muted', null, 'Loading…'));
api('GET', '/api/stats').then((s) => render(main, s)).catch((e) => {
  main.replaceChildren(h('p', null, e.message));
});
store.start();
