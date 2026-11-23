// Reusable Leaflet rendering for routes, mile ticks, markers and resources.
//
// Used by the operator map (map.js in the Pi app) and, later, the volunteer map (T31) on both
// the Pi and the VPS. It takes *plain data* in the ARCHITECTURE "Public JSON API" shapes and has no
// dependency on the operator API, so it must stay free of anything operator-specific:
//
//   route    {id, name, color, visible?, length_m?, geometry: [[lat, lon], ...], cum_dist_m?: [...]}
//   marker   {id, kind, name, lat, lon, notes?}
//   resource {id, name, type, label?, lat, lon, last_seen_at, stale, seats_total, seats_used,
//             course?, speed_mps?}   (course/speed_mps optional: with both present and moving, an arrow shows)
//
//   import { createMapLayers, addBaseLayer } from '/shared/js/maplayers.js';
//   const map = L.map(el);
//   addBaseLayer(L, map);
//   const layers = createMapLayers(L, map, { units: 'mi' });
//   layers.setRoutes(routes); layers.setMarkers(markers); layers.setResources(resources);
//
// Leaflet is passed in (`L`) so this module works with whichever copy the page loaded.

export const METERS_PER_MILE = 1609.344;

// A direction-of-travel arrow shows only at or above this speed (5 mph), so a parked or crawling
// vehicle's noisy course isn't drawn.
export const HEADING_MIN_MPS = 2.2352;
const COMPASS = ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW'];

/** Course in degrees (0-360) when the arrow should show, else null. Needs course AND speed, a
 *  speed >= HEADING_MIN_MPS and a non-stale position. Public data without `course`/`speed_mps`
 *  (e.g. the volunteer map) therefore never shows an arrow. */
export function headingArrowAngle(r) {
  if (!r || r.stale) return null;
  const { course, speed_mps: speed } = r;
  if (course == null || speed == null || !Number.isFinite(course) || !Number.isFinite(speed)) return null;
  if (speed < HEADING_MIN_MPS) return null;
  return ((course % 360) + 360) % 360;
}

/** "heading 270° (W) · 18 mph" (or km/h), or null when no arrow would show. */
export function headingText(r, units = 'mi') {
  const a = headingArrowAngle(r);
  if (a == null) return null;
  const dir = COMPASS[Math.round(a / 45) % 8];
  const spd = units === 'km' ? `${Math.round(r.speed_mps * 3.6)} km/h` : `${Math.round(r.speed_mps * 2.23694)} mph`;
  return `heading ${Math.round(a) % 360}° (${dir}) · ${spd}`;
}

/** Show/hide and rotate the arrow inside a resource marker element, in place. */
export function applyHeading(root, r) {
  const wrap = root?.querySelector?.('.ml-heading');
  if (!wrap) return;
  const a = headingArrowAngle(r);
  wrap.style.display = a == null ? 'none' : 'block';
  if (a != null) wrap.style.transform = `rotate(${a}deg)`;
}

// Default: the Pi's caching tile proxy (T19), which works offline from its cache. The credit line
// comes from the Pi's REM_TILE_ATTRIBUTION (via /tiles/info.json) so it matches whatever tile
// provider is configured. A page served by an app without the proxy (the VPS relay) sets both with
//   <meta name="rem-tile-url" content="https://tile.openstreetmap.org/{z}/{x}/{y}.png">
//   <meta name="rem-tile-attribution" content="&copy; ... OpenStreetMap contributors">
// or passes `url` / `attribution` to addBaseLayer().
const PROXY_URL = '/tiles/{z}/{x}/{y}.png';
const meta = (name) => globalThis.document?.querySelector(`meta[name="${name}"]`)?.content;

export const TILE_URL = meta('rem-tile-url') || PROXY_URL;
export const TILE_ATTRIBUTION = meta('rem-tile-attribution') ||
  '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors';

let proxyInfo = null; // one fetch per page, shared by every map on it
function fetchProxyInfo() {
  proxyInfo ??= fetch('/tiles/info.json')
    .then((r) => (r.ok ? r.json() : null))
    .catch(() => null);
  return proxyInfo;
}

