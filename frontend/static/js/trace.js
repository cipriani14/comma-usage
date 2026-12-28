// Draws a drive as its own shape: who drove where, and a comma at every takeover.
import { h, s, icon, comma, mascot, calm } from './dom.js';

const dist = (a, b) => Math.hypot(b[0] - a[0], b[1] - a[1]);

// Without a stored shape we only know how much each drove, not where.
function shares(route) {
  const line = (kind, a, b) => ({ kind, points: [[a, 0], [b, 0]] });
  if (route.engaged_miles == null) return [line('unknown', 0, 1)];
  const on = Math.min(1, route.engaged_miles / (route.distance || 1)), jet = on * (route.jetlink_share || 0);
  const steer = Math.min(1, on + (route.steering_miles || 0) / (route.distance || 1));
  return [line('jet', 0, jet), line('comma', jet, on), line('steer', on, steer), line('you', steer, 1)].filter(({ points: [a, b] }) => b[0] - a[0] > .01);
}

// Commas close together get smaller, so a cluster stays countable.
// `room` is the distance a full-size one needs.
const sizes = (points, room, least) => points.map((a, i) =>
  Math.max(least, Math.min(1, ...points.filter((_, j) => j !== i).map(b => dist(a, b) / room))));

// openpilot drove, steering and pedals: turning it off is a takeover.
const drove = kind => kind === 'comma' || kind === 'jet';
// Line width, as a part of openpilot's.
const WIDTH = { you: .36, steer: .5 };

// Cut the drive into stretches by driver: 'you', 'comma' (on-device model), 'jet',
// or 'steer' (sunnypilot steering, you on the pedals).
export function stretches(route) {
  if (!route.trace) return shares(route);
  const { p } = route.trace;
  const at = [0];
  for (let i = 1; i < p.length; i++) at.push(at[i - 1] + dist(p[i - 1], p[i]));
  const total = at.at(-1) || 1;
  const f = at.map(d => d / total);

  const changes = f.filter((_, i) => i === 0 || i === f.length - 1 || p[i][2] !== p[i - 1][2]);
  // JetLink takes over right at a takeover, but its position was measured
  // separately: move it to the change it belongs to, so no sliver is left.
  const snap = v => { const c = changes.reduce((a, b) => Math.abs(b - v) < Math.abs(a - v) ? b : a); return Math.abs(c - v) < .025 ? c : v; };
  const spans = (route.jetlink_trace ? route.jetlink_trace.s : route.jetlink_share >= .5 ? [[0, 1]] : []).map(([a, b]) => [snap(a), snap(b)]);
  const cuts = spans.flat();

  const out = [];
  const add = (kind, a, b) => {
    const last = out.at(-1);
    if (last?.kind === kind) last.points.push(b);
    else out.push({ kind, points: [a, b] });
  };
  for (let i = 0; i + 1 < p.length; i++) {
    const inside = cuts.filter(c => c > f[i] && c < f[i + 1]).sort((a, b) => a - b);
    const stops = [f[i], ...inside, f[i + 1]];
    for (let k = 0; k + 1 < stops.length; k++) {
      const point = v => { const u = f[i + 1] > f[i] ? (v - f[i]) / (f[i + 1] - f[i]) : 0; return [p[i][0] + (p[i + 1][0] - p[i][0]) * u, p[i][1] + (p[i + 1][1] - p[i][1]) * u]; };
      const mid = (stops[k] + stops[k + 1]) / 2;
      const kind = !p[i][2] ? 'you' : p[i][2] === 2 ? 'steer' : spans.some(([a, b]) => mid >= a && mid <= b) ? 'jet' : 'comma';
      add(kind, point(stops[k]), point(stops[k + 1]));
    }
  }
  return out;
}

const xy = q => `${q[0].toFixed(1)} ${q[1].toFixed(1)}`;
const toward = (a, b, d) => { const l = dist(a, b) || 1; return [a[0] + (b[0] - a[0]) * d / l, a[1] + (b[1] - a[1]) * d / l]; };

