export const plural = (n, one, many = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : many}`;

// 7.4, 25.7, 252, 3,692
export function miles(value) {
  const v = value || 0, digits = v < 99.95 ? 1 : 0;
  return v.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

export const percent = value => `${Math.round(value)}%`;

export function duration(seconds) {
  const min = Math.round((seconds || 0) / 60);
  return min < 60 ? `${min} min` : `${Math.floor(min / 60)} h ${min % 60} min`;
}

// Times from the server are UTC without saying so.
export function utc(iso) {
  if (!iso) return null;
  const d = new Date(/Z|[+-]\d\d:\d\d$/.test(iso) ? iso : `${iso}Z`);
  return isNaN(d) ? null : d;
}

// "2026-12-23" as that day here, not in UTC.
export const localDay = iso => new Date(`${iso}T00:00:00`);

const midnight = d => new Date(d.getFullYear(), d.getMonth(), d.getDate());

export function dayName(d, { long = false } = {}) {
  const ago = Math.round((midnight(new Date()) - midnight(d)) / 864e5);
  if (ago === 0) return 'Today';
  if (ago === 1) return 'Yesterday';
  if (ago > 1 && ago < 7) return d.toLocaleDateString(undefined, { weekday: long ? 'long' : 'short' });
  const year = d.getFullYear() === new Date().getFullYear() ? undefined : 'numeric';
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year, weekday: long ? 'short' : undefined });
}

export const clock = d => d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
export const date = d => d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });

// "Fairy Tale Model v1.1 (November 20, 2026) via JetLink" -> "Fairy Tale v1.1"
export function modelName(name) {
  if (!name) return 'Unknown model';
  return name
    .replace(/^#\d+ (?=\S)/, '')
    .replace(/ \([A-Z][a-z]+ \d{1,2}, \d{4}\)/g, '')
    .replace(/ Model(?= v\d| via JetLink| \+|$)/g, '')
    .replace(/ via JetLink/g, '').replace(/ \(Default\)/g, '').replace(/^Mixed: /, '');
}
export const isJetlink = name => / via JetLink$/.test(name || '');

export const measured = r => r.engagement_source === 'events' && r.engaged_miles != null;
