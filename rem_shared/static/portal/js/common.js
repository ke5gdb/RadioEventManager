// Small helpers shared by the portal pages (request form, status page), plus the "Your requests"
// list: every status token this device has submitted, kept in localStorage (newest first, at
// most MAX_HISTORY). Riders see these pages: plain language, no radio jargon in any text.

export const $ = (id) => document.getElementById(id);

/** A tel: link for a phone number, or plain text when there's none. */
export function phoneNode(phone, fallback = 'call the event support line') {
  if (!phone) return document.createTextNode(fallback);
  const a = document.createElement('a');
  a.className = 'pt-tel';
  a.href = 'tel:' + phone.replace(/[^\d+]/g, '');
  a.textContent = phone;
  return a;
}

export function setPhone(el, phone, fallback) {
  el.replaceChildren(phoneNode(phone, fallback));
}

export async function getJSON(url) {
  const r = await fetch(url, { headers: { Accept: 'application/json' }, cache: 'no-store' });
  if (!r.ok) {
    const err = new Error(`HTTP ${r.status}`);
    err.status = r.status;
    throw err;
  }
  return r.json();
}

/** Turn a FastAPI error body into one readable message. */
export function errorText(body, status) {
  const d = body && body.detail;
  if (typeof d === 'string') return d;
  if (Array.isArray(d) && d.length) {
    return d.map((e) => String(e.msg || '').replace(/^Value error, /, '')).filter(Boolean).join('; ');
  }
  return `Something went wrong (HTTP ${status}). Please try again, or call us.`;
}

// --- this device's requests ---------------------------------------------------------------------
// Entry: {token, url, portal, bib, label, at, phone, name, other, lat, lon, loctext}. Only on this
// device; every read and write is wrapped in try/catch (private mode, blocked storage...).

export const MAX_HISTORY = 10;
const HISTORY_KEY = 'rem-portal-requests';
const LEGACY_LAST_KEY = 'rem-portal-last-status'; // one-entry store of earlier versions
const CARRY_KEY = 'rem-portal-carry'; // "Request another SAG" hand-over to the form
const CARRY_MAX_AGE_MS = 10 * 60 * 1000;

