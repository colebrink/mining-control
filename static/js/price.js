// Pearl price panel: CoinGecko chart via GET /api/price (24h / 7d / 30d / 90d) and the earnings calculator.
// The calculator is pure frontend math on the live /api/state numbers:
//   PRL per TH/s per day = rev_per_ths_day_usd / prl_usd (today's difficulty + block reward), then x hashrate x (1 - dev fee),
//   x the typed PRL price (USD) and USD->CAD. Typed inputs persist in localStorage; empty = follow the live value.
import { $, $$, setText, show, setClass } from './dom.js';
import * as fmt from './format.js';
import { TimeChart, COLORS } from './charts.js';
import { api } from './api.js';

const PRICE_MS = 5 * 60 * 1000;      // backend caches CoinGecko for 10 min; poll at half that
const RANGES = [1, 7, 30, 90];
const LABEL = { 1: '24h', 7: '7d', 30: '30d', 90: '90d' };
const MONTH_DAYS = 30.44;
const KEY_RANGE = 'mc.price.range';
const KEY_CALC = 'mc.calc';

let days = 1;
let chart = null;
let timer = null;
let loadSeq = 0;
let priceDoc = null;
let live = { prl_usd: null, usd_cad: null, rev: null, ths: null, network_ths: null, fee: 0.01 };
let calc = { ths: null, price: null, fx: null, lastThs: null };   // typed values; null = follow live

const FIELDS = [
  { key: 'ths', input: '#calc-ths', link: '#calc-ths-live', digits: 1 },
  { key: 'price', input: '#calc-price', link: '#calc-price-live', digits: 4 },
  { key: 'fx', input: '#calc-fx', link: '#calc-fx-live', digits: 4 },
];

// ------------------------------------------------------------------ init
export function initPrice() {
  chart = new TimeChart($('#chart-price'), $('#legend-price'), {
    series: [{ key: 'usd', label: 'PRL / USD', color: COLORS.accent, width: 1.75, fill: true, format: (v) => `US$${fmt.num(v, 4)}` }],
    yFormat: (v) => `$${fmt.numMax(v, 4)}`,
    yRange: (u, mn, mx) => padRange(mn, mx),
    ySize: 60,
    emptyText: 'No price data yet',
  });

  $('#price-tabs').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-v]');
    if (!b || Number(b.dataset.v) === days) return;
    setRange(Number(b.dataset.v));
    load();
  });
  try {
    const saved = Number(localStorage.getItem(KEY_RANGE));
    if (RANGES.includes(saved)) setRange(saved);
  } catch { /* ignore */ }

  try {
    const saved = JSON.parse(localStorage.getItem(KEY_CALC) || 'null');
    if (saved && typeof saved === 'object') {
      for (const k of ['ths', 'price', 'fx', 'lastThs']) calc[k] = fmt.isNum(saved[k]) && saved[k] >= 0 ? saved[k] : null;
    }
  } catch { /* ignore */ }
  for (const f of FIELDS) {
    const input = $(f.input);
    input.addEventListener('input', () => onInput(f, input));
    input.addEventListener('blur', () => fillField(f, true));
    $(f.link).addEventListener('click', () => { calc[f.key] = null; persistCalc(); fillField(f, true); compute(); });
  }

  document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
  fillAll();
  compute();
  load(true);   // the first paint always gets a series, even in a background tab (one cached request)
}

function setRange(v) {
  days = v;
  $$('#price-tabs button').forEach((x) => x.classList.toggle('on', Number(x.dataset.v) === v));
  setText($('#price-chg-label'), LABEL[v] || `${v}d`, false);
  try { localStorage.setItem(KEY_RANGE, String(v)); } catch { /* ignore */ }
}

function padRange(mn, mx) {
  if (mn == null || mx == null) return [0, 1];
  if (mn === mx) return [mn * 0.95, mx * 1.05 || 1];
  const pad = (mx - mn) * 0.12;
  return [Math.max(0, mn - pad), mx + pad];
}

// ------------------------------------------------------------------ chart
async function load(force = false) {
  clearTimeout(timer);
  if (document.hidden && !force) { timer = setTimeout(load, PRICE_MS); return; }
  const seq = ++loadSeq;                  // only the newest call renders and re-arms the poll timer
  try {
    const d = await api.price(days);
    if (seq !== loadSeq) return;          // a later tab click / refresh won the race
    priceDoc = d;
    renderChart();
  } catch (e) {
    if (seq !== loadSeq) return;
    console.warn('price load failed', e);
    setText($('#price-updated'), `price history unavailable · ${e.message}`, false);
  } finally {
    if (seq === loadSeq) timer = setTimeout(load, PRICE_MS);
  }
}

function renderChart() {
  const d = priceDoc;
  if (!d || !chart) return;
  const pts = d.points || [];
  chart.set(pts.map((p) => p[0]), { usd: pts.map((p) => p[1]) });
  const chg = d.change_pct;
  setText($('#price-chg-val'), fmt.isNum(chg) ? fmt.pctChange(chg) : fmt.DASH);
  const el = $('#price-chg');
  setClass(el, 'up', fmt.isNum(chg) && chg > 0);
  setClass(el, 'down', fmt.isNum(chg) && chg < 0);
  el.title = pts.length ? `${fmt.dateTime(pts[0][0])} → ${fmt.dateTime(pts[pts.length - 1][0])}` : '';
  show($('#price-source'), d.source === 'local');
  const who = d.source === 'local' ? 'app samples' : 'CoinGecko';
  setText($('#price-updated'), fmt.isNum(d.updated) ? `${who} · updated ${fmt.ago(d.updated)}` : `${who} · no data yet`, false);
  renderPrice();
}

