// Small helpers. Text always goes in as text nodes, never as markup.
const SVG = 'http://www.w3.org/2000/svg';

function fill(el, attrs, children) {
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value == null || value === false) continue;
    if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else if (key === 'style') for (const [k, v] of Object.entries(value)) el.style.setProperty(k, v);
    else el.setAttribute(key, value === true ? '' : value);
  }
  el.append(...children.flat(Infinity).filter(c => c != null && c !== false));
  return el;
}

export const h = (tag, attrs, ...children) => fill(document.createElement(tag), attrs, children);
export const s = (tag, attrs, ...children) => fill(document.createElementNS(SVG, tag), attrs, children);
export const $ = id => document.getElementById(id);

export const icon = name => s('svg', { class: 'icon', 'aria-hidden': 'true' }, s('use', { href: `#i-${name}` }));

export const calm = () => matchMedia('(prefers-reduced-motion: reduce)').matches;

// A comma whose head is centred on (0, 0) with radius 1.
export const COMMA = 'M0 -1C.6 -1 1 -.56 1 .08C1 1.12 .4 1.88 -.55 2.22C-.68 2.26 -.76 2.12 -.66 2.02C-.32 1.68 -.12 1.36 -.08 1C-.62 .98 -1 .56 -1 0C-1 -.58 -.58 -1 0 -1Z';

export const comma = (x, y, r, attrs) =>
  s('path', { d: COMMA, transform: `translate(${x} ${y}) scale(${r})`, ...attrs });

// The mascot: a comma with a face. Moods: awake, asleep, dizzy.
export function mascot(r, mood = 'awake') {
  const eye = x => mood === 'asleep'
    ? s('path', { d: `M${x - .2} -.08q.2 .2 .4 0`, class: 'lid' })
    : mood === 'dizzy'
      ? s('path', { d: `M${x - .17} -.25l.34 .34m0 -.34l-.34 .34`, class: 'lid' })
      : [s('circle', { cx: x, cy: -.1, r: .27, class: 'eye' }), s('circle', { cx: x + .08, cy: -.06, r: .13, class: 'pupil' })];
  return s('g', { class: 'mascot', transform: `scale(${r})` }, s('path', { d: COMMA, class: 'body' }), eye(-.3), eye(.36));
}

// One tooltip for the whole page.
let tip;
export function showTip(target, lines) {
  if (!tip) document.body.append(tip = h('div', { class: 'tip', role: 'status' }));
  tip.replaceChildren(...lines.filter(Boolean).map(([text, label, key]) => h('div', {},
    key && h('i', { class: `key ${key}` }), h('b', {}, text), label && ` ${label}`)));
  tip.hidden = false;
  const at = target.getBoundingClientRect(), box = tip.getBoundingClientRect();
  tip.style.left = `${Math.max(8, Math.min(innerWidth - box.width - 8, at.left + at.width / 2 - box.width / 2))}px`;
  const above = at.top - box.height - 8;
  tip.style.top = `${above > 8 ? above : at.bottom + 8}px`;
}
export const hideTip = () => { if (tip) tip.hidden = true; };

// Tooltip on hover, focus and touch.
export function withTip(el, lines) {
  const show = () => showTip(el, lines);
  el.addEventListener('pointerenter', show);
  el.addEventListener('pointerleave', hideTip);
  el.addEventListener('focus', show);
  el.addEventListener('blur', hideTip);
  return el;
}
