// Page chrome shared by /board, /map and /ops: title bar, navigation, connection status, sign-out.

import { post } from '/static/js/api.js';
import { portalLink } from '/static/js/portalsync.js';
import { h } from '/static/js/util.js';

const PAGES = [['/board', 'Board'], ['/map', 'Map'], ['/ops', 'Ops'], ['/log', 'Log'], ['/stats', 'Stats'], ['/admin', 'Admin']];

/** `N` (no modifiers, not typing in a field) or Alt+N opens the new-card modal. Ctrl+N is the browser's. */
function installNewCardShortcut(store) {
  document.addEventListener('keydown', (e) => {
    if (e.code !== 'KeyN' || e.ctrlKey || e.metaKey || e.shiftKey || e.isComposing || e.repeat) return;
    if (!e.altKey) {
      const t = e.target;
      if (t instanceof Element && t.closest('input, textarea, select, [contenteditable=""], [contenteditable="true"]')) return;
    }
    if (document.querySelector('.backdrop')) return; // a dialog is already open
    e.preventDefault();
    import('/static/js/cardmodal.js').then((m) => m.openCardModal(store));
  });
}

export function mountShell(header, { store, current }) {
  const dot = h('span.conn', { title: 'Connection' });
  const eventName = h('span.eventname');
  const who = h('span.who');
  const banner = h('div.offline', { hidden: true, role: 'status' }, 'Connection lost. Reconnecting…');

  function sync() {
    const s = store.state.status;
    dot.className = 'conn ' + s;
    dot.title = s === 'open' ? 'Live' : s === 'unauthorized' ? 'Signed out' : 'Reconnecting…';
    banner.hidden = s === 'open' || s === 'connecting';
    eventName.textContent = store.state.event ? store.state.event.name : '';
    who.textContent = store.state.user ? store.state.user.callsign : '';
  }

  header.append(
    h('strong.brand', null, 'RadioEventManager'),
    h('nav', null, PAGES.map(([href, label]) =>
      h('a' + (current === href ? '.current' : ''), { href }, label))),
    eventName, h('span.spacer'), portalLink(), dot, who,
    h('button.link', { type: 'button', onclick: async () => {
      try { await post('/api/auth/logout'); } finally { location.href = '/login'; }
    } }, 'Sign out'));
  document.body.append(banner); // fixed bottom-left overlay (see .offline in app.css), not in the layout
  if (['/board', '/map', '/ops'].includes(current)) installNewCardShortcut(store);
  store.on('status', sync);
  store.on('event', sync);
  sync();
}
