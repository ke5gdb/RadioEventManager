// How operators see a resource: its name and callsign/label plus the driver's name, e.g.
// "SAG 3 · Jane D. (KE5ABC-3)". Riders see only "SAG 3 · driver Jane D." (portal status page);
// operators never lose the callsign.

/** "SAG 3 · Jane D. (KE5ABC-3)", "SAG 3 (KE5ABC-3)", "SAG 3 · Jane D." or "SAG 3". */
export function operatorName(r) {
  if (!r) return '';
  let s = r.name || '';
  if (r.driver_name) s += ` · ${r.driver_name}`;
  if (r.label) s += ` (${r.label})`;
  return s;
}

/** The part after the name: " · Jane D. (KE5ABC-3)" (empty when neither is set). */
export function operatorExtra(r) {
  if (!r) return '';
  return operatorName(r).slice((r.name || '').length);
}
