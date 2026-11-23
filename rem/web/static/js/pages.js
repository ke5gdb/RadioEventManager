// Entry point for /board, /map and /ops. The page's <body data-page="board|map|ops"> picks the view.

import { createStore } from '/static/js/store.js';
import { createChime } from '/static/js/chime.js';
import { mountShell } from '/static/js/shell.js';
import { mountBoard } from '/static/js/board.js';
import { mountMap } from '/static/js/map.js';
import { mountOps } from '/static/js/ops.js';

const page = document.body.dataset.page;
const store = createStore();
const main = document.getElementById('main');
mountShell(document.getElementById('top'), { store, current: '/' + page });

if (page === 'board') mountBoard(main, { store, chime: createChime() });
else if (page === 'map') mountMap(main, { store });
else if (page === 'ops') mountOps(main, { store, chime: createChime() });

store.start();
