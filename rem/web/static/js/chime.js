// Audible alerts. Synthesized sounds (no audio files, so it works offline): a two-tone chime for
// cards from other operators, a triple-beep for portal cards, and a soft falling chime when a
// snoozed card wakes up.
//
// Browsers keep audio locked until the page gets a user gesture, so `needsUnlock` stays true until
// the first click/keypress anywhere on the page (the board's sound button hints at it meanwhile).

import { lsGet, lsSet } from '/static/js/util.js';

export function createChime() {
  let ctx = null;
  let muted = lsGet('rem.muted', false);
  const listeners = new Set();
  const notify = () => listeners.forEach((fn) => fn());

  function ensureCtx() {
    if (!ctx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return null;
      ctx = new AC();
      ctx.addEventListener('statechange', notify);
    }
    return ctx;
  }

  function unlock() {
    const c = ensureCtx();
    if (c && c.state === 'suspended') c.resume().then(notify, notify);
    notify();
  }
  for (const ev of ['pointerdown', 'keydown']) window.addEventListener(ev, unlock, { once: false, passive: true });

  function tone(freq, start, dur, type = 'sine', gain = 0.25) {
    const c = ctx;
    const osc = c.createOscillator();
    const g = c.createGain();
    osc.type = type;
    osc.frequency.value = freq;
    g.gain.setValueAtTime(0.0001, c.currentTime + start);
    g.gain.exponentialRampToValueAtTime(gain, c.currentTime + start + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, c.currentTime + start + dur);
    osc.connect(g).connect(c.destination);
    osc.start(c.currentTime + start);
    osc.stop(c.currentTime + start + dur + 0.05);
  }

  return {
    /** kind: 'card' | 'portal' | 'wake' */
    play(kind = 'card') {
      if (muted || !ctx || ctx.state !== 'running') return;
      if (kind === 'wake') {
        tone(988, 0, 0.2, 'triangle', 0.2);
        tone(784, 0.18, 0.2, 'triangle', 0.2);
        tone(659, 0.36, 0.35, 'triangle', 0.2);
      } else if (kind === 'portal') {
        tone(880, 0, 0.12, 'square', 0.12);
        tone(880, 0.18, 0.12, 'square', 0.12);
        tone(1175, 0.36, 0.25, 'square', 0.12);
      } else {
        tone(660, 0, 0.18);
        tone(880, 0.16, 0.3);
      }
    },
    get muted() { return muted; },
    setMuted(v) { muted = !!v; lsSet('rem.muted', muted); notify(); },
    get needsUnlock() { return !ctx || ctx.state !== 'running'; },
    onChange(fn) { listeners.add(fn); return () => listeners.delete(fn); },
    unlock,
  };
}
