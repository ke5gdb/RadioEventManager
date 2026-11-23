// Dialogs. `openDialog` returns {el, body, close}.
import { h } from '/static/js/util.js';

const stack = [];

export function openDialog({ title, content, wide = false, onClose } = {}) {
  const backdrop = h('div.backdrop');
  const closeBtn = h('button.icon', { type: 'button', title: 'Close', 'aria-label': 'Close' }, '×');
  const body = h('div.dialog-body', null, content);
  const dlg = h('div.dialog' + (wide ? '.wide' : ''), { role: 'dialog', 'aria-modal': 'true', 'aria-label': title },
    h('header', null, h('h2', null, title), closeBtn), body);
  backdrop.append(dlg);
  let closed = false;
  const self = {
    el: dlg,
    body,
    close() {
      if (closed) return;
      closed = true;
      document.removeEventListener('keydown', onKey, true);
      backdrop.remove();
      stack.splice(stack.indexOf(self), 1);
      onClose?.();
    },
  };
  function onKey(e) {
    if (e.key === 'Escape' && stack[stack.length - 1] === self) { e.stopPropagation(); self.close(); }
  }
  closeBtn.addEventListener('click', () => self.close());
  backdrop.addEventListener('mousedown', (e) => { if (e.target === backdrop) self.close(); });
  document.addEventListener('keydown', onKey, true);
  stack.push(self);
  document.body.append(backdrop);
  dlg.querySelector('input:not([type=hidden]), select, textarea, button.primary')?.focus();
  return self;
}

/** Resolves true/false. */
export function confirmDialog(message, { confirmText = 'OK', danger = false, title = 'Confirm' } = {}) {
  return new Promise((resolve) => {
    let answered = false;
    const done = (v) => { answered = true; dlg.close(); resolve(v); };
    const dlg = openDialog({
      title,
      onClose: () => { if (!answered) resolve(false); },
      content: [
        h('p', null, message),
        h('div.actions', null,
          h('button', { type: 'button', onclick: () => done(false) }, 'Cancel'),
          h('button.primary' + (danger ? '.danger' : ''), { type: 'button', onclick: () => done(true) }, confirmText)),
      ],
    });
  });
}

/** Picks one of `options` ([{value, label, hint?}]). Resolves the value, or null if dismissed. */
export function chooseDialog(title, intro, options) {
  return new Promise((resolve) => {
    let answered = false;
    const pick = (v) => { answered = true; dlg.close(); resolve(v); };
    const dlg = openDialog({
      title,
      onClose: () => { if (!answered) resolve(null); },
      content: [
        intro && h('p', null, intro),
        h('div.choices', null, options.map((o) =>
          h('button.choice', { type: 'button', onclick: () => pick(o.value) },
            h('strong', null, o.label), o.hint && h('small', null, o.hint)))),
      ],
    });
  });
}