// A path through the points, with the corners rounded off by up to `bend`.
function line(points, bend = 0) {
  let d = `M${xy(points[0])}`;
  for (let i = 1; i + 1 < points.length; i++) {
    const r = Math.min(bend, dist(points[i - 1], points[i]) / 2, dist(points[i], points[i + 1]) / 2);
    d += `L${xy(toward(points[i], points[i - 1], r))}Q${xy(points[i])} ${xy(toward(points[i], points[i + 1], r))}`;
  }
  return `${d}L${xy(points.at(-1))}`;
}

// A drive without a stored shape still gets a line.
function plainRoad(route, width, height, pad, weight) {
  const y = height / 2, w = width - pad * 2;
  return shares(route).map(({ kind, points: [a, b] }) => s('path', { class: `road ${kind}`, d: `M${pad + w * a[0]} ${y}H${pad + w * b[0]}`,
    'stroke-width': kind === 'you' ? weight * .3 : weight * (WIDTH[kind] || 1) }));
}

function layout(route, width, height, pad) {
  const { w, h } = route.trace;
  const k = Math.min((width - pad * 2) / Math.max(w, 1), (height - pad * 2) / Math.max(h, 1));
  const dx = (width - w * k) / 2, dy = (height - h * k) / 2;
  return ([x, y]) => [x * k + dx, y * k + dy];
}

export function thumb(route, size = 72) {
  const svg = s('svg', { class: 'thumb', viewBox: `0 0 ${size} ${size}`, width: size, height: size, 'aria-hidden': 'true' });
  if (!route.trace) { svg.append(...plainRoad(route, size, size, 10, 5)); return svg; }
  const place = layout(route, size, size, 9);
  for (const { kind, points } of stretches(route)) {
    svg.append(s('path', { class: `road ${kind}`, d: line(points.map(place), 3), 'stroke-width': kind === 'you' ? 1.8 : 4.5 * (WIDTH[kind] || 1) }));
  }
  const marks = route.trace.k.map(place), size1 = sizes(marks, 7, .5);
  marks.forEach(([x, y], i) => svg.append(comma(x, y, 3.4 * size1[i], { class: 'stop' })));
  return svg;
}

// The same drive unrolled into a straight line, start on the left.
export function strip(route) {
  const box = h('span', { class: 'strip', 'aria-hidden': 'true' });
  const takeovers = route.trace?.k.length || 0, drivers = route.jetlink_trace?.k || '';
  const parts = stretches(route).map(({ kind, points }) => ({ kind, length: points.slice(1).reduce((sum, q, i) => sum + dist(points[i], q), 0) }));
  const whole = parts.reduce((sum, q) => sum + q.length, 0) || 1;
  let at = 0, marks = 0;
  const spots = [];
  parts.forEach(({ kind, length }, i) => {
    if (kind !== 'you') box.append(h('i', { class: kind, style: { left: `${at / whole * 100}%`, width: `${length / whole * 100}%` } }));
    at += length;
    // The last handover may be you parking, which isn't a takeover.
    if (drove(kind) && parts[i + 1] && !drove(parts[i + 1].kind) && marks < takeovers) {
      const mark = icon('comma');
      mark.style.left = `${at / whole * 100}%`;
      if (drivers.length === takeovers && drivers[marks] === 'w') mark.classList.add('hollow');
      marks++;
      spots.push([at / whole, 0]);
      box.append(mark);
    }
  });
  // The strip is about 320 px wide, a comma 15.
  const scale = sizes(spots, 15 / 320, .6);
  box.querySelectorAll('svg').forEach((mark, i) => mark.style.setProperty('--size', scale[i]));
  return box;
}

// The big, replayable drawing. Fills its container and redraws when that changes size.
export class DriveView {
  constructor(box) {
    this.box = box;
    this.svg = s('svg', { class: 'drive-view', role: 'img' });
    box.append(this.svg);
    new ResizeObserver(() => this.route && this.draw()).observe(box);
  }

  show(route, { animate = false } = {}) {
    this.route = route;
    this.draw();
    if (animate) this.replay();
  }

