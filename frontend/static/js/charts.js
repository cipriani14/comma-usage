import { h, s, withTip, mascot } from './dom.js';
import { miles, percent, plural, localDay, modelName, isJetlink } from './format.js';

export const DRIVERS = [
  ['jet', 'jetlink_miles', 'JetLink'],
  ['comma', 'comma_miles', 'comma’s own model'],
  ['steer', 'steering_miles', 'only steering'],
  ['you', 'manual_miles', 'you'],
  ['unknown', 'unknown_miles', 'not measured'],
];

// Redraw when the box changes width.
function responsive(box, draw) {
  box.chart?.disconnect();
  let last = 0;
  box.chart = new ResizeObserver(() => {
    if (box.clientWidth && box.clientWidth !== last) { last = box.clientWidth; draw(last); }
  });
  box.chart.observe(box);
}

function ticks(max) {
  const step = [1, 2, 5, 10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 5000].find(n => max / n <= 3) || max / 3;
  const out = [];
  for (let v = step; v < max + step * .35; v += step) out.push(v);
  return out;
}

const barLabel = (d, unit) => unit === 'month' ? d.toLocaleDateString(undefined, { month: 'long', year: 'numeric' })
  : `${unit === 'week' ? 'Week of ' : ''}${d.toLocaleDateString(undefined, { weekday: unit === 'day' ? 'long' : undefined, month: 'short', day: 'numeric' })}`;

export function timeline(box, bars, unit) {
  const total = b => DRIVERS.reduce((sum, [, key]) => sum + b[key], 0);
  const top = Math.max(1, ...bars.map(total));
  responsive(box, width => {
    const height = Math.round(Math.min(300, Math.max(210, width * .36)));
    const left = 30, bottom = 26, head = 12, plot = height - bottom - head;
    const grid = ticks(top), max = Math.max(top, grid.at(-1));
    const y = v => head + plot * (1 - v / max);
    const band = (width - left) / bars.length, w = Math.min(34, Math.max(3, band * .68));
    const svg = s('svg', { viewBox: `0 0 ${width} ${height}`, width, height, role: 'group', 'aria-label': `Miles per ${unit} by who drove` });
    for (const v of grid) {
      svg.append(s('path', { class: 'grid', d: `M${left} ${y(v)}H${width}` }),
        s('text', { class: 'axis', x: left - 7, y: y(v) + 4, 'text-anchor': 'end' }, v.toLocaleString()));
    }
    svg.append(s('path', { class: 'baseline', d: `M${left} ${y(0)}H${width}` }));
    const every = Math.ceil(bars.length / Math.max(1, Math.floor((width - left) / (unit === 'day' && bars.length <= 7 ? 38 : 58))));
    bars.forEach((b, i) => {
      const d = localDay(b.start), x = left + band * i + (band - w) / 2, sum = total(b);
      const g = s('g', { class: 'column', tabindex: sum ? 0 : null, role: sum ? 'img' : null,
        'aria-label': sum ? `${barLabel(d, unit)}: ${miles(sum)} miles, ${plural(b.disengagements, 'takeover')}` : null });
      let base = 0;
      const parts = DRIVERS.filter(([, key]) => b[key] > 0);
      parts.forEach(([kind, key], n) => {
        const bottomY = y(base), topY = y(base += b[key]);
        const tall = Math.max(1, bottomY - topY - (n ? 2 : 0)), r = n === parts.length - 1 ? Math.min(w / 2, 6, tall) : 0;
        g.append(s('path', { class: `fill ${kind}`, d: `M${x} ${topY + tall}V${topY + r}Q${x} ${topY} ${x + r} ${topY}H${x + w - r}Q${x + w} ${topY} ${x + w} ${topY + r}V${topY + tall}Z` }));
      });
      g.append(s('rect', { x: left + band * i, y: head, width: band, height: plot, fill: 'transparent' }));
      if (sum) withTip(g, [[barLabel(d, unit)], ...parts.map(([kind, key, name]) => [`${miles(b[key])} mi`, name, kind]),
        [plural(b.disengagements, 'takeover')]]);
      svg.append(g);
      if ((bars.length - 1 - i) % every === 0) {
        const text = unit === 'month' ? d.toLocaleDateString(undefined, { month: 'short' })
          : unit === 'day' && bars.length <= 7 ? d.toLocaleDateString(undefined, { weekday: 'short' })
            : d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
        const last = i === bars.length - 1 && bars.length > 7;
        svg.append(s('text', { class: 'axis', x: last ? width : left + band * (i + .5), y: height - 6, 'text-anchor': last ? 'end' : 'middle' }, text));
      }
    });
    box.replaceChildren(svg);
  });
}

