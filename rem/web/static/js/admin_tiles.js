// Admin: tile cache report and pre-cache job controls (T19 API).

import { get, post, del } from '/static/js/api.js';
import { h, clear } from '/static/js/util.js';
import { field, action, section, fmtBytes, noEvent } from '/static/js/admin_ui.js';

export async function mountTiles(root, ctx) {
  const reportHost = h('div');
  const jobHost = h('div');
  const formHost = h('div');
  root.append(reportHost, formHost, jobHost);
  let timer = null;

  async function drawReport() {
    const r = await get('/api/tiles/cache');
    clear(reportHost).append(section('Tile cache',
      h('p', null, `${r.tiles} tiles, ${fmtBytes(r.bytes)} at ${r.path}`),
      h('p.hint', null, `Source: ${r.tile_url}. Upstream: ${r.upstream_online == null ? 'not contacted yet' : r.upstream_online ? 'online' : 'offline'}` +
        (r.last_upstream_error ? ` (${r.last_upstream_error})` : '')),
      r.precache_allowed ? null : h('p.error', null, r.precache_blocked_reason || 'Pre-caching is disabled for this tile source.'),
      h('button.danger', { type: 'button', onclick: action(async () => {
        if (!confirm('Delete every cached tile?')) return;
        await del('/api/tiles/cache');
        await drawReport();
      }, 'Cache cleared') }, 'Clear cache')));
    return r;
  }

  async function drawJob() {
    const s = await get('/api/tiles/precache');
    clear(jobHost).append(section('Pre-cache job',
      h('p', null, `State: ${s.state}` + (s.total ? ` - ${s.done}/${s.total} tiles (${s.percent.toFixed(0)}%), ` +
        `${s.fetched} fetched, ${s.skipped} already cached, ${s.failed} failed, ${fmtBytes(s.bytes)}` : '')),
      s.total ? h('progress', { max: 100, value: s.percent }) : null,
      s.error ? h('p.error', null, s.error) : null,
      h('div.actions', null,
        s.state === 'running' ? h('button', { type: 'button', onclick: action(async () => {
          await post('/api/tiles/precache/cancel');
          await drawJob();
        }) }, 'Cancel') : null,
        s.resumable && s.state !== 'running' ? h('button', { type: 'button', onclick: action(async () => {
          await post('/api/tiles/precache/resume');
          await drawJob();
          poll();
        }) }, 'Resume') : null)));
    return s;
  }

  function poll() {
    clearInterval(timer);
    timer = setInterval(async () => {
      if (!jobHost.isConnected) { clearInterval(timer); return; }
      try {
        const s = await drawJob();
        if (s.state !== 'running') { clearInterval(timer); await drawReport(); }
      } catch { clearInterval(timer); }
    }, 2000);
  }

  function drawForm(report) {
    if (!ctx.event) { clear(formHost).append(noEvent()); return; }
    const f = {
      min: field('Min zoom', { type: 'number', min: 0, max: 18, value: 10 }),
      max: field('Max zoom', { type: 'number', min: 0, max: 18, value: 16 }),
      buf: field('Buffer around routes (km)', { type: 'number', min: 0, max: 50, step: 'any', value: 2 }),
    };
    const out = h('p');
    const body = () => ({
      event_id: ctx.event.id, min_zoom: Number(f.min.input.value), max_zoom: Number(f.max.input.value),
      buffer_km: Number(f.buf.input.value),
    });
    const estimate = action(async () => {
      const e = await post('/api/tiles/precache/estimate', body());
      out.textContent = `${e.tiles} tiles cover the routes (${e.cached} cached, ${e.to_fetch} to fetch), ` +
        `about ${fmtBytes(e.est_bytes)}.` + (e.allowed ? '' : ` Not allowed: ${e.reason}`);
    });
    clear(formHost).append(section(`Pre-cache tiles for ${ctx.event.name}`,
      h('div.formgrid', null, f.min, f.max, f.buf),
      h('div.actions', null,
        h('button', { type: 'button', onclick: estimate }, 'Estimate'),
        h('button.primary', { type: 'button', disabled: !report.precache_allowed, onclick: action(async () => {
          await post('/api/tiles/precache', body());
          await drawJob();
          poll();
        }) }, 'Start')),
      out));
  }

  const report = await drawReport();
  drawForm(report);
  const s = await drawJob();
  if (s.state === 'running') poll();
}