  draw() {
    cancelAnimationFrame(this.frame);
    const { route, svg } = this;
    const { width, height } = svg.getBoundingClientRect();
    if (!width || !height) return;
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    svg.replaceChildren();
    const count = route.disengagement_count;
    svg.setAttribute('aria-label', `The shape of this drive${count == null ? '' : `, with ${count} takeover${count === 1 ? '' : 's'} marked`}`);
    const weight = Math.max(8, Math.min(13, Math.min(width, height) / 32));
    this.path = null;
    if (!route.trace) {
      svg.append(...plainRoad(route, width, height, 40, weight * 1.4));
      return;
    }
    const place = layout(route, width, height, weight * 3.2);
    const all = route.trace.p.map(place), bend = weight * 1.8;
    const id = `reveal-${Math.random().toString(36).slice(2)}`;
    this.mask = s('path', { d: line(all, bend), fill: 'none', stroke: '#fff', 'stroke-width': weight * 3, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' });
    const roads = s('g', {});
    for (const { kind, points } of stretches(route)) {
      const d = line(points.map(place), bend);
      if (kind !== 'you') roads.append(s('path', { class: 'casing', d, 'stroke-width': weight * (WIDTH[kind] || 1) + 5 }));
      roads.append(s('path', { class: `road ${kind}`, d, 'stroke-width': weight * (WIDTH[kind] || 1) }));
    }
    this.ghost = s('path', { class: 'ghost', d: line(all, bend), 'stroke-width': weight * .36 });
    this.roads = roads;
    this.id = id;
    this.path = s('path', { d: line(all, bend), fill: 'none' });
    this.length = this.path.getTotalLength();

    const drivers = route.jetlink_trace?.k || '';
    const known = drivers.length === route.trace.k.length;
    const r = weight * .82;
    const scale = sizes(route.trace.k.map(place), r * 2.2, .55);
    let from = 0;
    this.stops = route.trace.k.map((k, i) => {
      const [x, y] = place(k);
      let best = from, near = Infinity;
      for (let l = from; l <= this.length; l += Math.max(1, this.length / 600)) {
        const q = this.path.getPointAtLength(l), d = Math.hypot(q.x - x, q.y - y);
        if (d < near - .01) { near = d; best = l; }
        else if (near < 3 && d > weight * 2) break;
      }
      from = best;
      const el = s('g', { class: `takeover${known && drivers[i] === 'w' ? ' waiting' : ''}` },
        comma(x, y, r * scale[i] + 2.5 * scale[i], { class: 'casing-fill' }), comma(x, y, r * scale[i], { class: 'stop' }));
      el.at = best;
      el.y = y;
      return el;
    });
    const start = all[0], end = all.at(-1);
    this.traveller = s('g', { transform: `translate(${end[0]} ${end[1]})` }, mascot(weight * 1.25));
    svg.append(s('defs', {}, s('mask', { id, maskUnits: 'userSpaceOnUse', x: 0, y: 0, width, height }, this.mask)),
      this.ghost, roads, s('circle', { class: 'start', cx: start[0], cy: start[1], r: weight * .55 }),
      ...[...this.stops].sort((a, b) => b.y - a.y), this.traveller);  // tails hang over the comma below
  }

  replay() {
    cancelAnimationFrame(this.frame);
    if (!this.path || calm()) return;
    const { length, mask, stops, traveller, path } = this;
    const time = Math.min(6500, 1800 + stops.length * 250 + length * 1.2);
    this.roads.setAttribute('mask', `url(#${this.id})`);
    this.ghost.classList.add('on');
    mask.setAttribute('stroke-dasharray', `${length} ${length}`);
    const began = performance.now();
    const step = now => {
      const u = Math.min(1, (now - began) / time);
      const l = length * (u < .5 ? 2 * u * u : 1 - 2 * (1 - u) ** 2);
      const q = path.getPointAtLength(l);
      mask.setAttribute('stroke-dashoffset', length - l);
      traveller.setAttribute('transform', `translate(${q.x} ${q.y + Math.sin(l / 9) * 1.2})`);
      for (const el of stops) el.classList.toggle('ahead', el.at > l + .5);
      if (u < 1) this.frame = requestAnimationFrame(step);
      else { this.roads.removeAttribute('mask'); this.ghost.classList.remove('on'); traveller.setAttribute('transform', `translate(${q.x} ${q.y})`); }
    };
    this.frame = requestAnimationFrame(step);
  }
}