// When you drive: a dot per part of the day, its area the miles.
export function clockGrid(box, cells) {
  const max = Math.max(...cells.map(c => c.miles), .1);
  const slots = ['Night', 'Morning', 'Afternoon', 'Evening'], hours = ['12–6 am', '6 am–noon', 'noon–6 pm', '6 pm–12'];
  const cell = (d, slot) => cells.find(c => c.day_index === d && c.slot_index === slot);
  const days = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  box.replaceChildren(h('table', { class: 'dots' },
    h('thead', {}, h('tr', {}, h('td'), days.map(d => h('th', { scope: 'col' }, d)))),
    h('tbody', {}, slots.map((name, slot) => h('tr', {},
      h('th', { scope: 'row' }, name, h('small', {}, hours[slot])),
      days.map((day, d) => {
        const c = cell(d, slot);
        if (!c?.trip_count) return h('td', {}, h('i', { class: 'none' }), h('span', { class: 'sr' }, 'none'));
        const size = Math.max(16, Math.sqrt(c.miles / max) * 100);
        return withTip(h('td', { tabindex: 0 }, h('i', { style: { width: `${size}%` } }), h('span', { class: 'sr' }, `${c.miles} miles`)),
          [[`${day} ${name.toLowerCase()}`], [`${miles(c.miles)} mi`, plural(c.trip_count, 'drive')]]);
      }))))));
}

const LENGTHS = [['city', 'Short hops', 'under 10 mi'], ['commute', 'Middle distance', '10 to 40 mi'], ['highway', 'Long hauls', 'over 40 mi']];

export function lengths(box, categories) {
  box.replaceChildren(...LENGTHS.map(([key, name, range]) => {
    const c = categories[key] || { count: 0 };
    const known = c.measured_count > 0 && c.total_miles > 0;
    return h('div', { class: 'length' },
      h('div', { class: 'length-name' }, h('b', {}, name), h('span', {}, range)),
      h('div', { class: 'lane', 'aria-hidden': 'true' }, known && h('i', { style: { width: percent(c.engagement_percentage) } })),
      h('div', { class: 'length-share' }, known ? percent(c.engagement_percentage) : '–'),
      h('p', {}, c.count ? [`${plural(c.count, 'drive')}, ${miles(c.total_miles)} mi. `,
        c.miles_per_disengagement ? `A takeover every ${miles(c.miles_per_disengagement)} mi.` : known ? 'No takeovers.' : ''] : 'None in this period.'));
  }));
  // The ones with enough miles to compare.
  return LENGTHS.map(([key, name]) => ({ ...categories[key], name })).filter(c => c.measured_count && c.total_miles >= 10);
}

// Two builds of a model can differ only by date: show those in full.
export function modelLabels(models) {
  const short = models.map(m => modelName(m.name));
  return models.map((m, i) => m.name && short.filter((n, j) => n === short[i] && isJetlink(models[j].name) === isJetlink(m.name)).length > 1
    ? m.name.replace(/ via JetLink$/, '') : short[i]);
}

const FAIR_MILES = 50;

export function modelRace(box, models) {
  const names = modelLabels(models);
  // Without a takeover the real distance is at least what was driven.
  const reach = m => m.miles_per_disengagement ?? m.engaged_miles;
  const rows = models.filter(m => m.measured_drives)
    .map((m, i) => ({ ...m, label: names[models.indexOf(m)], reach: reach(m), fair: m.engaged_miles >= FAIR_MILES }));
  // One lucky drive shouldn't win: models with few miles go last, faded.
  rows.sort((a, b) => b.fair - a.fair || b.reach - a.reach);
  const max = Math.max(...rows.map(m => m.reach), .1);
  box.replaceChildren(...rows.map(m => h('li', { class: m.fair ? '' : 'early' },
    h('div', { class: 'racer' }, h('b', { title: m.name || '' }, m.label), h('span', {}, isJetlink(m.name) ? 'JetLink' : m.name ? 'on the comma' : '', !m.fair && h('em', {}, 'Too few miles to compare'))),
    h('div', { class: 'track' },
      h('i', { class: `${isJetlink(m.name) ? 'jet' : 'comma'}${m.miles_per_disengagement == null ? ' open' : ''}`, style: { width: `${Math.max(1.5, m.reach / max * 100)}%` } })),
    h('div', { class: 'reach' }, h('b', {}, m.miles_per_disengagement == null && m.engaged_miles ? `${miles(m.reach)}+` : miles(m.reach)), ' mi'),
    h('dl', {},
      [['Drove', `${miles(m.engaged_miles)} mi`], ['Drives', m.drives], ['Takeovers', m.disengagements ?? '–'],
        ['Per 100 mi', m.disengagements_per_100_miles?.toFixed(1) ?? '–'], ['Share', m.engagement_percentage == null ? '–' : percent(m.engagement_percentage)]]
        .map(([k, v]) => h('div', {}, h('dt', {}, k), h('dd', {}, String(v))))))));
  return rows;
}

