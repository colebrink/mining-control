// Tiny DOM helpers. setText only touches the DOM when the value changed and
// animates the change (short opacity/translate, never a bounce).

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
const TICK = [
  { opacity: 0.35, transform: 'translateY(2px)' },
  { opacity: 1, transform: 'translateY(0)' },
];
const TICK_OPTS = { duration: 300, easing: 'cubic-bezier(.2,.7,.2,1)' };

export function setText(el, text, animate = true) {
  if (!el) return false;
  const s = text == null ? '' : String(text);
  if (el.textContent === s) return false;
  el.textContent = s;
  if (animate && !reduceMotion && el.isConnected) {
    try {
      el.animate(TICK, TICK_OPTS);
    } catch { /* ignore */ }
  }
  return true;
}

export function setAttr(el, name, value) {
  if (!el) return;
  if (value == null || value === false) {
    if (el.hasAttribute(name)) el.removeAttribute(name);
  } else if (el.getAttribute(name) !== String(value)) {
    el.setAttribute(name, String(value));
  }
}

export function show(el, visible = true) {
  if (!el) return;
  if (visible) {
    if (el.hidden) el.hidden = false;
  } else if (!el.hidden) {
    el.hidden = true;
  }
}

export function setClass(el, cls, on) {
  if (!el) return;
  if (on) el.classList.add(cls);
  else el.classList.remove(cls);
}

export function setDisabled(el, disabled) {
  if (!el) return;
  if (el.disabled !== !!disabled) el.disabled = !!disabled;
}

export function setTitle(el, title) {
  if (!el) return;
  if (el.title !== title) el.title = title;
}

/** h('div.cls#id', {attr: v, onClick: fn}, ...children) */
export function h(tag, props, ...children) {
  const m = /^([a-z0-9-]+)?((?:[.#][\w-]+)*)$/i.exec(tag) || [];
  const el = document.createElement(m[1] || 'div');
  if (m[2]) {
    for (const part of m[2].match(/[.#][\w-]+/g) || []) {
      if (part[0] === '.') el.classList.add(part.slice(1));
      else el.id = part.slice(1);
    }
  }
  if (props) {
    for (const [k, v] of Object.entries(props)) {
      if (v == null || v === false) continue;
      if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2).toLowerCase(), v);
      else if (k === 'class') el.className = v;
      else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
      else if (k === 'dataset') Object.assign(el.dataset, v);
      else if (k in el && k !== 'list' && k !== 'form') el[k] = v;
      else el.setAttribute(k, v === true ? '' : v);
    }
  }
  append(el, children);
  return el;
}

export function append(el, children) {
  for (const c of children.flat(Infinity)) {
    if (c == null || c === false) continue;
    el.appendChild(typeof c === 'string' || typeof c === 'number' ? document.createTextNode(String(c)) : c);
  }
  return el;
}

export function clear(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
  return el;
}

export function debounce(fn, ms) {
  let t = null;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}

/** Sets a range input's value and its --fill custom property for the coloured track. */
export function setRange(input, value) {
  const v = Number(value);
  if (Number(input.value) !== v) input.value = String(v);
  fillRange(input);
}

export function fillRange(input) {
  const min = Number(input.min || 0);
  const max = Number(input.max || 100);
  const v = Number(input.value);
  const p = max > min ? ((v - min) / (max - min)) * 100 : 0;
  input.style.setProperty('--fill', `${Math.max(0, Math.min(100, p)).toFixed(2)}%`);
}

export function markPos(min, max, v) {
  if (max <= min) return '0%';
  return `${(((v - min) / (max - min)) * 100).toFixed(2)}%`;
}
