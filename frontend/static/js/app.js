import { $, h, s, mascot, icon, calm } from './dom.js';
import { miles, percent, plural, duration, utc, localDay, dayName, clock, date, modelName, isJetlink, measured } from './format.js';
import { DriveView, stretches, thumb, strip } from './trace.js';
import { DRIVERS, timeline, clockGrid, lengths, modelRace, longRoad } from './charts.js';
import { initSettings, refreshSettings, settings, toast } from './settings.js';

const PAGE = 40;
const PERIOD = { '7d': 'in the last 7 days', '30d': 'in the last 30 days', all: '' };
const BEFORE = { '7d': 'the week before', '30d': 'the month before' };

const saved = localStorage.getItem('range');
const state = { range: PERIOD[saved] != null ? saved : '7d', recent: [], at: 0, list: [], summary: null };
let stage, sheet;

async function get(path, params) {
  const res = await fetch(`${path}?${new URLSearchParams(params)}`);
  if (!res.ok) throw new Error(`${path}: ${res.status}`);
  return res.json();
}

// --- loading -------------------------------------------------------------------

let request = 0;
export async function load({ keepDrive = false } = {}) {
  const mine = ++request;
  document.body.classList.add('loading');
  for (const b of document.querySelectorAll('[data-range]')) b.setAttribute('aria-pressed', b.dataset.range === state.range);
  try {
    const [data, recent] = await Promise.all([
      get('/api/analytics', { range_type: state.range }),
      get('/api/routes', { range_type: state.range, parked: false, limit: 60 }),
    ]);
    if (mine !== request) return;  // a newer choice is on its way
    const shown = keepDrive && state.recent[state.at]?.route_name;
    state.summary = data.summary;
    state.recent = recent;
    state.at = Math.max(0, recent.findIndex(r => r.route_name === shown));
    render(data);
    await loadList();
  } catch (err) {
    console.error(err);
    toast('Couldn’t load your drives. Is the server still running?', true);
  } finally {
    if (mine === request) document.body.classList.remove('loading');
  }
}

function render({ summary, timeline: bars, timeline_unit: unit }) {
  const never = !summary.records.length && !summary.total_drives && state.range === 'all';
  const nothing = !summary.total_drives;
  $('empty').hidden = !never;
  $('intro').hidden = never;
  $('report').hidden = never;
  if (never) { renderEmpty(); return; }

  renderStory(summary);
  $('stage').hidden = !state.recent.length;
  $('film').hidden = state.recent.length < 2;
  $('stage-view').classList.toggle('flat', !state.recent.some(r => r.trace));
  $('film').replaceChildren(...state.recent.map((r, i) => {
    const start = utc(r.start_time);
    return h('li', {}, h('button', { type: 'button', 'aria-label': `${dayName(start, { long: true })}, ${clock(start)}, ${miles(r.distance)} miles, ${takeovers(r)}`,
      onclick: () => { state.at = i; renderStage(true); } }, thumb(r, 64), h('span', {}, dayName(start))));
  }));
  if (state.recent.length) renderStage(true);

  for (const el of document.querySelectorAll('#report > section:not(#road)')) el.hidden = nothing;
  if (!nothing) {
    renderTimeline(bars, unit);
    renderHabits(summary);
    renderModels(summary.models);
  }
  renderRoad(summary);
}

function renderEmpty() {
  const token = settings.current?.comma_jwt_set;
  $('empty').replaceChildren(
    s('svg', { viewBox: '-1.6 -1.5 3.2 4.2', class: 'big-mascot', 'aria-hidden': 'true' }, mascot(1, token ? 'asleep' : 'awake')),
    h('h2', {}, token ? 'No drives yet.' : 'First, a token.'),
    h('p', {}, token ? 'Sync to fetch your drives from comma. The first time takes a minute.'
      : 'It lets this dashboard read your drives from comma. It stays on this server.'),
    h('button', { class: 'primary', type: 'button', onclick: () => $(token ? 'sync' : 'open-settings').click() }, token ? 'Sync now' : 'Add your token'));
}

// --- the top of the page -------------------------------------------------------

const change = (now, before, unit) => before == null || now == null ? null : `was ${unit(before)} ${BEFORE[state.range]}`;