function tokenOf(url) {
  const m = /\/s\/([^/?#]+)/.exec(url || '');
  return m ? decodeURIComponent(m[1]) : null;
}

export function loadHistory() {
  let list = [];
  try {
    const raw = JSON.parse(localStorage.getItem(HISTORY_KEY) || '[]');
    if (Array.isArray(raw)) list = raw.filter((e) => e && typeof e.token === 'string' && e.token);
  } catch { list = []; }
  try { // fold in the single "last request" an earlier version remembered
    const old = JSON.parse(localStorage.getItem(LEGACY_LAST_KEY) || 'null');
    const tok = old && tokenOf(old.url);
    if (tok && !list.some((e) => e.token === tok)) list.push({ token: tok, url: old.url, at: old.at || null });
  } catch { /* ignore */ }
  list.sort((a, b) => (b.at || 0) - (a.at || 0));
  return list.slice(0, MAX_HISTORY);
}

function saveHistory(list) {
  try {
    localStorage.setItem(HISTORY_KEY, JSON.stringify(list.slice(0, MAX_HISTORY)));
    localStorage.removeItem(LEGACY_LAST_KEY);
  } catch { /* ignore */ }
}

/** Add (or move to the top) a request this device just submitted. */
export function rememberRequest(entry) {
  if (!entry || !entry.token) return;
  const list = loadHistory().filter((e) => e.token !== entry.token);
  list.unshift({ ...entry, at: entry.at || Date.now() });
  saveHistory(list);
}

export function findRequest(token) {
  return loadHistory().find((e) => e.token === token) || null;
}

export function forgetRequest(token) {
  saveHistory(loadHistory().filter((e) => e.token !== token));
}

export function clearHistory() {
  try {
    localStorage.removeItem(HISTORY_KEY);
    localStorage.removeItem(LEGACY_LAST_KEY);
  } catch { /* ignore */ }
}

// --- "Request another SAG" hand-over ------------------------------------------------------------
// The status page leaves the requester's phone and name (and the earlier location, offered only
// behind a "use same location" button) for the form; the form takes it once. The rider's bib is
// never carried over.

export function saveCarry(entry) {
  const carry = {
    at: Date.now(),
    phone: entry?.phone || '',
    name: entry?.name || '',
    other: !!entry?.other,
    location: entry && (entry.lat != null || entry.loctext)
      ? { lat: entry.lat ?? null, lon: entry.lon ?? null, loctext: entry.loctext || '' } : null,
  };
  try { localStorage.setItem(CARRY_KEY, JSON.stringify(carry)); } catch { /* ignore */ }
}

export function takeCarry() {
  let carry = null;
  try {
    carry = JSON.parse(localStorage.getItem(CARRY_KEY) || 'null');
    localStorage.removeItem(CARRY_KEY);
  } catch { carry = null; }
  if (!carry || !carry.at || Date.now() - carry.at > CARRY_MAX_AGE_MS) return null;
  return carry;
}

// --- the "Your requests" list -------------------------------------------------------------------

const FINISHED = new Set(['complete', 'cancelled']);

function fmtWhen(ms) {
  if (!ms) return '';
  const d = new Date(ms);
  const t = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  return d.toDateString() === new Date().toDateString()
    ? t : `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${t}`;
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

/**
 * Render this device's requests into `section` (a .pt-card with a <ul> inside). Each entry shows
 * the rider's bib, the request type, the time and its current stage (from the status endpoint).
 * Finished ones are dimmed; ones that no longer resolve say so and can be removed.
 * Returns a function that refreshes the stages.
 */
export function mountHistory(section, { current = null } = {}) {
  const list = section.querySelector('ul');
  const clearBtn = section.querySelector('[data-clear]');
  const live = new Map(); // token -> status | 'gone'

  function draw() {
    const entries = loadHistory();
    section.hidden = entries.length === 0;
    list.replaceChildren(...entries.map((e) => {
      const st = live.get(e.token);
      const gone = st === 'gone';
      const li = el('li', 'pt-hist-item');
      if (gone) li.classList.add('gone');
      else if (st && FINISHED.has(st.stage)) li.classList.add('done');
      if (e.token === current) li.classList.add('current');

      const bib = (st && !gone && st.bib) || e.bib;
      const label = (st && !gone && st.request_label) || e.label || 'Request';
      const when = e.at || (st && !gone && st.submitted_at ? Date.parse(st.submitted_at) : null);
      const main = el(e.token === current || gone ? 'div' : 'a', 'pt-hist-main');
      if (main.tagName === 'A') main.href = e.url || `/s/${encodeURIComponent(e.token)}`;
      main.append(
        el('strong', null, bib ? `Bib ${bib}` : 'Request'),
        el('span', 'pt-hist-label', label),
        el('span', 'pt-hist-when', fmtWhen(when)),
      );
      const stage = el('span', 'pt-hist-stage');
      if (gone) stage.textContent = 'No longer available';
      else if (st) stage.textContent = st.stage_label;
      else stage.textContent = '…';
      if (e.token === current) stage.textContent += ' (this page)';
      main.append(stage);
      li.append(main);
      if (gone) {
        const rm = el('button', 'pt-hist-remove', 'Remove');
        rm.type = 'button';
        rm.addEventListener('click', () => { forgetRequest(e.token); live.delete(e.token); draw(); });
        li.append(rm);
      }
      return li;
    }));
  }

  async function refresh() {
    const entries = loadHistory();
    await Promise.all(entries.map(async (e) => {
      try {
        live.set(e.token, await getJSON(`/api/portal/status/${encodeURIComponent(e.token)}`));
      } catch (err) {
        if (err.status === 404) live.set(e.token, 'gone'); // purged or unknown
      }
    }));
    draw();
  }

  clearBtn?.addEventListener('click', () => {
    if (!confirm('Clear the list of requests on this device? Their status links keep working.')) return;
    clearHistory();
    live.clear();
    draw();
  });
  draw();
  refresh();
  return refresh;
}
