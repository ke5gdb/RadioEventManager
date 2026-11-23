// Realtime client for /ws (ARCHITECTURE §5).
//
//   import { connect } from '/static/js/ws.js';
//   const rt = connect({
//     onResync: async (hello) => { await reloadEverythingViaRest(); },  // after every (re)connect
//     onStatus: (s) => { /* 'connecting' | 'open' | 'closed' | 'unauthorized' */ },
//   });
//   const off = rt.on('card.upsert', (data, msg) => { ... });   // '*' receives every message
//
// While onResync's promise is pending, incoming messages are buffered and then dispatched in
// order, so socket updates are always applied on top of the freshly fetched REST state.

const BASE_BACKOFF_MS = 500;
const MAX_BACKOFF_MS = 10000;
const CLOSE_UNAUTHORIZED = 4401;

export function connect({ url, onResync, onStatus, onAuthError } = {}) {
  const wsUrl = url || `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`;
  const handlers = new Map();
  let ws = null;
  let attempt = 0;
  let timer = null;
  let stopped = false;
  let status = 'closed';
  let generation = 0;
  let buffer = null; // array while a resync is in flight

  function setStatus(s) {
    status = s;
    try { onStatus?.(s); } catch (e) { console.error('ws onStatus', e); }
  }

  function dispatch(msg) {
    for (const key of [msg.type, '*']) {
      for (const fn of handlers.get(key) || []) {
        try { fn(msg.data, msg); } catch (e) { console.error('ws handler', msg.type, e); }
      }
    }
  }

  async function resync(hello) {
    const gen = generation;
    buffer = [];
    try {
      await onResync?.(hello.data);
    } catch (e) {
      console.error('ws resync failed', e);
    }
    if (gen !== generation) return; // a newer connection owns the buffer now
    const queued = buffer;
    buffer = null;
    queued.forEach(dispatch);
  }

  function open() {
    clearTimeout(timer);
    timer = null;
    if (stopped || ws) return;
    setStatus('connecting');
    const sock = new WebSocket(wsUrl);
    ws = sock;
    const gen = ++generation;

    sock.onmessage = (ev) => {
      if (gen !== generation) return;
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === 'hello') {
        attempt = 0;
        setStatus('open');
        dispatch(msg);
        resync(msg);
        return;
      }
      if (buffer) buffer.push(msg);
      else dispatch(msg);
    };

    sock.onclose = (ev) => {
      if (ws === sock) ws = null;
      if (gen === generation) buffer = null;
      if (stopped) { setStatus('closed'); return; }
      if (ev.code === CLOSE_UNAUTHORIZED) {
        setStatus('unauthorized');
        if (onAuthError) onAuthError();
        else location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search);
        return;
      }
      setStatus('closed');
      scheduleReconnect();
    };
    // onerror is always followed by onclose; nothing to do here.
    sock.onerror = () => {};
  }

  function scheduleReconnect() {
    if (stopped || timer) return;
    const ceiling = Math.min(MAX_BACKOFF_MS, BASE_BACKOFF_MS * 2 ** attempt);
    const delay = ceiling / 2 + Math.random() * (ceiling / 2); // jitter, never above 10 s
    attempt++;
    timer = setTimeout(open, delay);
  }

  // Reconnect right away when the network or the tab comes back instead of waiting out backoff.
  function reconnectNow() {
    if (stopped || ws) return;
    attempt = 0;
    open();
  }
  const onVisible = () => { if (document.visibilityState === 'visible') reconnectNow(); };
  window.addEventListener('online', reconnectNow);
  document.addEventListener('visibilitychange', onVisible);

  open();

  return {
    on(type, fn) {
      if (!handlers.has(type)) handlers.set(type, new Set());
      handlers.get(type).add(fn);
      return () => handlers.get(type)?.delete(fn);
    },
    close() {
      stopped = true;
      clearTimeout(timer);
      window.removeEventListener('online', reconnectNow);
      document.removeEventListener('visibilitychange', onVisible);
      ws?.close(1000);
    },
    get status() { return status; },
  };
}
