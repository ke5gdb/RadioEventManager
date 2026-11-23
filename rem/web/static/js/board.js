// The Kanban board: Requested -> Assigned -> In Route -> Complete.
//
//   mountBoard(rootElement, { store, chime })  -> { destroy() }
//
// Everything is rendered from `store` state, so a drop only has to call the API; the card then moves
// when the server's card.upsert comes back (and a failed call simply re-renders the old position).
//
// Snoozed cards stay in their column, dimmed and sorted to the bottom with a countdown, and don't
// age-highlight. The server wakes them at expiry (card.upsert + a `snooze_expired` timeline entry);
// every board then chimes once and flashes the card.

import { post } from '/static/js/api.js';
import { h, clear, toast, errorToast, ageMin, ageShort, lsGet, lsSet } from '/static/js/util.js';
import {
  STATUSES, CARD_TYPES, TYPE_FORM, cardIcon, cardTypeLabel, isRide, subtypeShort, isSnoozed,
  countdown, compareCards,
} from '/static/js/consts.js';
import { openCardModal } from '/static/js/cardmodal.js';
import {
  openAssignPicker, pickResolution, createCardPanel, openSnoozePicker, unsnoozeCard,
} from '/static/js/cardpanel.js';

export function mountBoard(root, { store, chime }) {
  const prefs = lsGet('rem.board', { types: [], hideComplete: true, hideCompleteMin: 60 });
  const flashing = new Set();
  let dragging = false;
  let dirty = false;

  // --- toolbar ---
  const chipBox = h('div.chips');
  const hideChk = h('input', { type: 'checkbox', checked: prefs.hideComplete });
  const hideMin = h('input', { type: 'number', min: 1, max: 1440, value: prefs.hideCompleteMin, 'aria-label': 'Minutes' });
  // Any pointerdown on the page unlocks audio (chime.js). A press that only unlocks it must not
  // also flip the mute state, so remember whether audio was still locked when the press began.
  let lockedAtPress = false;
  const muteBtn = h('button', {
    type: 'button',
    onpointerdown: () => { lockedAtPress = chime.needsUnlock; },
    onclick: () => {
      if (lockedAtPress && !chime.muted) { chime.unlock(); lockedAtPress = false; return; }
      lockedAtPress = false;
      chime.setMuted(!chime.muted);
    },
  });
  const savePrefs = () => { lsSet('rem.board', prefs); render(); };
  hideChk.addEventListener('change', () => { prefs.hideComplete = hideChk.checked; savePrefs(); });
  hideMin.addEventListener('change', () => { prefs.hideCompleteMin = Math.max(1, parseInt(hideMin.value, 10) || 60); savePrefs(); });

  const toolbar = h('div.toolbar', null,
    h('button.primary', { type: 'button', title: 'New card (N)', onclick: () => openCardModal(store) }, '+ New card'),
    chipBox,
    h('label.check', null, hideChk, ' Hide Complete older than ', hideMin, ' min'),
    muteBtn);

  function syncSound() {
    const locked = !chime.muted && chime.needsUnlock;
    muteBtn.textContent = chime.muted ? '🔕 Sound off' : locked ? '🔔 Click to enable sound' : '🔔 Sound on';
    muteBtn.title = locked ? 'Click to enable sound alerts (browsers keep audio off until you click)' : '';
  }

  // --- columns ---
  const lists = {};
  const counts = {};
  const cols = h('div.columns', null, STATUSES.map((s) => {
    lists[s.value] = h('div.col-list', { dataset: { status: s.value } });
    counts[s.value] = h('span.count');
    return h('section.col.' + s.value, null, h('header', null, h('h3', null, s.label), counts[s.value]), lists[s.value]);
  }));
  const empty = h('div.empty', { hidden: true });
  const panelHost = h('div.panelhost');
  const main = h('div.board-main', null, toolbar, empty, cols);
  const wrap = h('div.board', null, main, panelHost);
  root.append(wrap);
  const panel = createCardPanel(store, panelHost);

  for (const status of Object.keys(lists)) {
    // eslint-disable-next-line no-undef
    new Sortable(lists[status], {
      group: 'cards',
      sort: false,
      draggable: '.card',
      animation: 120,
      delay: 180,
      delayOnTouchOnly: true,
      ghostClass: 'ghost',
      onStart: () => { dragging = true; },
      onEnd: (evt) => { dragging = false; onDrop(evt); },
    });
  }

  async function onDrop(evt) {
    const card = store.state.cards.get(Number(evt.item.dataset.id));
    const target = evt.to.dataset.status;
    if (!card || evt.to === evt.from || card.status === target) { render(); return; }
    try {
      let resolution;
      if (target === 'complete') {
        resolution = await pickResolution(card);
        if (!resolution) { render(); return; }
      }
      const res = await post(`/api/cards/${card.id}/status`, { status: target, ...(resolution ? { resolution } : {}) });
      for (const w of res.warnings || []) toast(w, 'warn');
      store.applyCard(res);
      // A card dropped on Assigned with nobody assigned yet: ask who.
      if (target === 'assigned' && res.assigned_resource_id == null) openAssignPicker(store, res);
    } catch (e) {
      errorToast(e);
      render();
    }
  }

  // --- rendering ---
  function settings() { return store.state.event?.settings || {}; }

  function agingClass(c) {
    if (isSnoozed(c)) return ''; // a snoozed card doesn't age-highlight
    const s = settings();
    const thr = c.status === 'requested' ? s.aging_requested_min : c.status === 'assigned' ? s.aging_assigned_min : null;
    if (!thr) return '';
    const age = ageMin(c.status_changed_at);
    return age >= thr * 2 ? 'aged2' : age >= thr ? 'aged' : '';
  }

  function sortCards(list, status) {
    const now = Date.now();
    return list.sort((a, b) => compareCards(a, b, status, now));
  }

  function isVisible(c) {
    if (prefs.types.length && !prefs.types.includes(c.type)) return false;
    if (c.status === 'complete' && prefs.hideComplete && ageMin(c.completed_at || c.status_changed_at) > prefs.hideCompleteMin) return false;
    return true;
  }

  /** Line 1 ("SAG Request · bib 1234", "Traffic · to Race Director") and line 2 of a card face. */
  function headline(c) {
    const title = (TYPE_FORM[c.type] || TYPE_FORM.other).title;
    const dot = ' · ';
    if (c.type === 'traffic') {
      return [
        h('div.line', null, h('strong', null, title), c.recipient && [dot, 'to ', h('strong', null, c.recipient)]),
        c.requester_name && h('div.sub', null, `from ${c.requester_name}`),
      ];
    }
    if (c.type === 'supply') {
      return [h('div.line', null, h('strong', null, title), c.requester_name && [dot, h('strong', null, c.requester_name)])];
    }
    if (c.type === 'sag') {
      const nature = subtypeShort(c.subtype);
      const riders = isRide(c.subtype) && c.party_size > 1 ? `${c.party_size} riders` : null;
      return [
        h('div.line', null, h('strong', null, title), c.bib && [dot, 'bib ', h('strong', null, c.bib)]),
        (nature || riders) && h('div.nature', null, [nature, riders].filter(Boolean).join(' · ')),
      ];
    }
    return [h('div.line', null, h('strong', null, title))];
  }

  function cardEl(c) {
    const res = c.assigned_resource_id != null ? store.state.resources.get(c.assigned_resource_id) : null;
    const resName = c.assigned_resource_name || res?.name;
    const where = store.cardLocation(c);
    const snoozed = isSnoozed(c);
    const emergency = c.precedence === 'emergency';
    const classes = [
      c.is_medical ? 'medical' : '', emergency ? 'emergency' : '', c.precedence === 'priority' ? 'priority' : '',
      snoozed ? 'snoozed' : '', agingClass(c), flashing.has(c.id) ? 'flash' : '',
      panel.cardId === c.id ? 'selected' : '',
    ].filter(Boolean);
    const stop = (fn) => (e) => { e.stopPropagation(); fn(); };
    const open = c.status !== 'complete';
    return h('article.card' + (classes.length ? '.' + classes.join('.') : ''), {
      dataset: { id: c.id },
      tabindex: 0,
      onclick: () => panel.show(c.id),
      onkeydown: (e) => { if (e.key === 'Enter') panel.show(c.id); },
    },
    h('div.top', null,
      h('span.num', null, `#${c.number}`),
      h('span.icon', { title: cardTypeLabel(c) }, cardIcon(c)),
      c.is_medical && h('span.badge.medical', null, 'MEDICAL'),
      emergency && h('span.badge.emergency', null, 'EMERGENCY'),
      c.precedence === 'priority' && h('span.badge.priority', null, 'PRIORITY'),
      c.priority > 0 && h('span.badge.prio', null, `P${c.priority}`),
      h('span.age', { title: 'Time since last status change' }, ageShort(c.status_changed_at))),
    headline(c),
    c.description && h('div.desc', null, c.description),
    where && h('div.where', null, '📍 ', where),
    resName && h('div.who', null, '→ ', resName,
      res?.seats_total != null && h('small', null, ` ${res.seats_used}/${res.seats_total} seats`)),
    c.status === 'complete' && c.resolution && h('div.res', null, c.resolution.replace('_', ' ')),
    snoozed && h('div.snooze', { title: `Snoozed${c.snoozed_by_callsign ? ' by ' + c.snoozed_by_callsign : ''}` },
      '💤 snoozed ', h('span', { dataset: { until: c.snoozed_until } }, countdown(c.snoozed_until))),
    (c.status === 'requested' || (open && (snoozed || c.type === 'traffic'))) && h('div.quickrow', null,
      c.status === 'requested' && h('button.quick', { type: 'button', onclick: stop(() => openAssignPicker(store, c)) }, 'Assign…'),
      open && snoozed && h('button.quick', { type: 'button', onclick: stop(() => unsnoozeCard(store, c)) }, 'Unsnooze'),
      open && !snoozed && c.type === 'traffic' && h('button.quick', { type: 'button', onclick: stop(() => openSnoozePicker(store, c)) }, '💤 Snooze…')));
  }

  function renderChips() {
    clear(chipBox);
    for (const t of CARD_TYPES) {
      const on = prefs.types.includes(t.value);
      chipBox.append(h('button.chip' + (on ? '.on' : ''), { type: 'button', 'aria-pressed': String(on),
        onclick: () => {
          prefs.types = on ? prefs.types.filter((x) => x !== t.value) : [...prefs.types, t.value];
          lsSet('rem.board', prefs);
          renderChips();
          render();
        } }, t.icon + ' ' + t.label));
    }
  }

  function render() {
    if (dragging) { dirty = true; return; }
    dirty = false;
    const event = store.state.event;
    empty.hidden = !!event || !store.state.loaded;
    cols.hidden = !event;
    toolbar.hidden = !event;
    if (!event) {
      empty.textContent = 'There is no active event. An admin needs to activate one.';
      return;
    }
    const groups = Object.fromEntries(STATUSES.map((s) => [s.value, []]));
    for (const c of store.cardsList()) if (isVisible(c)) groups[c.status]?.push(c);
    for (const s of STATUSES) {
      const list = sortCards(groups[s.value], s.value);
      counts[s.value].textContent = String(list.length);
      lists[s.value].replaceChildren(...list.map(cardEl));
    }
    syncSound();
  }

  function flash(id) {
    flashing.add(id);
    render();
    setTimeout(() => { flashing.delete(id); render(); }, 6000);
  }

  // --- live updates ---
  const offs = [
    store.on('cards', render), store.on('resources', render), store.on('markers', render),
    store.on('routes', render), store.on('event', render),
    store.on('newcard', (c) => {
      chime.play(c.source === 'portal' || c.portal_submission_id ? 'portal' : 'card');
      flash(c.id);
    }),
    // The server woke a snoozed card (its card.upsert came just before): chime once and flash it.
    store.on('timeline', (d) => {
      if (d?.entry?.kind !== 'snooze_expired') return;
      chime.play('wake');
      flash(d.card_id);
    }),
    chime.onChange(syncSound),
  ];
  // Ages and aging colors move with the clock.
  const tick = setInterval(() => { if (!document.hidden) render(); }, 15000);
  const dragWatch = setInterval(() => { if (!dragging && dirty) render(); }, 500);
  // Snooze countdowns tick every second without re-rendering the whole board.
  const countdownTick = setInterval(() => {
    if (document.hidden) return;
    const now = Date.now();
    for (const el of wrap.querySelectorAll('[data-until]')) {
      el.textContent = new Date(el.dataset.until).getTime() > now ? countdown(el.dataset.until, now) : 'waking…';
    }
  }, 1000);

  renderChips();
  syncSound();
  render();

  return {
    panel,
    destroy() {
      offs.forEach((o) => o());
      clearInterval(tick); clearInterval(dragWatch); clearInterval(countdownTick);
      root.replaceChildren();
    },
  };
}
