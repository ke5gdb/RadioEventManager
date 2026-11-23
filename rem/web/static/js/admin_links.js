// Admin: links & QR codes (T23): SAG portal (public VPS + Pi local Wi-Fi), volunteer briefing,
// driver cards.

import { get, post, patch } from '/static/js/api.js';
import { h } from '/static/js/util.js';
import { action, section } from '/static/js/admin_ui.js';

const qrImg = (src, alt) => h('img', { src: `${src}?t=${Date.now()}`, alt, width: 160, height: 160 });
const printLink = (href, text) => h('a', { href, target: '_blank', rel: 'noopener' }, text);

// The event-level links section shown on the Events tab (for the active event).
export async function linksSection(ctx, render) {
  const ev = ctx.event;
  if (!ev) return null;
  let links;
  try { links = await get('/api/links'); } catch { return null; }
  const kids = [];

  // Two SAG portals side by side: the public one on the VPS (when sync is configured) and the
  // Pi's own one for riders on the event Wi-Fi/LAN (always on while the event is active).
  const open = h('input', { type: 'checkbox', checked: !!links.portal_open });
  kids.push(h('h3', null, 'SAG request portal'));
  kids.push(h('p', null, h('label', null, open, ' Public (VPS) portal open '),
    h('button', { type: 'button', onclick: action(async () => {
      await patch(`/api/events/${ev.id}`, { portal_open: open.checked });
      await render();
    }, 'Saved (syncs to the portal on the next sync)') }, 'Apply')));

  const portalFig = (src, label, url, alt) => h('figure', null, qrImg(src, alt),
    h('figcaption', null, h('strong', null, label), h('br'), h('code', null, url)));
  kids.push(h('div.row', null,
    links.portal_url ? portalFig('/api/links/portal/qr.svg', 'Public (VPS)', links.portal_url, 'SAG portal QR (public)') : null,
    links.portal_pi_url ? portalFig('/api/links/portal/pi/qr.svg', 'Pi (local Wi-Fi)', links.portal_pi_url, 'SAG portal QR (Pi local Wi-Fi)') : null));
  if (!links.portal_url) {
    kids.push(h('p.muted', null, 'No public (VPS) portal: set REM_PORTAL_SYNC_URL on this Pi.'));
  }
  kids.push(h('p.muted', null, 'The Pi (local Wi-Fi) portal takes requests whenever the event is active; the checkbox above controls only the public portal.'));
  if (links.portal_url || links.portal_pi_url) {
    kids.push(h('p', null, printLink('/print/portal', 'Print bib-card inserts'), ' ',
      h('button.danger', { type: 'button', onclick: action(async () => {
        if (!confirm('Regenerate the portal token? Every QR code already printed or handed out will stop working.')) return;
        await post(`/api/events/${ev.id}/portal-token/regenerate`);
        await render();
      }, 'Token regenerated; reprint the QR codes') }, 'Regenerate token')));
  }

  const v = links.volunteer;
  kids.push(h('h3', null, 'Volunteer map'),
    h('div.row', null,
      v.vps ? h('figure', null, qrImg('/api/links/volunteer/vps/qr.svg', 'Volunteer map QR (internet)'),
        h('figcaption', null, h('code', null, v.vps))) : null,
      h('figure', null, qrImg('/api/links/volunteer/pi/qr.svg', 'Volunteer map QR (LAN)'),
        h('figcaption', null, h('code', null, v.pi)))),
    h('p', null, printLink('/print/volunteer', 'Print volunteer briefing sheet')));

  return section('Links & QR codes', ...kids);
}

// Buttons for one resource's driver link (Resources tab).
export function driverQrButtons(r) {
  if (!r.driver_token) return null;
  return h('span', null,
    h('a', { href: `/print/driver/${r.id}`, target: '_blank', rel: 'noopener' }, ' QR / Print'));
}

export function printAllDrivers() {
  return h('p', null, printLink('/print/drivers', 'Print all driver cards'));
}
