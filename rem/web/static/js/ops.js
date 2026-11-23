// Combined operations view: map and board side by side with a draggable splitter.
// Both views share one store, so there is one socket and one copy of the data.

import { h, lsGet, lsSet } from '/static/js/util.js';
import { mountBoard } from '/static/js/board.js';
import { mountMap } from '/static/js/map.js';

const MIN_PCT = 20;
const MAX_PCT = 80;

export function mountOps(root, { store, chime }) {
  const mapPane = h('div.pane.map-pane');
  const splitter = h('div.splitter', { role: 'separator', 'aria-orientation': 'vertical', tabindex: 0,
    title: 'Drag to resize' });
  const boardPane = h('div.pane.board-pane');
  const wrap = h('div.ops', null, mapPane, splitter, boardPane);
  root.append(wrap);

  let pct = lsGet('rem.ops.split', 50); // map width, % of the page
  const apply = () => {
    pct = Math.min(MAX_PCT, Math.max(MIN_PCT, pct));
    mapPane.style.flex = `0 0 ${pct}%`;
  };
  apply();

  const map = mountMap(mapPane, { store });
  mountBoard(boardPane, { store, chime });

  let dragging = false;
  const move = (clientX) => {
    const rect = wrap.getBoundingClientRect();
    pct = ((clientX - rect.left) / rect.width) * 100;
    apply();
    map.invalidate();
  };
  splitter.addEventListener('pointerdown', (e) => {
    dragging = true;
    splitter.setPointerCapture(e.pointerId);
    wrap.classList.add('dragging');
    e.preventDefault();
  });
  splitter.addEventListener('pointermove', (e) => { if (dragging) move(e.clientX); });
  const end = () => {
    if (!dragging) return;
    dragging = false;
    wrap.classList.remove('dragging');
    lsSet('rem.ops.split', pct);
    map.invalidate();
  };
  splitter.addEventListener('pointerup', end);
  splitter.addEventListener('pointercancel', end);
  splitter.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      pct += e.key === 'ArrowLeft' ? -2 : 2;
      apply(); lsSet('rem.ops.split', pct); map.invalidate();
    }
  });
  window.addEventListener('resize', () => map.invalidate());
  // Stacked layout on narrow screens needs a refresh once the CSS has applied.
  setTimeout(() => map.invalidate(), 0);
}