export function addBaseLayer(L, map, url = TILE_URL, attribution = TILE_ATTRIBUTION) {
  const layer = L.tileLayer(url, { maxZoom: 19, attribution }).addTo(map);
  if (url === PROXY_URL) {
    fetchProxyInfo().then((info) => {
      const credit = info?.attribution;
      if (!credit || credit === layer.options.attribution) return;
      map.attributionControl?.removeAttribution(layer.options.attribution);
      layer.options.attribution = credit;
      if (map.hasLayer(layer)) map.attributionControl?.addAttribution(credit);
    });
  }
  return layer;
}

// --- small helpers -----------------------------------------------------------------------------

export function unitMeters(units) { return units === 'km' ? 1000 : METERS_PER_MILE; }

export function haversine(a, b) {
  const R = 6371008.8;
  const rad = Math.PI / 180;
  const dLat = (b[0] - a[0]) * rad;
  const dLon = (b[1] - a[1]) * rad;
  const s = Math.sin(dLat / 2) ** 2 +
    Math.cos(a[0] * rad) * Math.cos(b[0] * rad) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.asin(Math.min(1, Math.sqrt(s)));
}

export function cumulativeDistances(geometry) {
  const out = [0];
  for (let i = 1; i < geometry.length; i++) out.push(out[i - 1] + haversine(geometry[i - 1], geometry[i]));
  return out;
}

/** [lat, lon] at `d` meters along the route (clamped to its ends). */
export function pointAtDistance(geometry, cum, d) {
  if (!geometry.length) return null;
  if (d <= 0) return geometry[0];
  const last = cum.length - 1;
  if (d >= cum[last]) return geometry[last];
  let lo = 0;
  let hi = last;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (cum[mid] <= d) lo = mid; else hi = mid;
  }
  const span = cum[hi] - cum[lo] || 1;
  const f = (d - cum[lo]) / span;
  return [
    geometry[lo][0] + (geometry[hi][0] - geometry[lo][0]) * f,
    geometry[lo][1] + (geometry[hi][1] - geometry[lo][1]) * f,
  ];
}