export function renderStory(sum = state.summary) {
  if (!sum) return;
  const when = PERIOD[state.range], has = sum.measured_miles > 0;
  $('headline').textContent = !sum.total_drives ? `No drives ${when || 'yet'}.`
    : !has ? `${miles(sum.total_miles)} miles${when && ` ${when}`}, not measured yet.`
      : state.range === 'all' ? `Comma has driven ${miles(sum.engaged_miles)} of your ${miles(sum.measured_miles)} miles.`
        : `Comma drove ${miles(sum.engaged_miles)} of your ${miles(sum.measured_miles)} miles ${when}.`;

  const before = sum.previous;
  const figure = (value, unit, label, note) => h('div', {}, h('dt', {}, label), h('dd', {}, h('b', {}, value), unit && h('span', {}, unit)), note && h('dd', { class: 'small' }, note));
  $('figures').replaceChildren(...(has ? [
    figure(percent(sum.overall_engagement_percentage), '', 'driven by comma', change(sum.overall_engagement_percentage, before?.engagement_percentage, percent)),
    sum.total_disengagements
      ? figure(miles(sum.miles_per_disengagement), 'mi', 'between takeovers', change(sum.miles_per_disengagement, before?.miles_per_disengagement, v => `${miles(v)} mi`))
      : figure('0', '', 'takeovers', change(0, before?.miles_per_disengagement, v => `one every ${miles(v)} mi`)),
    figure(miles(sum.longest_clean_drive_miles), 'mi', 'longest stretch without one'),
  ] : []));

  const notes = [];
  const unmeasured = sum.total_drives - sum.measured_drives;
  if (unmeasured > 0) notes.push(`${plural(unmeasured, 'drive')} (${miles(sum.total_miles - sum.measured_miles)} mi) not included: comma has no engagement data for ${unmeasured === 1 ? 'it' : 'them'} yet.`);
  const life = state.range === 'all' && settings.current;
  if (life?.comma_lifetime_drives > sum.total_drives) {
    notes.push(`comma counts ${life.comma_lifetime_drives.toLocaleString()} drives and ${miles(life.comma_lifetime_miles)} miles over the device’s life; ${sum.total_drives.toLocaleString()} are stored here.`);
  }
  $('coverage').textContent = notes.join(' ');
}

// Who drove, in words: "Fairy Tale v1.1 on JetLink, then CD210"
function driverText(r) {
  if (!r.model_name) return null;
  if (r.big_model && r.small_model && r.jetlink_share > .03 && r.jetlink_share < .97) return `${modelName(r.big_model)} on JetLink (${percent(r.jetlink_share * 100)}) and ${modelName(r.small_model)}`;
  return modelName(r.model_name) + (isJetlink(r.model_name) ? ' on JetLink' : '');
}

const takeovers = r => !measured(r) ? 'not measured yet' : r.disengagement_count ? plural(r.disengagement_count, 'takeover') : 'no takeovers';

function legend(r) {
  const parts = stretches(r), kinds = new Set(parts.map(p => p.kind));
  // The log is gone, so where JetLink drove isn't known, only how much.
  const vague = r.trace && !r.jetlink_trace && r.jetlink_share > .03 && r.jetlink_share < .97 ? ', mostly' : '';
  const item = (cls, text) => h('li', {}, h('i', { class: cls }), text);
  return [
    kinds.has('comma') && item('comma', (r.small_model || r.model_name ? modelName(r.small_model || r.model_name) : 'comma') + vague),
    kinds.has('jet') && item('jet', `JetLink${vague}`),
    kinds.has('steer') && item('steer', 'only steering'),
    kinds.has('you') && item('you', 'you'),
    kinds.has('unknown') && item('unknown', 'not measured'),
    r.trace && r.disengagement_count > 0 && h('li', {}, icon('comma'), 'takeover'),
    r.jetlink_trace && r.waiting_disengagements > 0 && h('li', { class: 'hollow' }, icon('comma'), 'takeover that let JetLink in'),
  ].filter(Boolean);
}

function renderStage(animate) {
  const r = state.recent[state.at], start = utc(r.start_time);
  $('stage-text').replaceChildren(
    h('h3', {}, h('button', { type: 'button', onclick: () => openDrive(r) }, `${dayName(start, { long: true })}, ${clock(start)}`)),
    h('p', {}, `${miles(r.distance)} mi in ${duration(r.duration)}, ${takeovers(r)}`));
  $('legend').replaceChildren(...legend(r));
  const film = $('film');
  [...film.children].forEach((li, i) => li.firstChild.setAttribute('aria-pressed', i === state.at));
  const li = film.children[state.at];
  if (li) film.scrollTo({ left: li.offsetLeft - film.clientWidth / 2 + li.clientWidth / 2, behavior: animate && !calm() ? 'smooth' : 'auto' });
  $('replay').disabled = !r.trace;
  stage.show(r, { animate });
}

function step(by) {
  const to = state.at + by;
  if (to < 0 || to >= state.recent.length) return;
  state.at = to;
  renderStage(true);
}

// --- the report ----------------------------------------------------------------

