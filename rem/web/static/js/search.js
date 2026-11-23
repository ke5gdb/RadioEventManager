// Search box with typeahead (T20), used by the map and by the card modal's Search tab.
//
//   const box = createSearchBox({ onPick(result) {...}, placeholder });  // box.el, box.focus(), box.clear()
//
// Typing searches local data only (miles, markers, resources, cards). Nominatim's policy forbids
// search-as-you-type, so place lookup runs only on Enter or the "Search places" button.

import { get } from '/static/js/api.js';
import { h, debounce } from '/static/js/util.js';

const KIND_ICON = { mile: '🧭', marker: '📍', resource: '🚐', card: '📝', place: '🌐' };

export function createSearchBox({ onPick, placeholder = 'Mile (e.g. "route 44 mile 12"), marker, SAG, #card, bib, address…' } = {}) {
  const input = h('input', { type: 'search', placeholder, autocomplete: 'off', 'aria-label': 'Search' });
  const placesBtn = h('button', { type: 'button', disabled: true, onclick: () => run(true) }, 'Search places');
  const results = h('div.results', { role: 'listbox' });
  const status = h('p.hint', { hidden: true });
  const el = h('div.searchbox', null, h('div.row', null, input, placesBtn), status, results);
  let seq = 0; // drop answers to superseded searches

  function setStatus(text) { status.textContent = text || ''; status.hidden = !text; }

  function render(items) {
    results.replaceChildren(...items.map((r) => h('button.result', { type: 'button', role: 'option', onclick: () => onPick?.(r) },
      h('span.kind', { title: r.kind }, KIND_ICON[r.kind] || ''), ' ', r.label,
      r.detail && h('small', null, ` · ${r.detail}`),
      r.kind !== 'place' && r.lat == null && h('small', null, ' · no map position'))));
  }

  async function run(places) {
    const q = input.value.trim();
    const mine = ++seq;
    if (q.length < 2) {
      results.replaceChildren(); setStatus(''); placesBtn.disabled = true;
      return;
    }
    placesBtn.disabled = false;
    if (places) setStatus('Searching places…');
    try {
      const data = await get(`/api/search?q=${encodeURIComponent(q)}&places=${places ? 'true' : 'false'}`);
      if (mine !== seq) return;
      render(data.results);
      if (data.online === false) setStatus('Place search needs an internet connection and is unavailable. Local results only.');
      else if (!data.results.length) setStatus(places ? 'No matches.' : 'No local matches. Press Enter to search places.');
      else setStatus('');
    } catch (e) {
      if (mine !== seq) return;
      results.replaceChildren();
      setStatus(`Search failed: ${e.detail || e.message}`);
    }
  }

  input.addEventListener('input', debounce(() => run(false), 200));
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); run(true); }
    else if (e.key === 'ArrowDown') { e.preventDefault(); results.querySelector('button')?.focus(); }
  });
  results.addEventListener('keydown', (e) => {
    const items = [...results.querySelectorAll('button')];
    const i = items.indexOf(document.activeElement);
    if (e.key === 'ArrowDown') { e.preventDefault(); items[Math.min(i + 1, items.length - 1)]?.focus(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); if (i <= 0) input.focus(); else items[i - 1].focus(); }
  });

  return {
    el,
    input,
    focus: () => input.focus(),
    clear() { input.value = ''; seq++; results.replaceChildren(); setStatus(''); placesBtn.disabled = true; },
  };
}
