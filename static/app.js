// Mining Control — frontend entry. Polls /api/state every 2 s (paused when hidden),
// /api/history on range change and every 60 s, and wires up every panel.
import { api } from './js/api.js';
import { $, $$, setText, show, clear } from './js/dom.js';
import * as fmt from './js/format.js';
import { initUi, toast } from './js/ui.js';
import { TimeChart, GPU_COLORS, COLORS } from './js/charts.js';
import { GpuGrid } from './js/gpu-card.js';
import { initTopbar, updateTopbar, restartMiner } from './js/topbar.js';
import { initTiles, updateTiles, setTilesHistory } from './js/tiles.js';
import { initPrice, updatePrice, setPriceSettings } from './js/price.js';
import { initProfiles, updateProfiles } from './js/profiles.js';
import { initGuardian, updateGuardian, setGuardianSettings } from './js/guardian.js';
import { updateExtras } from './js/extras.js';
import { initDifficulty, updateDifficulty } from './js/difficulty.js';
import { initEvents, pushEvents } from './js/events.js';
import { initSettings, applySettings } from './js/settings.js';
import { initLayout } from './js/layout.js';
import { initPhoneAccess } from './js/phone.js';

const STATE_MS = 2000;
const HISTORY_MS = 60000;

let state = null;
let hist1h = null;
let range = '1h';
let histRange = null;
let stateTimer = null;
let histTimer = null;
let offline = false;
let failures = 0;
let inflight = false;

// ------------------------------------------------------------------ ctx shared with panels
const ctx = {
  refresh: () => pollState(true),
  restartMiner: (opts) => restartMiner(ctx, opts),
  reloadSettings,
  getState: () => state,
};

// ------------------------------------------------------------------ charts
let chartHash = null;
let chartTemp = null;
let chartSeriesKey = '';

function ensureCharts(s) {
  const gpus = (s.gpus || []).slice().sort((a, b) => (a.index ?? 0) - (b.index ?? 0));
  const key = gpus.map((g) => `${g.pci}:${g.label}`).join(',');
  if (key === chartSeriesKey) return;
  chartSeriesKey = key;
  if (chartHash) chartHash.destroy();
  if (chartTemp) chartTemp.destroy();
  clear($('#chart-hash'));
  clear($('#chart-temp'));

  const hashSeries = [{ key: 'total', label: 'Total', color: COLORS.text, width: 1.75, fill: true, format: (v) => fmt.hash(v) }];
  const tempSeries = [];
  gpus.forEach((g, i) => {
    const color = GPU_COLORS[i % GPU_COLORS.length];
    hashSeries.push({ key: `h:${g.pci}`, label: g.label || g.pci, color, format: (v) => fmt.hash(v) });
    tempSeries.push({ key: `t:${g.pci}`, label: g.label || g.pci, color, format: (v) => fmt.temp(v) });
  });
  gpus.forEach((g, i) => {
    const color = GPU_COLORS[i % GPU_COLORS.length];
    tempSeries.push({ key: `p:${g.pci}`, label: `${g.label || g.pci} power`, color, scale: 'y2', dash: true, width: 1.25, format: (v) => fmt.watts(v) });
  });
  chartHash = new TimeChart($('#chart-hash'), $('#legend-hash'), {
    series: hashSeries,
    yFormat: (v) => `${fmt.num(v / 1e12, v >= 1e13 || v === 0 ? 0 : 1)} TH/s`,
    ySize: 66,
  });
  chartTemp = new TimeChart($('#chart-temp'), $('#legend-temp'), {
    series: tempSeries,
    yFormat: (v) => `${fmt.num(v, 0)} °C`,
    y2Format: (v) => `${fmt.num(v, 0)} W`,
    ySize: 50,
    y2Size: 50,
    yRange: (u, mn, mx) => [Math.min(20, Math.floor((mn ?? 30) / 10) * 10), Math.max(90, Math.ceil(((mx ?? 80) + 5) / 10) * 10)],
    showY2: $('#chart-power-toggle').checked,
  });
  if (histRange) setChartData(histRange);
  setChartLive(s);
}

function setChartData(h) {
  if (!chartHash || !h || !h.t) return;
  const hk = { total: h.total_hashrate || [] };
  const tk = {};
  for (const [pci, g] of Object.entries(h.gpus || {})) {
    hk[`h:${pci}`] = g.hashrate || [];
    tk[`t:${pci}`] = g.temp_c || [];
    tk[`p:${pci}`] = g.power_w || [];
  }
  chartHash.set(h.t, hk);
  chartTemp.set(h.t, tk);
}

function setChartLive(s) {
  if (!chartHash) return;
  const hk = { total: s.summary ? (s.summary.live_hashrate ?? s.summary.hashrate) : null };
  const tk = {};
  for (const g of s.gpus || []) {
    hk[`h:${g.pci}`] = g.hashrate;
    tk[`t:${g.pci}`] = g.temp_c;
    tk[`p:${g.pci}`] = g.power_w;
  }
  chartHash.setLive(hk);
  chartTemp.setLive(tk);
}