function renderTimeline(bars, unit) {
  const total = b => DRIVERS.reduce((sum, [, key]) => sum + b[key], 0);
  const best = bars.reduce((a, b) => total(b) > total(a) ? b : a, bars[0]);
  const d = localDay(best.start);
  const name = unit === 'month' ? d.toLocaleDateString(undefined, { month: 'long', year: 'numeric' })
    : unit === 'week' ? `The week of ${d.toLocaleDateString(undefined, { month: 'long', day: 'numeric' })}`
      : bars.length <= 7 ? dayName(d, { long: true }) : d.toLocaleDateString(undefined, { month: 'long', day: 'numeric' });
  $('timeline-title').textContent = `${name} was the big one: ${miles(total(best))} miles.`;
  $('timeline-legend').replaceChildren(...DRIVERS.map(([kind, key, label]) => [kind, bars.reduce((sum, b) => sum + b[key], 0), label])
    .filter(([, sum]) => sum >= .05).map(([kind, sum, label]) => h('li', {}, h('i', { class: kind }), h('b', {}, `${miles(sum)} mi`), label)));
  timeline($('timeline'), bars, unit);
}

function renderHabits(sum) {
  const known = lengths($('lengths'), sum.categories).sort((a, b) => b.engagement_percentage - a.engagement_percentage);
  $('lengths-title').textContent = known.length > 1 ? `Comma does the most on ${known[0].name.toLowerCase()}.` : 'Short trips and long ones';
  const busiest = sum.weekly_heatmap.reduce((a, b) => b.miles > a.miles ? b : a);
  const slot = ['nights', 'mornings', 'afternoons', 'evenings'][busiest.slot_index];
  const day = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'][busiest.day_index];
  $('clock-title').textContent = busiest.miles ? `Most of it on ${day} ${slot}.` : 'When you drive';
  clockGrid($('clock'), sum.weekly_heatmap);
}

function renderModels(models) {
  $('models').hidden = !models.some(m => m.name);
  if ($('models').hidden) return;
  const rows = modelRace($('race'), models);
  const [first, second] = rows;
  // A lead only counts when it's clear and both have been tested enough.
  const fair = rows.filter(m => m.fair);
  const clear = fair.length > 1 && fair[0].reach >= fair[1].reach * 1.25 && fair[1].disengagements >= 5;
  $('models-title').textContent = !second ? `${first?.label ?? 'One model'} did all the driving.`
    : fair.length < 2 ? 'Too early to pick a favorite model.'
      : clear ? `${fair[0].label} goes the furthest on its own.` : `It’s close between ${fair[0].label} and ${fair[1].label}.`;
}

function renderRoad(sum) {
  const total = sum.lifetime_engaged_miles;
  $('road').hidden = !total;
  if (!total) return;
  const { next, last } = longRoad($('long-road'), total);
  $('road-title').textContent = last ? `Comma has driven you the length of ${last[2]}.` : 'The long road starts here.';
  $('road-lead').textContent = next
    ? `${miles(total)} comma miles so far. ${miles(next[0] - total)} more and you’ve covered ${next[2]}.`
    : `${miles(total)} comma miles. There is no further.`;

  const text = {
    clean_stretch: r => [`${miles(r.value)} mi`, 'without a takeover'],
    longest_drive: r => [`${miles(r.value)} mi`, 'the longest drive'],
    best_day: r => [`${miles(r.value)} mi`, 'by comma in one day'],
    clean_run: r => [plural(r.value, 'drive'), 'in a row, no takeovers'],
  };
  $('records').replaceChildren(...sum.records.map(r => {
    const [value, label] = text[r.id](r);
    const inside = [h('b', {}, value), h('span', {}, label), h('small', {}, date(localDay(r.date)))];
    return r.route_name ? h('button', { type: 'button', class: 'record', onclick: () => openByName(r.route_name) }, inside) : h('div', { class: 'record' }, inside);
  }));
}

// --- every drive ---------------------------------------------------------------

let listRequest = 0;
async function loadList(more = false) {
  const mine = ++listRequest;
  const page = await get('/api/routes', {
    range_type: state.range, limit: PAGE + 1, offset: more ? state.list.length : 0,
    q: $('search').value.trim(), sort: $('sort').value, parked: $('show-parked').checked,
  });
  if (mine !== listRequest) return;
  const rows = page.slice(0, PAGE);
  state.list = more ? [...state.list, ...rows] : rows;
  $('more').hidden = page.length <= PAGE;
  const items = rows.map(driveRow);
  if (more) $('list').append(...items);
  else $('list').replaceChildren(...(items.length ? items : [h('li', { class: 'none' }, 'Nothing matches that.')]));
  const parked = state.summary?.parked_drives || 0;
  $('parked').hidden = !parked;
  $('parked').querySelector('span').textContent = `Include ${plural(parked, 'time')} the car went nowhere`;
}

