// Settings, syncing, and telling you when either needs attention.
import { $, h } from './dom.js';
import { utc, date, clock, dayName, miles, plural } from './format.js';

export const settings = { current: null };
const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
// "15:00" as this browser writes it
const hour = t => { const [h, m] = t.split(':'); return clock(new Date(2000, 0, 1, h, m)); };
let hooks = {}, following = false;

export function toast(message, bad = false) {
  const el = h('p', { class: bad ? 'bad' : '' }, message);
  $('toasts').append(el);
  setTimeout(() => el.remove(), 6000);
}

async function errorText(res, fallback) {
  try {
    const { detail } = await res.json();
    if (typeof detail === 'string') return detail;
    if (Array.isArray(detail) && detail.length) return detail.map(d => String(d.msg || '').replace(/^Value error, /, '')).join('; ');
  } catch { /* not JSON */ }
  return fallback;
}

function problem(st) {
  const token = 'Make a new one at jwt.comma.ai and save it in Settings.';
  const idle = st.last_synced_at ? Math.floor((Date.now() - utc(st.last_synced_at)) / 36e5) : 0;
  if (st.comma_jwt_set && st.jwt_days_left != null && st.jwt_days_left < 0) {
    return `Your comma token has expired, so new drives aren’t coming in. ${token} comma only lists about 3 days of drives, so do it soon.`;
  }
  if (st.last_sync_status === 'error' && st.last_sync_message) {
    return `The last sync failed. ${st.last_sync_message}${idle >= 36 ? ` The last good one was ${idle} hours ago, and comma only lists about 3 days of drives.` : ''}`;
  }
  if (st.comma_jwt_set && st.jwt_days_left != null && st.jwt_days_left <= 14) {
    return `Your comma token expires in ${plural(st.jwt_days_left, 'day')}. ${token}`;
  }
  if (st.missing_drives > 0 && !st.device_checked_at) {
    return `comma counts ${plural(st.missing_drives, 'drive')} that ${st.missing_drives === 1 ? 'isn’t' : 'aren’t'} here. To get them off the device, switch the car on, wait a minute, then sync.`;
  }
  if (st.estimated_routes > 0) {
    return `${plural(st.estimated_routes, 'drive')} from an older version only ${st.estimated_routes === 1 ? 'has' : 'have'} estimates. They’re measured properly over the next syncs.`;
  }
  return null;
}

function showSync(st) {
  if (following) return;
  $('sync').classList.remove('busy');
  $('sync').classList.toggle('bad', st.last_sync_status === 'error');
  const last = utc(st.last_synced_at);
  const text = st.last_sync_status === 'error' ? ['Sync failed'] : !last ? ['Sync']
    : [h('span', { class: 'wide' }, 'Synced '), dayName(last) === 'Today' ? clock(last) : [dayName(last).toLowerCase() === 'yesterday' ? 'yesterday' : dayName(last), h('span', { class: 'wide' }, `, ${clock(last)}`)]];
  $('sync-text').replaceChildren(...text.flat());
  $('sync').setAttribute('aria-label', `Sync now. ${$('sync-text').textContent}`);
}

export async function refreshSettings() {
  try {
    const res = await fetch('/api/settings');
    if (!res.ok) return;
    const st = settings.current = await res.json();
    showSync(st);

    const message = problem(st);
    $('alert').hidden = !message;
    $('alert-text').textContent = message || '';
    $('alert-settings').hidden = !/token/.test(message || '');

    const expires = utc(st.jwt_expires_at);
    $('jwt-status').textContent = !st.comma_jwt_set ? 'None saved yet.'
      : !expires ? 'One is saved.'
        : st.jwt_days_left < 0 ? `The saved one expired ${date(expires)}.` : `The saved one works until ${date(expires)}.`;
    if (document.activeElement !== $('input-dongle')) $('input-dongle').value = st.dongle_id || '';
    if (document.activeElement !== $('input-sync-time')) $('input-sync-time').value = st.sync_time || '03:00';
    $('sync-schedule').textContent = `Syncs at ${(st.sync_hours || []).map(hour).join(', ')} (${st.user_timezone.replace(/_/g, ' ')}).`;

    const parts = [st.oldest_route_at ? `${plural(st.total_routes_synced, 'drive')} stored, going back to ${date(utc(st.oldest_route_at))}.` : 'None stored yet.'];
    if (st.comma_lifetime_drives != null) parts.push(`comma counts ${plural(st.comma_lifetime_drives, 'drive')} and ${miles(st.comma_lifetime_miles)} miles in total.`);
    if (st.missing_drives > 0 && st.device_checked_at) {
      parts.push(`${st.missing_drives.toLocaleString()} can’t be recovered: the device no longer had them on ${date(utc(st.device_checked_at))}. It deletes its oldest drives when it runs out of space.`);
    }
    $('sync-history').textContent = parts.join(' ');
    hooks.onSettings?.();
  } catch (err) {
    console.error(err);
  }
}

async function follow() {
  if (following) return;
  following = true;
  $('sync').classList.add('busy');
  $('sync-text').textContent = 'Syncing';
  try {
    for (;;) {
      await new Promise(r => setTimeout(r, 1500));
      const res = await fetch('/api/sync/status');
      if (!res.ok) break;
      const st = await res.json();
      if (st.running) {
        if (st.routes_total > 0) $('sync-text').textContent = `${st.routes_done} of ${st.routes_total}`;
        continue;
      }
      if (st.last_sync_message) toast(st.last_sync_message, st.last_sync_status !== 'ok');
      break;
    }
  } catch {
    toast('Lost contact with the server while syncing.', true);
  } finally {
    following = false;
    await refreshSettings();
    hooks.onSynced?.();
  }
}

async function sync() {
  if (following) return;
  try {
    const res = await fetch('/api/sync', { method: 'POST' });
    if (!res.ok) { toast(await errorText(res, 'The sync didn’t start.'), true); return; }
    follow();
  } catch {
    toast('Couldn’t reach the server to sync.', true);
  }
}

async function save(e) {
  e.preventDefault();
  const token = $('input-jwt').value.trim();
  $('form-error').textContent = '';
  try {
    const res = await fetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ comma_jwt: token, dongle_id: $('input-dongle').value, sync_time: $('input-sync-time').value, user_timezone: timezone }),
    });
    if (!res.ok) { $('form-error').textContent = await errorText(res, 'That didn’t save.'); return; }
    $('input-jwt').value = '';  // don't leave the token in the page
    $('settings').close();
    toast('Saved');
    await refreshSettings();
    if (token) sync();
  } catch {
    $('form-error').textContent = 'Couldn’t reach the server.';
  }
}

export function initSettings(callbacks) {
  hooks = callbacks;
  $('sync').addEventListener('click', sync);
  $('settings-form').addEventListener('submit', save);
  for (const id of ['open-settings', 'alert-settings']) $(id).addEventListener('click', () => $('settings').showModal());
  // Join a sync that is already running, such as the one at startup.
  fetch('/api/sync/status').then(r => r.ok ? r.json() : {}).then(st => st.running && follow()).catch(() => {});
}
