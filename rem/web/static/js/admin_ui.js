// Small form helpers shared by the admin panels.

import { h, errorToast, toast } from '/static/js/util.js';

/** Labelled input. type: text|number|date|checkbox|password|select (options = [[value,label]]). */
export function field(label, { type = 'text', value = '', options, ...attrs } = {}) {
  let input;
  if (type === 'select') {
    input = h('select', attrs, options.map(([v, l]) => h('option', { value: v, selected: String(v) === String(value) }, l)));
  } else if (type === 'checkbox') {
    input = h('input', { type, checked: !!value, ...attrs });
    return Object.assign(h('label.check', null, input, label), { input });
  } else {
    input = h('input', { type, value: value ?? '', ...attrs });
  }
  return Object.assign(h('label', null, label, input), { input });
}

/** Wrap an async handler so failures toast instead of throwing; disables the button meanwhile. */
export function action(fn, ok) {
  return async (ev) => {
    const btn = ev?.currentTarget;
    if (btn) btn.disabled = true;
    try {
      await fn(ev);
      if (ok) toast(ok);
    } catch (e) {
      errorToast(e);
    } finally {
      if (btn) btn.disabled = false;
    }
  };
}

export function table(headers, rows) {
  return h('div.tablewrap', null, h('table.admin-table', null,
    h('thead', null, h('tr', null, headers.map((t) => h('th', null, t)))),
    h('tbody', null, rows)));
}

export function section(title, ...children) {
  return h('section.admin-section', null, h('h2', null, title), ...children);
}

export function fmtBytes(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1073741824) return `${(n / 1048576).toFixed(1)} MB`;
  return `${(n / 1073741824).toFixed(2)} GB`;
}

export function noEvent() {
  return h('p.empty', null, 'There is no active event. Create or activate one on the Events tab.');
}
