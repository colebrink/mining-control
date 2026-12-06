// Events (level-coloured, newest first, filterable) and the miner log tail.
import { $, $$, h, clear, setText, show } from './dom.js';
import * as fmt from './format.js';
import { api } from './api.js';

const MAX = 400;
let events = [];              // newest first
const seen = new Set();
let tab = 'events';
let logTimer = null;
let renderedKey = '';

export function initEvents() {
  $$('#events .tab').forEach((b) => b.addEventListener('click', () => setTab(b.dataset.tab)));
  for (const id of ['ev-level', 'ev-source', 'ev-filter']) $(`#${id}`).addEventListener('input', () => render(true));
  $('#log-autoscroll').addEventListener('change', () => { if ($('#log-autoscroll').checked) scrollLog(); });
  loadAll();
  setInterval(loadAll, 20000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden && tab === 'log') pollLog(); });
}

async function loadAll() {
  if (document.hidden) return;
  try {
    const res = await api.events(200);
    pushEvents(res.events || []);
  } catch { /* the state poll keeps the last 30 fresh */ }
}

export function pushEvents(list) {
  if (!Array.isArray(list) || !list.length) return;
  let added = false;
  for (const e of list) {
    const key = `${e.ts}|${e.level}|${e.source}|${e.message}`;
    if (seen.has(key)) continue;
    seen.add(key);
    events.push(e);
    added = true;
  }
  if (!added) return;
  events.sort((a, b) => b.ts - a.ts);
  if (events.length > MAX) {
    for (const e of events.splice(MAX)) seen.delete(`${e.ts}|${e.level}|${e.source}|${e.message}`);
  }
  render();
}

function render(force = false) {
  setText($('#events-count'), fmt.num(events.length), false);
  if (tab !== 'events') return;
  const level = $('#ev-level').value;
  const source = $('#ev-source').value;
  const q = $('#ev-filter').value.trim().toLowerCase();
  const list = events.filter((e) => (!level || e.level === level) && (!source || e.source === source)
    && (!q || e.message.toLowerCase().includes(q)));
  const key = `${level}|${source}|${q}|${list.length}|${list[0]?.ts}|${list[list.length - 1]?.ts}`;
  if (!force && key === renderedKey) return;
  renderedKey = key;
  const root = clear($('#events-list'));
  if (!list.length) { root.appendChild(h('div.ev-empty', null, events.length ? 'No events match the filter.' : 'No events yet.')); return; }
  const frag = document.createDocumentFragment();
  const today = new Date().toDateString();
  for (const e of list.slice(0, 250)) {
    const d = new Date(e.ts * 1000);
    const t = d.toDateString() === today ? fmt.clock(e.ts) : fmt.dateTime(e.ts);
    frag.appendChild(h('div.ev', { dataset: { level: e.level || 'info' } },
      h('span.ev-time', { title: d.toLocaleString() }, t),
      h('i.ev-dot'),
      h('span.ev-src', null, e.source || ''),
      h('span.ev-msg', null, e.message || '')));
  }
  root.appendChild(frag);
}

function setTab(name) {
  tab = name;
  $$('#events .tab').forEach((b) => b.classList.toggle('on', b.dataset.tab === name));
  show($('#events-pane'), name === 'events');
  show($('#log-pane'), name === 'log');
  show($('#events-tools'), name === 'events');
  show($('#log-tools'), name === 'log');
  clearInterval(logTimer);
  logTimer = null;
  if (name === 'log') {
    pollLog();
    logTimer = setInterval(pollLog, 5000);
  } else {
    renderedKey = '';
    render(true);
  }
}

let lastLog = '';
async function pollLog() {
  if (document.hidden) return;
  try {
    const res = await api.log(300);
    const text = (res.lines || []).join('\n');
    if (text === lastLog) return;
    lastLog = text;
    const pre = $('#log-pre');
    pre.textContent = text || '(log is empty)';
    if ($('#log-autoscroll').checked) scrollLog();
  } catch (e) {
    $('#log-pre').textContent = `(could not read log: ${e.message})`;
  }
}

function scrollLog() {
  const pre = $('#log-pre');
  pre.scrollTop = pre.scrollHeight;
}
