// Guardian panel: toggle, state, counters, editable thresholds.
import { $, setText, setAttr, setDisabled, show } from './dom.js';
import * as fmt from './format.js';
import { toast, toastError, busy } from './ui.js';
import { api } from './api.js';

const FIELDS = ['check_interval_s', 'stall_seconds', 'stall_power_fraction', 'api_timeout_restart_s',
  'pool_disconnect_restart_s', 'max_restarts_per_hour', 'step_down_mhz', 'min_core_offset', 'heal_drop_pct', 'heal_minutes'];

let saved = null;   // last known settings.guardian
let dirty = false;
let togglePending = false;
let ctxRef = null;

export function initGuardian(ctx) {
  ctxRef = ctx;
  const form = $('#guardian-form');
  form.addEventListener('input', refreshDirty);
  form.addEventListener('submit', (e) => { e.preventDefault(); save(); });
  $('#guardian-revert').addEventListener('click', () => { fill(saved); refreshDirty(); });
  $('#guardian-enabled').addEventListener('change', async (e) => {
    const want = e.target.checked;
    togglePending = true;
    try {
      await api.guardian(want);
      toast({ kind: want ? 'success' : 'info', title: want ? 'Guardian enabled' : 'Guardian disabled' });
      ctx.refresh();
    } catch (err) {
      e.target.checked = !want;
      toastError(err, 'Guardian toggle failed');
    } finally {
      togglePending = false;
    }
  });
}

export function setGuardianSettings(g) {
  if (!g) return;
  const changed = JSON.stringify(g) !== JSON.stringify(saved);
  saved = { ...g };
  if (!dirty && changed) fill(saved);
  refreshDirty();
}

function fill(g) {
  if (!g) return;
  const form = $('#guardian-form');
  for (const k of FIELDS) {
    const el = form.elements[k];
    if (el && k in g && el.value !== String(g[k])) el.value = String(g[k]);
  }
}

function read() {
  const form = $('#guardian-form');
  const out = {};
  for (const k of FIELDS) {
    const el = form.elements[k];
    if (!el) continue;
    const v = Number(el.value);
    if (Number.isFinite(v)) out[k] = k === 'stall_power_fraction' ? v : Math.round(v);
  }
  return out;
}

function refreshDirty() {
  if (!saved) return;
  const cur = read();
  dirty = FIELDS.some((k) => k in cur && Number(cur[k]) !== Number(saved[k]));
  setDisabled($('#guardian-save'), !dirty);
  show($('#guardian-revert'), dirty);
}

async function save() {
  const cur = read();
  const patch = {};
  for (const k of FIELDS) if (k in cur && Number(cur[k]) !== Number(saved[k])) patch[k] = cur[k];
  if (!Object.keys(patch).length) return;
  try {
    await busy($('#guardian-save'), () => api.saveSettings({ guardian: patch }));
    saved = { ...saved, ...patch };
    dirty = false;
    refreshDirty();
    toast({ kind: 'success', title: 'Guardian thresholds saved', message: Object.keys(patch).map((k) => `${k.replace(/_/g, ' ')} = ${patch[k]}`).join(', ') });
    ctxRef.reloadSettings();
  } catch (e) {
    toastError(e, 'Save failed');
  }
}

export function updateGuardian(s) {
  const g = s.guardian || {};
  const cb = $('#guardian-enabled');
  if (!togglePending && cb.checked !== !!g.enabled) cb.checked = !!g.enabled;
  const st = g.enabled ? (g.state || 'idle') : 'off';
  const pill = $('#guardian-pill');
  setAttr(pill, 'data-state', { watching: 'mining', cooldown: 'starting', gave_up: 'faulted', idle: 'stopped', off: 'stopped' }[st] || 'stopped');
  setText($('#guardian-pill-text'), { watching: 'watching', cooldown: 'cooldown', gave_up: 'gave up', idle: 'idle', off: 'off' }[st] || st, false);
  const max = saved?.max_restarts_per_hour;
  setText($('#g-restarts'), fmt.isNum(max) ? `${fmt.num(g.restarts_last_hour)} / ${fmt.num(max)}` : fmt.num(g.restarts_last_hour));
  setText($('#g-lastcheck'), fmt.isNum(g.last_check) ? fmt.ago(g.last_check) : fmt.DASH, false);
  const la = $('#g-lastaction');
  setText(la, g.last_action && g.last_action !== 'none' ? g.last_action : 'none', false);
  la.title = g.last_action || '';

  // auto-heal: each card's learned "normal" at its current settings
  const heal = g.heal || {};
  const el = $('#g-heal');
  if (heal.enabled === false) {
    setText(el, 'off', false);
  } else {
    const labels = Object.fromEntries((s.gpus || []).map((x) => [x.pci, x.label || x.pci]));
    const normals = Object.entries(heal.normals || {}).map(([pci, n]) => `${labels[pci] || pci} ${fmt.num(n.normal_ths, 1)}`);
    let txt = normals.length ? `normal: ${normals.join(' · ')} TH/s` : 'learning normal (~30 min)';
    if (heal.heals_6h) txt += ` · ${heal.heals_6h} heal${heal.heals_6h > 1 ? 's' : ''} in 6 h`;
    setText(el, txt, false);
    el.title = heal.note || (heal.last_heal ? `last heal ${fmt.ago(heal.last_heal)}` : '');
  }
}
