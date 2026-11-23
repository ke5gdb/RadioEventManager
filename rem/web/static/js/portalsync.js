// Portal link indicator for the page header (T22): green / amber / red with the last-contact time.
// Hidden when the Pi has no portal configured (REM_PORTAL_SYNC_URL unset).

import { get } from '/static/js/api.js';
import { ageShort, fmtTime, h } from '/static/js/util.js';

const POLL_MS = 10000;
const WORDS = { green: 'linked', amber: 'link unstable', red: 'link down' };

export function portalLink() {
  const dot = h('span.dot');
  const text = h('span.txt', null, 'Portal');
  const el = h('span.portal-link', { hidden: true, role: 'status' }, dot, text);
  let last = null;

  function render() {
    const s = last;
    if (!s || !s.enabled) { el.hidden = true; return; }
    el.hidden = false;
    el.className = 'portal-link ' + s.state;
    const seen = s.last_contact_at;
    text.textContent = s.state === 'green' || !seen ? 'Portal' : `Portal ${fmtTime(seen)}`;
    const lines = [`Portal ${WORDS[s.state] || s.state}`];
    lines.push(seen ? `Last contact ${fmtTime(seen)} (${ageShort(seen)} ago)` : 'Never reached the portal');
    if (s.last_error && s.last_error_at && (!seen || s.last_error_at >= seen)) {
      lines.push(`Last error ${fmtTime(s.last_error_at)}: ${s.last_error}`);
    }
    el.title = lines.join('\n');
  }

  async function refresh() {
    try { last = await get('/api/sync/status'); } catch { /* keep the last known state */ }
    render();
  }

  refresh();
  setInterval(refresh, POLL_MS);
  return el;
}
