// Network difficulty panel: the current value + 24h / 7d / 30d change from /api/state (difficulty.py),
// and the history chart from GET /api/difficulty (24h / 7d / 30d / all). Difficulty up = the same rig earns less:
// PRL per TH/s per day is proportional to 1 / difficulty.
import { $, $$, setText, setClass } from './dom.js';
import * as fmt from './format.js';
import { TimeChart, COLORS } from './charts.js';
import { api } from './api.js';

const POLL_MS = 10 * 60 * 1000;      // the backend checks HeroMiners every 30 min
const LABEL = { 0: 'all', 1: '24h', 7: '7d', 30: '30d' };
const KEY_RANGE = 'mc.diff.range';

let days = 7;
let chart = null;
let timer = null;
let loadSeq = 0;

/** 2.98e12 -> "2.98 T" */
export function diffParts(v) {
  if (!fmt.isNum(v)) return { value: fmt.DASH, unit: '' };
  for (const [div, unit] of [[1e12, 'T'], [1e9, 'G'], [1e6, 'M'], [1e3, 'K']]) {
    if (Math.abs(v) >= div) return { value: fmt.num(v / div, 3), unit };
  }
  return { value: fmt.num(v, 0), unit: '' };
}

/** Percent change in PRL earned per TH/s when difficulty moves by chgPct. */
export function earningsEffect(chgPct) {
  return fmt.isNum(chgPct) && chgPct > -100 ? (100 / (100 + chgPct) - 1) * 100 : null;
}

export function initDifficulty() {
  chart = new TimeChart($('#chart-diff'), $('#legend-diff'), {
    series: [{ key: 'd', label: 'Difficulty', color: COLORS.amber, width: 1.75, fill: true,
      format: (v) => { const p = diffParts(v); return `${p.value} ${p.unit}`; } }],
    yFormat: (v) => { const p = diffParts(v); return `${p.value}${p.unit}`; },
    yRange: (u, mn, mx) => {
      if (mn == null || mx == null) return [0, 1];
      const pad = (mx - mn) * 0.12 || mx * 0.05;
      return [Math.max(0, mn - pad), mx + pad];
    },
    ySize: 62,
    emptyText: 'No difficulty data yet',
  });
  $('#diff-tabs').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-v]');
    if (!b || Number(b.dataset.v) === days) return;
    setRange(Number(b.dataset.v));
    load();
  });
  try {
    const saved = localStorage.getItem(KEY_RANGE);
    if (saved != null && Number(saved) in LABEL) setRange(Number(saved));
    else setRange(days);
  } catch { setRange(days); }
  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
  load(true);
}

function setRange(v) {
  days = v;
  $$('#diff-tabs button').forEach((x) => x.classList.toggle('on', Number(x.dataset.v) === v));
  setText($('#diff-chg-label'), LABEL[v], false);
  try { localStorage.setItem(KEY_RANGE, String(v)); } catch { /* ignore */ }
}

/** Difficulty up is bad for a miner: up shows red, down shows green. */
function paintChange(el, chg) {
  setClass(el, 'down', fmt.isNum(chg) && chg > 0);
  setClass(el, 'up', fmt.isNum(chg) && chg < 0);
}

async function load(force = false) {
  clearTimeout(timer);
  if (document.hidden && !force) { timer = setTimeout(load, POLL_MS); return; }
  const seq = ++loadSeq;
  try {
    const d = await api.difficulty(days);
    if (seq !== loadSeq) return;
    const pts = d.points || [];
    chart.set(pts.map((p) => p[0]), { d: pts.map((p) => p[1]) });
    setText($('#diff-chg-val'), fmt.isNum(d.change_pct) ? fmt.pctChange(d.change_pct) : fmt.DASH);
    const el = $('#diff-chg');
    paintChange(el, d.change_pct);
    el.title = pts.length ? `${fmt.dateTime(pts[0][0])} → ${fmt.dateTime(pts[pts.length - 1][0])}` : '';
  } catch (e) {
    if (seq !== loadSeq) return;
    console.warn('difficulty load failed', e);
  } finally {
    if (seq === loadSeq) timer = setTimeout(load, POLL_MS);
  }
}

export function updateDifficulty(s) {
  const d = s.difficulty;
  if (!d) return;
  const p = diffParts(d.current);
  setText($('#diff-now'), p.value);
  setText($('#diff-unit'), p.unit, false);
  const chg = d.change_pct || {};
  for (const k of ['1d', '7d', '30d']) {
    const el = $(`#diff-${k}`);
    setText(el, fmt.isNum(chg[k]) ? fmt.pctChange(chg[k]) : fmt.DASH, false);
    paintChange(el, chg[k]);
  }
  const eff = earningsEffect(chg['7d']);
  const earn = $('#diff-earn');
  setText(earn, fmt.isNum(eff) ? fmt.pctChange(eff) : fmt.DASH, false);
  setClass(earn, 'up', fmt.isNum(eff) && eff > 0);
  setClass(earn, 'down', fmt.isNum(eff) && eff < 0);
  setText($('#diff-net'), fmt.isNum(d.network_hs) ? `${fmt.num(d.network_hs / 1e18, 1)} EH/s` : fmt.DASH, false);
  setText($('#diff-bt'), fmt.isNum(d.block_time_s) ? `${fmt.num(d.block_time_s / 60, 1)} min` : fmt.DASH, false);
  let note = fmt.isNum(d.updated) ? `HeroMiners · updated ${fmt.ago(d.updated)}` : 'HeroMiners · loading…';
  if (d.error) note += ` · last check failed: ${d.error}`;
  setText($('#diff-updated'), note, false);
}