function renderPrice() {
  const usd = fmt.isNum(live.prl_usd) && live.prl_usd > 0 ? live.prl_usd : priceDoc ? priceDoc.current_usd : null;
  const fx = fmt.isNum(live.usd_cad) ? live.usd_cad : priceDoc ? priceDoc.usd_cad : null;
  setText($('#price-usd'), fmt.isNum(usd) && usd > 0 ? fmt.num(usd, 4) : fmt.DASH);
  setText($('#price-cad'), fmt.isNum(usd) && usd > 0 && fmt.isNum(fx) ? fmt.cad(usd * fx, 4) : fmt.DASH);
}

// ------------------------------------------------------------------ live inputs from /api/state
export function updatePrice(s) {
  const x = s.external || {};
  const e = s.earnings || {};
  live.prl_usd = fmt.isNum(x.prl_usd) ? x.prl_usd : null;
  live.usd_cad = fmt.isNum(x.usd_cad) ? x.usd_cad : null;
  live.rev = fmt.isNum(x.rev_per_ths_day_usd) ? x.rev_per_ths_day_usd : null;
  live.network_ths = fmt.isNum(x.network_ths) ? x.network_ths : null;
  // earnings.basis_ths is already net of the dev fee; the calculator applies the fee itself, so its default is the
  // rig's gross 10-minute average (what the hashrate tile shows). An untouched calculator equals the Earnings tile.
  const gross = fmt.isNum(e.basis_ths) && live.fee < 1 ? e.basis_ths / (1 - live.fee) : null;
  if (gross && gross > 0) {
    live.ths = gross;
    if (calc.lastThs == null || Math.abs(calc.lastThs - gross) >= 1) { calc.lastThs = Math.round(gross * 10) / 10; persistCalc(); }
  } else {
    live.ths = calc.lastThs;   // miner stopped: keep the last known rig hashrate as the default
  }
  fillAll();
  renderPrice();
  compute();
}

/** external settings (dev_fee) from /api/settings */
export function setPriceSettings(ext) {
  const fee = ext && Number(ext.dev_fee);
  if (Number.isFinite(fee) && fee >= 0 && fee < 1 && fee !== live.fee) {
    live.fee = fee;
    compute();
  }
}

// ------------------------------------------------------------------ calculator
function liveValue(key) {
  return key === 'ths' ? live.ths : key === 'price' ? live.prl_usd : live.usd_cad;
}

function onInput(f, input) {
  const raw = input.value.trim();
  if (raw === '') calc[f.key] = null;
  else {
    const v = Number(raw);
    calc[f.key] = Number.isFinite(v) && v >= 0 ? v : null;
  }
  persistCalc();
  show($(f.link), calc[f.key] != null);
  compute();
}

function fillField(f, force = false) {
  const input = $(f.input);
  const typed = calc[f.key];
  show($(f.link), typed != null);
  if (typed != null) {
    if (force && document.activeElement !== input) input.value = String(typed);
    return;
  }
  if (document.activeElement === input && !force) return;   // do not clobber a field being edited
  const v = liveValue(f.key);
  const str = fmt.isNum(v) ? String(Number(v.toFixed(f.digits))) : '';
  if (input.value !== str) input.value = str;
}

function fillAll() {
  for (const f of FIELDS) fillField(f);
}

function persistCalc() {
  try { localStorage.setItem(KEY_CALC, JSON.stringify(calc)); } catch { /* ignore */ }
}

/** Pure: returns {prlDay, usdDay, cadDay} or null when an input is missing. */
export function earnings({ ths, price, fx, rev, livePrice, fee }) {
  if (![ths, price, fx, rev, livePrice].every(fmt.isNum) || livePrice <= 0 || rev <= 0) return null;
  const prlPerThsDay = rev / livePrice;
  const prlDay = ths * (1 - fee) * prlPerThsDay;
  const usdDay = prlDay * price;
  return { prlDay, usdDay, cadDay: usdDay * fx };
}

function compute() {
  const r = earnings({
    ths: calc.ths ?? live.ths,
    price: calc.price ?? live.prl_usd,
    fx: calc.fx ?? live.usd_cad,
    rev: live.rev,
    livePrice: live.prl_usd,
    fee: live.fee,
  });
  const rows = [['day', 1], ['week', 7], ['month', MONTH_DAYS]];
  for (const [name, mult] of rows) {
    setText($(`#calc-prl-${name}`), r ? fmt.num(r.prlDay * mult, 2) : fmt.DASH);
    setText($(`#calc-cad-${name}`), r ? fmt.cad(r.cadDay * mult, 2) : fmt.DASH);
    setText($(`#calc-usd-${name}`), r ? `US${fmt.cad(r.usdDay * mult, 2)}` : fmt.DASH);
  }
  const feePct = fmt.num(live.fee * 100, live.fee * 100 % 1 ? 1 : 0);
  const net = fmt.isNum(live.network_ths) ? ` (${fmt.num(live.network_ths / 1e6, 1)} EH/s)` : '';
  setText($('#calc-note'), `After the ${feePct} % miner fee · month = ${MONTH_DAYS} days · assumes today's network difficulty${net} and block reward.`, false);
}