export function ageText(iso, now = Date.now()) {
  if (!iso) return 'never';
  const s = Math.max(0, Math.round((now - new Date(iso).getTime()) / 1000));
  if (s < 60) return `${s}s ago`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m ago`;
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

const TYPE_STYLE = {
  sag: ['🚐', '#1d6fb8'],
  rest_stop: ['⛺', '#2e8b57'],
  net_control: ['📻', '#6a4c93'],
  sweep: ['🚲', '#b8791d'],
  medical: ['✚', '#c62828'],
  lead: ['🚩', '#2e8b57'],
  chase: ['🚗', '#555'],
  other: ['●', '#666'],
};
const KIND_STYLE = {
  rest_stop: ['⛺', '#2e8b57'],
  water: ['💧', '#1d6fb8'],
  medical: ['✚', '#c62828'],
  hazard: ['⚠', '#d98200'],
  issue: ['❗', '#b3261e'],
  other: ['📍', '#666'],
};
export const RESOURCE_TYPES = Object.keys(TYPE_STYLE);
export const MARKER_KINDS = Object.keys(KIND_STYLE);
export function resourceGlyph(type) { return (TYPE_STYLE[type] || TYPE_STYLE.other)[0]; }
export function markerGlyph(kind) { return (KIND_STYLE[kind] || KIND_STYLE.other)[0]; }

// --- styles (injected once so shared pages need no stylesheet) -----------------------------------

const CSS = `
.ml-ico { background: none; border: 0; }
.ml-bubble { width: 28px; height: 28px; border-radius: 50%; display: grid; place-items: center;
  font-size: 15px; line-height: 1; color: #fff; border: 2px solid #fff; box-shadow: 0 1px 4px rgba(0,0,0,.5);
  position: relative; box-sizing: border-box; }
.ml-label { position: absolute; left: 30px; top: 4px; white-space: nowrap; font: 600 11px system-ui, sans-serif;
  background: rgba(255,255,255,.92); color: #123; border-radius: 3px; padding: 0 4px; box-shadow: 0 0 2px rgba(0,0,0,.4); }
.ml-res.stale { opacity: .45; }
.ml-heading { display: none; position: absolute; left: 0; top: 0; width: 28px; height: 28px; pointer-events: none; }
.ml-heading i { position: absolute; left: 50%; top: -11px; margin-left: -6px; width: 0; height: 0;
  border-left: 6px solid transparent; border-right: 6px solid transparent; border-bottom: 11px solid #fff; }
.ml-heading i::after { content: ''; position: absolute; left: -4px; top: 3px; width: 0; height: 0;
  border-left: 4px solid transparent; border-right: 4px solid transparent; border-bottom: 7px solid #111; }
.ml-res .ml-badge { display: none; position: absolute; left: 30px; top: 18px; font: 700 9px system-ui, sans-serif;
  background: #b3261e; color: #fff; border-radius: 3px; padding: 0 3px; text-transform: uppercase; }
.ml-res.stale .ml-badge { display: block; }
.ml-pin { width: 26px; height: 26px; border-radius: 50% 50% 50% 0; transform: rotate(-45deg); border: 2px solid #fff;
  box-shadow: 0 1px 4px rgba(0,0,0,.5); box-sizing: border-box; }
.ml-pin span { display: block; transform: rotate(45deg); color: #fff; font: 700 10px/22px system-ui, sans-serif; text-align: center; }
.ml-popup h4 { margin: 0 0 .25rem; font-size: 14px; }
.ml-popup dl { margin: 0; display: grid; grid-template-columns: auto 1fr; gap: 1px 8px; font-size: 12px; }
.ml-popup dt { color: #666; }
.ml-popup dd { margin: 0; }
.ml-popup .ml-stale { color: #b3261e; font-weight: 700; }
.ml-swatch { display: inline-block; width: 14px; height: 4px; vertical-align: middle; margin-right: 4px; border-radius: 2px; }
`;

function injectStyles() {
  if (document.getElementById('maplayers-css')) return;
  const s = document.createElement('style');
  s.id = 'maplayers-css';
  s.textContent = CSS;
  document.head.append(s);
}

// --- icons --------------------------------------------------------------------------------------

export function resourceIcon(L, r) {
  const [glyph, color] = TYPE_STYLE[r.type] || TYPE_STYLE.other;
  const root = el('div', 'ml-res' + (r.stale ? ' stale' : ''));
  const bubble = el('div', 'ml-bubble', glyph);
  bubble.style.background = color;
  const heading = el('div', 'ml-heading');
  heading.append(el('i'));
  root.append(heading, bubble, el('span', 'ml-label', r.label || r.name), el('span', 'ml-badge', 'stale'));
  applyHeading(root, r);
  return L.divIcon({ className: 'ml-ico', html: root, iconSize: [28, 28], iconAnchor: [14, 14] });
}

export function markerIcon(L, m) {
  const [glyph, color] = KIND_STYLE[m.kind] || KIND_STYLE.other;
  const bubble = el('div', 'ml-bubble', glyph);
  bubble.style.background = color;
  bubble.style.borderRadius = '6px';
  return L.divIcon({ className: 'ml-ico', html: bubble, iconSize: [28, 28], iconAnchor: [14, 14] });
}

/** A teardrop pin with a short text (used for open cards on the operator map). */
export function pinIcon(L, { color = '#1d6fb8', text = '' } = {}) {
  const pin = el('div', 'ml-pin');
  pin.style.background = color;
  pin.append(el('span', null, text));
  return L.divIcon({ className: 'ml-ico', html: pin, iconSize: [26, 26], iconAnchor: [13, 26] });
}

// --- popups -------------------------------------------------------------------------------------

export function popupRows(title, rows) {
  const root = el('div', 'ml-popup');
  root.append(el('h4', null, title));
  const dl = el('dl');
  for (const [k, v] of rows) {
    if (v == null || v === '') continue;
    dl.append(el('dt', null, k));
    const dd = el('dd');
    if (v instanceof Node) dd.append(v); else dd.textContent = v;
    dl.append(dd);
  }
  root.append(dl);
  return root;
}

export function defaultResourcePopup(r, units = 'mi') {
  const rows = [
    ['Type', r.type],
    ['Last seen', ageText(r.last_seen_at)],
    ['Heading', headingText(r, units)],
  ];
  if (r.seats_total != null) rows.push(['Seats', `${r.seats_used ?? 0}/${r.seats_total}`]);
  const node = popupRows(r.name, rows);
  if (r.stale) node.append(el('div', 'ml-stale', 'No recent position (stale)'));
  return node;
}

export function defaultMarkerPopup(m) {
  return popupRows(m.name, [['Kind', m.kind], ['Notes', m.notes]]);
}

// --- the layer manager ----------------------------------------------------------------------------

export function createMapLayers(L, map, { units = 'mi', layerControl = true } = {}) {
  injectStyles();
  let unitLabel = units === 'km' ? 'km' : 'mi';
  let unitM = unitMeters(units);
  let lastRoutes = [];

  const routes = new Map(); // id -> {data, group, line, ticks1, ticks5}
  const markers = new Map(); // id -> L.Marker
  const resources = new Map(); // id -> {marker, data, sig}
  let routeControl = null;
  let markerOpts = {};
  let resourceOpts = {};

  // Mile ticks: every 1 unit when zoomed in, every 5 when zoomed out.
  const TICK_ZOOM = 13;
  function buildTicks(route, step) {
    const g = L.layerGroup();
    const { geometry } = route.data;
    const cum = route.cum;
    const total = cum[cum.length - 1] || 0;
    for (let i = step; i * unitM <= total; i += step) {
      const p = pointAtDistance(geometry, cum, i * unitM);
      const t = L.circleMarker(p, {
        radius: 4, weight: 2, color: route.data.color, fillColor: '#fff', fillOpacity: 1,
      });
      t.bindTooltip(`${route.data.name} · ${unitLabel} ${i}`, { direction: 'top', offset: [0, -4] });
      g.addLayer(t);
    }
    return g;
  }

  function refreshTicks() {
    const coarse = map.getZoom() < TICK_ZOOM;
    for (const r of routes.values()) {
      for (const g of [r.ticks1, r.ticks5]) if (map.hasLayer(g)) map.removeLayer(g);
      if (!map.hasLayer(r.group)) continue;
      const g = coarse ? r.ticks5 : r.ticks1;
      g.addTo(map);
    }
  }
  map.on('zoomend overlayadd overlayremove', refreshTicks);

  function setRoutes(list) {
    lastRoutes = list;
    for (const r of routes.values()) {
      map.removeLayer(r.group);
      for (const g of [r.ticks1, r.ticks5]) map.removeLayer(g);
    }
    routes.clear();
    if (routeControl) { map.removeControl(routeControl); routeControl = null; }
    const overlays = {};
    for (const data of list) {
      if (!data.geometry || data.geometry.length < 2) continue;
      const cum = data.cum_dist_m && data.cum_dist_m.length === data.geometry.length
        ? data.cum_dist_m : cumulativeDistances(data.geometry);
      const line = L.polyline(data.geometry, { color: data.color || '#d33', weight: 4, opacity: 0.85 });
      line.bindTooltip(data.name, { sticky: true });
      const group = L.layerGroup([line]);
      const route = { data, cum, group, line };
      route.ticks1 = buildTicks(route, 1);
      route.ticks5 = buildTicks(route, 5);
      routes.set(data.id, route);
      if (data.visible !== false) group.addTo(map);
      const swatch = `<span class="ml-swatch" style="background:${/^#[0-9a-f]{3,8}$/i.test(data.color) ? data.color : '#d33'}"></span>`;
      const nameEl = document.createElement('span');
      nameEl.textContent = data.name;
      overlays[swatch + nameEl.innerHTML] = group; // name escaped via textContent round-trip
    }
    if (layerControl && routes.size) routeControl = L.control.layers(null, overlays, { collapsed: routes.size > 6 }).addTo(map);
    refreshTicks();
  }

  /** Switch between 'mi' and 'km' (rebuilds the mile ticks). */
  function setUnits(u) {
    if (u === units) return;
    units = u;
    unitLabel = u === 'km' ? 'km' : 'mi';
    unitM = unitMeters(u);
    setRoutes(lastRoutes);
  }

  function fitToRoutes() {
    const pts = [];
    for (const r of routes.values()) pts.push(...r.data.geometry);
    if (pts.length) map.fitBounds(L.latLngBounds(pts), { padding: [30, 30] });
    return pts.length > 0;
  }

  function setRouteVisible(id, on) {
    const r = routes.get(id);
    if (!r) return;
    if (on) r.group.addTo(map); else map.removeLayer(r.group);
    refreshTicks();
  }

  /** opts: {popup(m) -> Node, draggable, onMoved(m, latlng, revert)} */
  function setMarkers(list, opts = markerOpts) {
    markerOpts = opts;
    const seen = new Set();
    for (const m of list) {
      seen.add(m.id);
      let lm = markers.get(m.id);
      if (!lm) {
        lm = L.marker([m.lat, m.lon], { icon: markerIcon(L, m), keyboard: false });
        lm.bindPopup(() => (markerOpts.popup || defaultMarkerPopup)(lm._m));
        lm.on('dragend', () => {
          const prev = lm._prev;
          const revert = () => lm.setLatLng(prev);
          markerOpts.onMoved?.(lm._m, lm.getLatLng(), revert);
        });
        lm.on('dragstart', () => { lm._prev = L.latLng(lm._m.lat, lm._m.lon); });
        lm.addTo(map);
        markers.set(m.id, lm);
      } else {
        lm.setLatLng([m.lat, m.lon]);
        lm.setIcon(markerIcon(L, m));
      }
      lm._m = m;
      if (markerOpts.draggable) lm.dragging?.enable(); else lm.dragging?.disable();
      lm.options.draggable = !!markerOpts.draggable;
    }
    for (const [id, lm] of markers) {
      if (!seen.has(id)) { map.removeLayer(lm); markers.delete(id); }
    }
  }

  /** opts: {popup(r) -> Node, onClick(r)}. Resources without a position are skipped. */
  function setResources(list, opts = resourceOpts) {
    resourceOpts = opts;
    const seen = new Set();
    for (const r of list) {
      if (r.lat == null || r.lon == null) continue;
      seen.add(r.id);
      const sig = `${r.type}|${r.label || r.name}|${!!r.stale}`;
      let entry = resources.get(r.id);
      if (!entry) {
        const marker = L.marker([r.lat, r.lon], { icon: resourceIcon(L, r), keyboard: false, zIndexOffset: 500 });
        marker.bindPopup(() => (resourceOpts.popup || ((d) => defaultResourcePopup(d, units)))(entry.data));
        marker.on('click', () => resourceOpts.onClick?.(entry.data));
        marker.addTo(map);
        entry = { marker, data: r, sig };
        resources.set(r.id, entry);
      } else {
        entry.marker.setLatLng([r.lat, r.lon]);
        if (entry.sig !== sig) { entry.marker.setIcon(resourceIcon(L, r)); entry.sig = sig; }
        entry.data = r;
        applyHeading(entry.marker.getElement(), r);
      }
    }
    for (const [id, e] of resources) {
      if (!seen.has(id)) { map.removeLayer(e.marker); resources.delete(id); }
    }
  }

  return {
    setRoutes, setMarkers, setResources, setRouteVisible, setUnits, fitToRoutes,
    getMarker: (id) => markers.get(id),
    getResourceMarker: (id) => resources.get(id)?.marker,
    get routeIds() { return [...routes.keys()]; },
    get unitLabel() { return unitLabel; },
  };
}