// --- the long road -------------------------------------------------------------

// Rounded lengths of real roads, then further.
export const ROAD = [
  [26.2, 'A marathon', 'a marathon'],
  [469, 'Blue Ridge Parkway', 'the Blue Ridge Parkway'],
  [656, 'California’s Highway 1', 'all of California’s Highway 1'],
  [1387, 'Alaska Highway', 'the Alaska Highway'],
  [2448, 'Route 66', 'the whole of Route 66'],
  [3365, 'US 20, coast to coast', 'US 20, the longest road in the US'],
  [9010, 'Australia’s Highway 1', 'Highway 1, all the way around Australia'],
  [19000, 'Pan-American Highway', 'the Pan-American Highway, Alaska to Argentina'],
  [24901, 'Around the world', 'a full lap of the equator'],
  [238855, 'The Moon', 'the distance to the Moon'],
];

export function longRoad(box, total) {
  const done = ROAD.filter(([d]) => total >= d).length;
  const first = Math.max(0, Math.min(done - 2, ROAD.length - 5));
  const stops = ROAD.slice(first, first + 5);
  responsive(box, width => {
    const tall = width < 620;
    const height = tall ? 520 : 300;
    const pad = tall ? 46 : 60;
    // A road winding across (or, on a phone, down) the picture.
    const along = u => tall
      ? [width * .24 + Math.sin(u * Math.PI * 3.2) * width * .13, pad + u * (height - pad * 1.9)]
      : [pad + u * (width - pad * 2.4), height * .52 + Math.sin(u * Math.PI * 3.2 + .5) * height * .17];
    const path = (a, b) => { const n = 90, q = []; for (let i = 0; i <= n; i++) q.push(along(a + (b - a) * i / n)); return `M${q.map(p => p.map(v => v.toFixed(1)).join(' ')).join('L')}`; };
    const spot = i => (i + 1) / (stops.length + .35);
    const from = first ? ROAD[first - 1][0] : 0;
    let here = 0;
    for (let i = 0; i < stops.length; i++) {
      const a = i ? stops[i - 1][0] : from, b = stops[i][0], ua = i ? spot(i - 1) : 0, ub = spot(i);
      if (total >= b) here = ub;
      else { here = ua + (ub - ua) * Math.max(0, (total - a) / (b - a)); break; }
    }
    if (total >= stops.at(-1)[0]) here = 1;
    const svg = s('svg', { viewBox: `0 0 ${width} ${height}`, width, height, role: 'img',
      'aria-label': `${miles(total)} comma miles. Passed: ${ROAD.slice(0, done).map(r => r[1]).join(', ') || 'nothing yet'}.` });
    svg.append(s('path', { class: 'asphalt ahead', d: path(0, 1) }), s('path', { class: 'asphalt', d: path(0, Math.max(here, .001)) }),
      s('path', { class: 'paint', d: path(0, 1) }));
    stops.forEach(([d, name], i) => {
      const [x, y] = along(spot(i)), reached = total >= d;
      const up = !tall && i % 2 === 0 && Math.abs(spot(i) - here) > .1;  // the mascot stands above the road
      const sign = s('g', { class: `sign${reached ? ' reached' : ''}` });
      const words = tall ? [name] : name.split(/, |(?<!’s) (?=Highway|Parkway)|(?<=’s) /);
      const lx = tall ? width * .47 : x, ly = tall ? y : up ? y - 62 - (words.length - 1) * 17 : y + 62;
      sign.append(s('path', { class: 'post', d: tall ? `M${x + 17} ${y}H${lx - 8}` : `M${x} ${up ? y - 17 : y + 17}V${up ? y - 40 : y + 40}` }),
        s('circle', { cx: x, cy: y, r: 7 }),
        ...words.map((word, n) => s('text', { class: 'place', x: lx, y: ly + n * 17 + (tall ? -2 : 0), 'text-anchor': tall ? 'start' : 'middle' }, word)),
        s('text', { class: 'far', x: lx, y: ly + words.length * 17 - (tall ? 1 : 0), 'text-anchor': tall ? 'start' : 'middle' }, `${d.toLocaleString()} mi`));
      svg.append(sign);
    });
    const [x, y] = along(here);
    svg.append(s('g', { transform: tall ? `translate(${x - 4} ${y - 6})` : `translate(${x} ${y - 46})` }, mascot(tall ? 20 : 25)));
    box.replaceChildren(svg);
  });
  return { next: ROAD[done], last: ROAD[done - 1] };
}
