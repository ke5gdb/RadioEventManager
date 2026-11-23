// SAG request form (T21), shared by the VPS portal and the Pi's own portal (same API shapes,
// rem_shared/portal.py). Token comes from the URL /e/{portal_token}.
// Location: browser geolocation + a draggable pin; if that's denied, tap the map and/or describe it.
// The bib is always the rider who needs help; the callback phone (and optional name) belong to
// whoever fills in the form, who may be asking for someone else ("I'm asking for someone else").
// "Request another SAG" on the status page opens this form with `#another`: the phone, name and
// "someone else" choice are filled in from takeCarry(); the bib never is, and the earlier location
// only when the user taps "Use same location as before".
import { addBaseLayer, createMapLayers } from '/shared/js/maplayers.js';
import { $, errorText, getJSON, mountHistory, rememberRequest, setPhone, takeCarry } from './common.js';

const token = decodeURIComponent(location.pathname.split('/').filter(Boolean)[1] || '');
let info = null;
let map = null;
let pin = null;
let accCircle = null;
let accuracy = null; // meters, from geolocation; null once the pin is moved by hand
let pinLocked = false; // placed by hand / "same location": an automatic fix must not move it
let group = null; // 'ride' | 'assist'
let subtype = null;
let carry = null; // from "Request another SAG"

function showClosed(phone) {
  $('pt-form').hidden = true;
  $('pt-closed').hidden = false;
  const call = $('pt-closed-call');
  if (phone) {
    call.replaceChildren('call us at ');
    const s = document.createElement('span');
    setPhone(s, phone);
    call.append(s);
  } else {
    call.replaceChildren('call the event support line');
  }
}

function radio(name, value, label, checked, onChange) {
  const wrap = document.createElement('label');
  wrap.className = 'pt-choice';
  const input = document.createElement('input');
  input.type = 'radio';
  input.name = name;
  input.value = value;
  input.checked = checked;
  input.addEventListener('change', () => onChange(value));
  wrap.append(input, document.createTextNode(label));
  return wrap;
}

function renderChoices() {
  const options = $('f-options');
  const g = info.choices.find((c) => c.group === group);
  options.replaceChildren(...(g ? g.options.map((o) => radio('subtype', o.value, o.label, o.value === subtype, (v) => { subtype = v; })) : []));
  // Put the sub-options directly under the chosen group, not after the whole group list.
  const items = [];
  for (const c of info.choices) {
    items.push(radio('group', c.group, c.label, c.group === group, (v) => {
      group = v;
      subtype = null;
      renderChoices();
    }));
    if (c.group === group) items.push(options);
  }
  $('f-groups').replaceChildren(...items);
  options.hidden = !g;
  $('f-party-wrap').hidden = group !== 'ride';
}

/** Labels for "asking for myself" vs "asking for someone else". */
function applyWho() {
  const other = $('f-other').checked;
  $('f-bib-label').textContent = other ? "Rider's bib number" : 'Your bib number';
  $('f-bib-hint').textContent = other ? 'The bib of the rider who needs help.' : 'The bib you are wearing.';
  $('f-name-hint').textContent = other ? "Optional: so we know who we're calling" : 'Optional';
  $('f-phone-hint').textContent = other
    ? "We'll call you on this number (not the rider)."
    : "We'll call this number if we need to reach you.";
  $('f-where').textContent = other ? 'Where is the rider?' : 'Where are you?';
}

function setLocMsg(text, warn = false) {
  const el = $('f-locmsg');
  el.textContent = text;
  el.classList.toggle('warn', warn);
  $('f-loctext-hint').textContent = warn
    ? 'Please describe the location: road, intersection, landmark'
    : 'Optional: road, intersection, landmark';
}

function placePin(latlng, acc) {
  accuracy = acc ?? null;
  if (!pin) {
    pin = L.marker(latlng, { draggable: true, autoPan: true }).addTo(map);
    pin.on('dragend', () => { accuracy = null; pinLocked = true; clearAccuracy(); setLocMsg('Pin placed. Thanks!'); });
  } else {
    pin.setLatLng(latlng);
  }
  clearAccuracy();
  if (acc != null) accCircle = L.circle(latlng, { radius: acc, weight: 1, fillOpacity: 0.1 }).addTo(map);
}

function clearAccuracy() {
  if (accCircle) { map.removeLayer(accCircle); accCircle = null; }
}

/** Browser geolocation. `manual`: the user tapped "Use my location" (may move a placed pin). */
function locate(manual = false) {
  // Browsers only allow geolocation on https (or localhost). Over plain http, e.g. the Pi on the
  // event Wi-Fi, they refuse without ever prompting, so say that instead of "blocked".
  if (!window.isSecureContext) {
    setLocMsg("Your phone can't share its location over this link. Tap the map at the spot, or describe it below.", true);
    return;
  }
  if (!('geolocation' in navigator)) {
    setLocMsg("Your browser can't share its location. Tap the map at the spot, or describe it below.", true);
    return;
  }
  if (manual) pinLocked = false;
  setLocMsg('Finding your location...');
  navigator.geolocation.getCurrentPosition(
    (pos) => {
      if (pinLocked) { setLocMsg('Pin placed. Drag it to adjust.'); return; }
      const ll = [pos.coords.latitude, pos.coords.longitude];
      placePin(ll, pos.coords.accuracy);
      map.setView(ll, 16);
      setLocMsg(`Found you (within about ${Math.round(pos.coords.accuracy)} m). Drag the pin if it's off.`);
    },
    (err) => {
      if (pinLocked) return;
      const denied = err && err.code === 1;
      setLocMsg(denied
        ? 'Location is blocked. Tap the map at the spot, or describe it below.'
        : "Couldn't get your location. Tap the map at the spot, or describe it below.", true);
    },
    { enableHighAccuracy: true, timeout: 15000, maximumAge: 30000 },
  );
}

