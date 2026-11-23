// Entry point for /admin: tabbed panels over the existing REST APIs (admin role required).

import { get } from '/static/js/api.js';
import { createStore } from '/static/js/store.js';
import { mountShell } from '/static/js/shell.js';
import { h, clear, errorToast } from '/static/js/util.js';
import { mountEvents } from '/static/js/admin_events.js';
import { mountRoutes } from '/static/js/admin_routes.js';
import { mountResources, mountTrackers } from '/static/js/admin_resources.js';
import { mountIngest } from '/static/js/admin_ingest.js';
import { mountUsers } from '/static/js/admin_users.js';
import { mountTiles } from '/static/js/admin_tiles.js';

const TABS = [
  ['events', 'Events', mountEvents],
  ['routes', 'Routes', mountRoutes],
  ['resources', 'Resources', mountResources],
  ['trackers', 'Trackers', mountTrackers],
  ['ingest', 'Ingest sources', mountIngest],
  ['users', 'Users', mountUsers],
  ['tiles', 'Tiles', mountTiles],
];

const store = createStore();
const main = document.getElementById('main');
mountShell(document.getElementById('top'), { store, current: '/admin' });

const ctx = {
  event: null, // active event or null
  async loadEvent() {
    try {
      ctx.event = await get('/api/events/active');
    } catch (e) {
      if (e.status !== 404) throw e;
      ctx.event = null;
    }
    return ctx.event;
  },
};

const tabbar = h('div.tabs.admin-tabs', { role: 'tablist' });
const panel = h('div.admin-panel');
main.append(tabbar, panel);

let current = null;
async function show(key) {
  current = key;
  location.hash = key;
  for (const b of tabbar.children) b.classList.toggle('active', b.dataset.key === key);
  clear(panel);
  try {
    await ctx.loadEvent();
    const mount = TABS.find((t) => t[0] === key)[2];
    if (current === key) await mount(panel, ctx);
  } catch (e) {
    panel.append(h('p.error', null, e.status === 403 ? 'The admin pages need an admin account.' : (e.detail || e.message)));
    if (e.status !== 403) errorToast(e);
  }
}

for (const [key, label] of TABS) {
  tabbar.append(h('button', { type: 'button', role: 'tab', dataset: { key }, onclick: () => show(key) }, label));
}
const start = location.hash.slice(1);
show(TABS.some((t) => t[0] === start) ? start : 'events');
store.start();
