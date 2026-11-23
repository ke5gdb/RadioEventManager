// Client-side state for the operator pages: loaded over REST, kept fresh by the /ws socket.
//
//   const store = createStore();
//   store.on('cards', () => render());      // topics: event, routes, resources, cards, markers,
//                                           //         trackers, status, newcard, timeline
//   await store.start();
//
// One store can feed several views (the /ops page shares one between the board and the map).

import { get } from '/static/js/api.js';
import { connect } from '/static/js/ws.js';

export function createStore() {
  const state = {
    user: null,
    event: null, // null while there is no active event
    loaded: false,
    status: 'connecting',
    routes: [],
    resources: new Map(),
    cards: new Map(),
    markers: new Map(),
    trackers: new Map(),
  };
  const listeners = new Map();

  function emit(topic, data) {
    for (const fn of listeners.get(topic) || []) {
      try { fn(data); } catch (e) { console.error('store listener', topic, e); }
    }
  }

  const byId = (list) => new Map(list.map((x) => [x.id, x]));

  async function loadRoutes() {
    state.routes = state.event ? await get(`/api/events/${state.event.id}/routes`) : [];
    emit('routes');
  }

  async function load() {
    if (!state.user) state.user = await get('/api/auth/me');
    try {
      state.event = await get('/api/events/active');
    } catch (e) {
      if (e.status !== 404) throw e;
      state.event = null;
    }
    if (state.event) {
      const [resources, cards, markers, trackers] = await Promise.all([
        get('/api/resources'), get('/api/cards'), get('/api/markers'), get('/api/trackers'),
      ]);
      state.resources = byId(resources);
      state.cards = byId(cards);
      state.markers = byId(markers);
      state.trackers = byId(trackers);
      await loadRoutes();
    } else {
      state.routes = [];
      state.resources = new Map();
      state.cards = new Map();
      state.markers = new Map();
      state.trackers = new Map();
    }
    state.loaded = true;
    for (const t of ['event', 'routes', 'resources', 'cards', 'markers', 'trackers']) emit(t);
  }

  function wire(rt) {
    rt.on('card.upsert', (card) => {
      const isNew = state.loaded && !state.cards.has(card.id);
      state.cards.set(card.id, card);
      emit('cards', card);
      if (isNew && card.created_by !== state.user?.id) emit('newcard', card);
    });
    rt.on('card.timeline', (d) => emit('timeline', d));
    rt.on('resource.upsert', (r) => { state.resources.set(r.id, r); emit('resources', r); });
    rt.on('resource.delete', (d) => { state.resources.delete(d.id); emit('resources', null); });
    rt.on('tracker.upsert', (t) => { state.trackers.set(t.id, t); emit('trackers', t); });
    rt.on('marker.upsert', (m) => { state.markers.set(m.id, m); emit('markers', m); });
    rt.on('marker.delete', (d) => { state.markers.delete(d.id); emit('markers', null); });
    rt.on('route.upsert', () => loadRoutes().catch(console.error));
    rt.on('route.delete', () => loadRoutes().catch(console.error));
    // Event settings (thresholds, units) or the active event changed: reload everything.
    rt.on('event.updated', () => load().catch(console.error));
  }

  return {
    state,
    on(topic, fn) {
      if (!listeners.has(topic)) listeners.set(topic, new Set());
      listeners.get(topic).add(fn);
      return () => listeners.get(topic).delete(fn);
    },
    emit,
    /** Connect the socket (which triggers the first load via onResync). */
    start() {
      const rt = connect({
        onResync: load,
        onStatus: (s) => { state.status = s; emit('status', s); },
      });
      wire(rt);
      return rt;
    },
    reload: load,
    /** Apply a card returned by a mutation right away (the socket echo then repeats it). */
    applyCard(card) {
      state.cards.set(card.id, card);
      emit('cards', card);
    },

    // --- derived helpers ---
    cardsList: () => [...state.cards.values()],
    resourcesList: () => [...state.resources.values()],
    route: (id) => state.routes.find((r) => r.id === id),
    units: () => state.event?.units || 'mi',
    /** Where a card is, as text: "Route 44 mi 12.3", the free text, or coordinates. */
    cardLocation(c) {
      const parts = [];
      if (c.route_name && c.route_mile != null) parts.push(`${c.route_name} ${this.units()} ${c.route_mile.toFixed(1)}`);
      if (c.marker_id && state.markers.get(c.marker_id)) parts.push(state.markers.get(c.marker_id).name);
      if (c.location_text) parts.push(c.location_text);
      if (!parts.length && c.lat != null) parts.push(`${c.lat.toFixed(4)}, ${c.lon.toFixed(4)}`);
      return parts.join(' · ');
    },
  };
}
