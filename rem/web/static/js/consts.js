// Labels and icons for the enums in rem_shared/enums.py.

export const STATUSES = [
  { value: 'requested', label: 'Requested' },
  { value: 'assigned', label: 'Assigned' },
  { value: 'in_route', label: 'In Route' },
  { value: 'complete', label: 'Complete' },
];
export const STATUS_LABEL = Object.fromEntries(STATUSES.map((s) => [s.value, s.label]));

export const CARD_TYPES = [
  { value: 'sag', label: 'SAG', icon: '🚐' },
  { value: 'supply', label: 'Supply', icon: '📦' },
  { value: 'traffic', label: 'Traffic', icon: '🚦' },
  { value: 'other', label: 'Other', icon: '📝' },
];

// `short`: the nature of the request on card faces and map tooltips ("Tapping out"); the
// "Ride:"/"Assist:" prefix is kept only where it would be ambiguous without it.
export const SUBTYPES = [
  { value: 'ride.mechanical', label: 'Ride: mechanical', short: 'Mechanical', icon: '🔧' },
  { value: 'ride.tapping_out', label: 'Ride: tapping out', short: 'Tapping out', icon: '🏳️' },
  { value: 'ride.medical', label: 'Ride: medical', short: 'Medical', icon: '✚' },
  { value: 'ride.other', label: 'Ride: other', short: 'Ride: other', icon: '🚲' },
  { value: 'assist.air', label: 'Assist: air', short: 'Air', icon: '💨' },
  { value: 'assist.tube', label: 'Assist: tube', short: 'Tube', icon: '⭕' },
  { value: 'assist.tools', label: 'Assist: tools', short: 'Tools', icon: '🛠' },
  { value: 'assist.other', label: 'Assist: other', short: 'Assist: other', icon: '🤝' },
];

// Traffic precedence, as on a radiogram (rem_shared/enums.py Precedence).
export const PRECEDENCES = [
  { value: 'routine', label: 'Routine' },
  { value: 'priority', label: 'Priority' },
  { value: 'emergency', label: 'Emergency' },
];

// Per-type labels and which optional fields each card type shows (ARCHITECTURE §4 "Card types").
// `desc` is the label of the free-text field (`description`), `descRequired` makes it required.
export const TYPE_FORM = {
  sag: { title: 'SAG Request', desc: 'Description', descPlaceholder: 'Details: what happened, what the rider needs…', fields: ['subtype', 'bib', 'party', 'phone', 'medical'] },
  traffic: { title: 'Traffic', desc: 'Message', descRequired: true, descPlaceholder: 'e.g. Tell Race Director the route is closed at …', fields: ['recipient', 'from', 'precedence'] },
  supply: { title: 'Supply', desc: 'Item & qty', descRequired: true, descPlaceholder: 'e.g. 2 cases of water, more bananas, police at the intersection', fields: ['requester', 'phone'] },
  other: { title: 'Other', desc: 'Description', descRequired: false, descPlaceholder: 'What is needed', fields: ['phone', 'medical'] },
};

/** Human-readable nature of a SAG request ("Tapping out"), or null. */
export function subtypeShort(subtype) {
  const sub = SUBTYPES.find((s) => s.value === subtype);
  return sub ? sub.short : null;
}

/** 0 = medical or Emergency traffic (top), 1 = Priority traffic, 2 = the rest (cards.urgency_rank). */
export function urgencyRank(c) {
  if (c.is_medical || c.precedence === 'emergency') return 0;
  return c.precedence === 'priority' ? 1 : 2;
}

export function isSnoozed(c, now = Date.now()) {
  return !!c.snoozed_until && new Date(c.snoozed_until).getTime() > now;
}

/** "12:34" (or "1:02:03") until `iso`; "0:00" once it has passed. */
export function countdown(iso, now = Date.now()) {
  const s = Math.max(0, Math.ceil((new Date(iso).getTime() - now) / 1000));
  const hh = Math.floor(s / 3600);
  const mm = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, '0');
  return hh ? `${hh}:${String(mm).padStart(2, '0')}:${ss}` : `${mm}:${ss}`;
}

/** Board order within a column: awake before snoozed, then urgency, priority, age. */
export function compareCards(a, b, status, now = Date.now()) {
  const sa = isSnoozed(a, now);
  const sb = isSnoozed(b, now);
  if (sa !== sb) return sa ? 1 : -1;
  const ua = urgencyRank(a);
  const ub = urgencyRank(b);
  if (ua !== ub) return ua - ub;
  if (a.priority !== b.priority) return b.priority - a.priority;
  if (status === 'complete') return new Date(b.completed_at || 0) - new Date(a.completed_at || 0);
  return new Date(a.status_changed_at) - new Date(b.status_changed_at) || a.number - b.number;
}

export function truncate(text, n) {
  const t = (text || '').replace(/\s+/g, ' ').trim();
  return t.length > n ? t.slice(0, n - 1) + '…' : t;
}

export const RESOLUTIONS = [
  { value: 'completed', label: 'Completed' },
  { value: 'cancelled', label: 'Cancelled' },
  { value: 'duplicate', label: 'Duplicate' },
  { value: 'no_contact', label: 'No contact' },
];

export const SOURCES = [
  { value: 'radio', label: 'Radio' },
  { value: 'phone', label: 'Phone' },
  { value: 'portal', label: 'Portal' },
  { value: 'map', label: 'Map' },
  { value: 'other', label: 'Other' },
];

export const MARKER_KIND_LABEL = {
  rest_stop: 'Rest stop', water: 'Water', medical: 'Medical', hazard: 'Hazard', issue: 'Issue', other: 'Other',
};

export const isRide = (subtype) => !!subtype && subtype.startsWith('ride.');

export function cardIcon(card) {
  const sub = SUBTYPES.find((s) => s.value === card.subtype);
  if (sub) return sub.icon;
  return (CARD_TYPES.find((t) => t.value === card.type) || CARD_TYPES[3]).icon;
}

export function cardTypeLabel(card) {
  const sub = SUBTYPES.find((s) => s.value === card.subtype);
  if (sub) return sub.label;
  return (CARD_TYPES.find((t) => t.value === card.type) || CARD_TYPES[3]).label;
}