function driveRow(r) {
  const start = utc(r.start_time), ok = measured(r);
  return h('li', {}, h('button', { type: 'button', class: 'drive', onclick: () => openDrive(r) },
    thumb(r),
    h('span', { class: 'when' }, h('b', {}, dayName(start)), h('span', {}, clock(start))),
    h('span', { class: 'who' }, driverText(r) || ''),
    strip(r),
    h('span', { class: 'far' }, h('b', {}, `${miles(r.distance)} mi`), h('span', {}, duration(r.duration))),
    h('span', { class: 'share' }, h('b', {}, ok && r.distance ? percent(r.engaged_miles / r.distance * 100) : '–'), h('span', {}, 'comma')),
    h('span', { class: 'stops' }, ok ? [r.disengagement_count > 0 && icon('comma'), h('b', {}, String(r.disengagement_count || 'None'))] : h('span', {}, 'pending'),
      h('span', { class: 'sr' }, ' takeovers'))));
}

const WHY = {
  estimated: 'Imported by an older version. It’s measured again on an upcoming sync.',
  partial: 'comma is still processing this drive. It’s measured on a later sync.',
  none: 'comma has no engagement data for this drive.',
};

function openDrive(r) {
  const start = utc(r.start_time), ok = measured(r);
  const split = r.jetlink_disengagements != null && r.disengagement_count > 0;
  const facts = [
    ['Distance', `${miles(r.distance)} mi in ${duration(r.duration)}`],
    ok && ['Comma drove', `${miles(r.engaged_miles)} mi${r.distance ? `, ${percent(r.engaged_miles / r.distance * 100)}` : ''}`],
    ok && r.override_miles >= .05 && ['With your help', `${miles(r.override_miles)} mi of those`],
    ok && r.steering_miles >= .05 && ['Only steering', `${miles(r.steering_miles)} mi, you on the pedals`],
    ok && ['Longest stretch', `${miles(r.longest_engaged_miles)} mi without a takeover`],
    ok && ['Takeovers', String(r.disengagement_count)],
    split && ['On JetLink', String(r.jetlink_disengagements)],
    split && [`On ${modelName(r.small_model)}`, `${r.small_disengagements}${r.waiting_disengagements ? `, ${r.waiting_disengagements} with JetLink waiting to take over` : ''}`],
    ['Model', driverText(r) || 'Not in this drive’s log'],
    r.software && ['Software', r.software],
    ['Route', r.route_name.split('|').pop()],
  ].filter(Boolean);
  $('drive-body').replaceChildren(...[
    h('ul', { class: 'legend' }, legend(r)),
    h('h2', {}, `${dayName(start, { long: true })}, ${clock(start)}`),
    strip(r),
    !ok && h('p', {}, WHY[r.engagement_source] || WHY.none),
    !r.trace && ok && r.distance >= .1 && h('p', {}, 'The shape of this drive isn’t stored yet, so this only shows how much comma drove.'),
    h('dl', { class: 'facts' }, facts.map(([k, v]) => h('div', {}, h('dt', {}, k), h('dd', {}, v)))),
  ].filter(Boolean));
  $('drive-dialog').showModal();
  $('drive-dialog').scrollTop = 0;
  sheet.show(r, { animate: true });
}

async function openByName(name) {
  const [route] = await get('/api/routes', { route_name: name, limit: 1 });
  if (route) openDrive(route);
}

// --- start ---------------------------------------------------------------------

stage = new DriveView($('stage-view'));
sheet = new DriveView($('drive-view'));

for (const b of document.querySelectorAll('[data-range]')) {
  b.addEventListener('click', () => { state.range = b.dataset.range; localStorage.setItem('range', state.range); load(); });
}
$('replay').addEventListener('click', () => stage.replay());
let swipe = null;
$('stage-view').addEventListener('pointerdown', e => { swipe = e.clientX; });
$('stage-view').addEventListener('pointerup', e => {
  if (swipe != null && Math.abs(e.clientX - swipe) > 45) step(e.clientX > swipe ? 1 : -1);
  swipe = null;
});

let typing;
$('search').addEventListener('input', () => { clearTimeout(typing); typing = setTimeout(() => loadList(), 200); });
$('sort').addEventListener('change', () => loadList());
$('show-parked').addEventListener('change', () => loadList());
$('more').addEventListener('click', () => loadList(true));

for (const dialog of document.querySelectorAll('dialog')) {
  dialog.querySelector('.close').addEventListener('click', () => dialog.close());
  dialog.addEventListener('click', e => { if (e.target === dialog) dialog.close(); });
}

initSettings({ onSynced: () => load({ keepDrive: true }), onSettings: () => { renderStory(); if (!$('empty').hidden) renderEmpty(); } });
await refreshSettings();
// A quiet week shouldn't look like an empty app.
if (!settings.current?.total_routes_synced) state.range = 'all';
load();