function initCharts() {
  $('#range-tabs').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-v]');
    if (!b || b.dataset.v === range) return;
    range = b.dataset.v;
    $$('#range-tabs button').forEach((x) => x.classList.toggle('on', x === b));
    try { localStorage.setItem('mc.range', range); } catch { /* ignore */ }
    loadHistory();
  });
  try {
    const saved = localStorage.getItem('mc.range');
    if (saved && $$('#range-tabs button').some((b) => b.dataset.v === saved)) {
      range = saved;
      $$('#range-tabs button').forEach((x) => x.classList.toggle('on', x.dataset.v === saved));
    }
  } catch { /* ignore */ }
  $('#chart-power-toggle').addEventListener('change', (e) => { if (chartTemp) chartTemp.setShowY2(e.target.checked); });
}

// ------------------------------------------------------------------ polling
async function pollState(force = false) {
  if (inflight && !force) return;
  if (document.hidden && !force) return;
  clearTimeout(stateTimer);
  inflight = true;
  try {
    const s = await api.state();
    failures = 0;
    setOffline(false);
    onState(s);
  } catch (e) {
    failures++;
    setOffline(true, e.message);
  } finally {
    inflight = false;
    stateTimer = setTimeout(() => pollState(), STATE_MS);
  }
}

function onState(s) {
  state = s;
  updateTopbar(s);
  updateTiles(s);
  updatePrice(s);
  grid.update(s);
  ensureCharts(s);
  setChartLive(s);
  updateGuardian(s);
  updateExtras(s);
  updateDifficulty(s);
  updateProfiles(s);
  pushEvents(s.events || []);
  updateBanners(s);
  updateTitle(s);
}

async function loadHistory() {
  clearTimeout(histTimer);
  if (document.hidden) { histTimer = setTimeout(() => loadHistory(), HISTORY_MS); return; }
  try {
    const reqs = [api.history(range)];
    if (range !== '1h') reqs.push(api.history('1h'));
    const [hr, h1] = await Promise.all(reqs);
    histRange = hr;
    hist1h = range === '1h' ? hr : h1;
    setChartData(histRange);
    setTilesHistory(hist1h);
    grid.setHistory(hist1h);
  } catch (e) {
    console.warn('history load failed', e);
  } finally {
    histTimer = setTimeout(() => loadHistory(), HISTORY_MS);
  }
}

async function reloadSettings() {
  try {
    const s = await api.settings();
    const doc = s && s.settings ? s.settings : s;
    setGuardianSettings(doc.guardian);
    setPriceSettings(doc.external);
    applySettings(doc);
    if (doc.worker) setText($('#rig-name'), doc.worker, false);
  } catch (e) {
    console.warn('settings load failed', e);
  }
}

function setOffline(flag, detail = '') {
  const banner = $('#banner-offline');
  if (flag && failures < 2) return; // one blip is not an outage
  if (offline === flag) {
    if (flag) setText($('#banner-offline-detail'), detail, false);
    return;
  }
  offline = flag;
  show(banner, flag);
  setText($('#banner-offline-detail'), flag ? detail : '', false);
  if (flag) {
    $('#miner-pill').setAttribute('data-state', 'faulted');
    setText($('#miner-pill-text'), 'No backend', false);
    document.title = 'Offline — Mining Control';
  } else {
    toast({ kind: 'success', title: 'Backend reachable again', timeout: 3000 });
  }
}

function updateBanners(s) {
  const m = s.miner || {};
  const running = m.state === 'mining' || m.state === 'starting';
  const needs = !!m.restart_required && running;
  show($('#banner-restart'), needs);
  if (needs) setText($('#banner-restart-reasons'), (m.restart_reasons || []).join(' · ') || 'settings changed', false);
}

function updateTitle(s) {
  const m = s.miner || {};
  const hp = fmt.hashParts(s.summary ? (s.summary.live_hashrate ?? s.summary.hashrate) : null);
  const t = m.state === 'mining' ? `${hp.value} ${hp.unit} — Mining Control` : `${(m.state || 'stopped')[0].toUpperCase()}${(m.state || 'stopped').slice(1)} — Mining Control`;
  if (document.title !== t) document.title = t;
}

// ------------------------------------------------------------------ boot
let grid = null;

function boot() {
  initLayout();
  initUi();
  initTopbar(ctx);
  initTiles();
  initPrice();
  initDifficulty();
  grid = new GpuGrid($('#gpu-grid'), ctx);
  initCharts();
  initProfiles(ctx);
  initGuardian(ctx);
  initEvents();
  initSettings(ctx);
  initPhoneAccess(ctx);
  $('#banner-restart-btn').addEventListener('click', () => ctx.restartMiner());

  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) { pollState(true); loadHistory(); }
  });

  pollState(true);
  loadHistory();
  reloadSettings();
  registerServiceWorker();
}

// PWA shell: network-first worker that never caches /api/. Browsers only allow a service worker on a
// secure context (https or localhost), so over plain http on the LAN this quietly does nothing.
function registerServiceWorker() {
  if (!('serviceWorker' in navigator) || !window.isSecureContext) return;
  try {
    navigator.serviceWorker.register('/sw.js').catch((e) => console.info('service worker not registered:', e.message));
  } catch { /* ignore */ }
}

boot();