function initMap() {
  map = L.map('f-map');
  map.setView([39, -98], 4);
  addBaseLayer(L, map);
  const layers = createMapLayers(L, map, { units: info.units, layerControl: false });
  layers.setRoutes(info.routes.map((r) => ({ ...r, visible: true })));
  layers.fitToRoutes?.();
  map.on('click', (e) => {
    placePin(e.latlng, null);
    pinLocked = true;
    setLocMsg('Pin placed. Drag it to adjust.');
  });
}

function initRoutes() {
  if (!info.routes.length) return;
  const sel = $('f-route');
  for (const r of info.routes) {
    const o = document.createElement('option');
    o.value = String(r.id);
    o.textContent = r.name;
    sel.append(o);
  }
  $('f-route-wrap').hidden = false;
}

/** "Request another SAG": fill in who is asking (never the bib); offer the earlier location. */
function applyCarry() {
  if (!carry) return;
  $('f-phone').value = carry.phone || '';
  $('f-name').value = carry.name || '';
  $('f-other').checked = !!carry.other;
  $('pt-another').hidden = false;
  const loc = carry.location;
  if (!loc) return;
  const btn = $('f-sameloc');
  btn.hidden = false;
  btn.addEventListener('click', () => {
    if (loc.lat != null && loc.lon != null) {
      placePin([loc.lat, loc.lon], null);
      pinLocked = true;
      map.setView([loc.lat, loc.lon], 16);
    }
    if (loc.loctext) $('f-loctext').value = loc.loctext;
    setLocMsg('Using the same location as before. Drag the pin if it has changed.');
  });
}

function formError(msg) {
  const el = $('f-error');
  el.textContent = msg;
  el.hidden = !msg;
  if (msg) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
}

function subtypeLabel(value) {
  for (const g of info.choices) {
    const o = g.options.find((x) => x.value === value);
    if (o) return `${g.label}: ${o.label}`;
  }
  return value;
}

async function submit(ev) {
  ev.preventDefault();
  formError('');
  const other = $('f-other').checked;
  const bib = $('f-bib').value.trim();
  const name = $('f-name').value.trim();
  const phone = $('f-phone').value.trim();
  const locText = $('f-loctext').value.trim();
  if (!bib) return formError(other ? "Please enter the rider's bib number." : 'Please enter your bib number.');
  if (phone.replace(/\D/g, '').length < 7) return formError('Please enter a phone number we can call back.');
  if (!subtype) return formError('Please choose what you need.');
  if (!pin && !locText) return formError('Please mark the spot on the map or describe the location.');
  const ll = pin ? pin.getLatLng() : null;
  const body = {
    bib,
    callback_phone: phone,
    requester_name: name || null,
    for_someone_else: other,
    subtype,
    party_size: group === 'ride' ? Math.max(1, Math.min(10, parseInt($('f-party').value, 10) || 1)) : 1,
    description: $('f-desc').value.trim() || null,
    lat: ll ? ll.lat : null,
    lon: ll ? ll.lng : null,
    accuracy_m: ll ? accuracy : null,
    location_text: locText || null,
    route_id: $('f-route').value ? parseInt($('f-route').value, 10) : null,
  };
  const btn = $('f-submit');
  btn.disabled = true;
  btn.textContent = 'Sending...';
  try {
    const r = await fetch(`/api/portal/${encodeURIComponent(token)}/requests`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await r.json().catch(() => null);
    if (!r.ok) {
      if (r.status === 403) showClosed(info.net_control_phone);
      formError(errorText(data, r.status));
      return;
    }
    rememberRequest({
      token: data.status_token,
      url: data.status_url,
      portal: location.pathname,
      bib: bib.toUpperCase(),
      label: subtypeLabel(subtype),
      at: Date.now(),
      phone,
      name,
      other,
      lat: body.lat,
      lon: body.lon,
      loctext: locText,
    });
    location.href = data.status_url;
  } catch {
    formError('No connection. Check your signal and try again, or call us.');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Send request';
  }
}

async function main() {
  if (location.hash === '#another') {
    carry = takeCarry();
    history.replaceState(null, '', location.pathname + location.search);
  }
  mountHistory($('pt-history'));
  try {
    info = await getJSON(`/api/portal/${encodeURIComponent(token)}`);
  } catch {
    $('pt-event').textContent = 'SAG request';
    showClosed(null);
    $('pt-closed-call').textContent = 'check your signal and reload, or call the event support line';
    return;
  }
  if (info.event_name) { $('pt-event').textContent = info.event_name; document.title = `SAG request - ${info.event_name}`; }
  if (!info.open) return showClosed(info.net_control_phone);
  setPhone($('pt-phone'), info.net_control_phone, '-');
  $('pt-form').hidden = false;
  renderChoices();
  initRoutes();
  initMap();
  applyCarry();
  applyWho();
  $('f-other').addEventListener('change', applyWho);
  $('f-locate').addEventListener('click', () => locate(true));
  $('pt-form').addEventListener('submit', submit);
  locate();
}

main();
