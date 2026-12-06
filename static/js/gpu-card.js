// One card per GPU: live readouts, meters, sparklines and the OC controls.
import { h, clear, setText, setAttr, show, setDisabled, setRange, fillRange, markPos } from './dom.js';
import * as fmt from './format.js';
import { Sparkline, GPU_COLORS, COLORS } from './charts.js';
import { toast, toastError, confirm, busy } from './ui.js';
import { api } from './api.js';
import { isPhone, onLayoutChange } from './layout.js';

export const CORE_MIN = -300;
export const CORE_MAX = 500;
export const MEM_MIN = -500;
export const MEM_MAX = 1500;
const CLOCK_SCALE = 3200;
const MEM_TEMP_LIMIT = 95;
const MEM_TEMP_SCALE = 105;

const METERS = [
  { key: 'temp', label: 'Core temp' },
  { key: 'memtemp', label: 'Memory temp' },
  { key: 'power', label: 'Power' },
  { key: 'fan', label: 'Fan' },
  { key: 'clock', label: 'Core clock' },
  { key: 'vram', label: 'VRAM' },
];

const FLAGS = {
  power: ['power capped', 'warn'],
  temperature: ['thermal', 'thermal'],
  thermal: ['thermal', 'thermal'],
  sw_thermal: ['thermal', 'thermal'],
  hw_thermal: ['thermal', 'thermal'],
  hw_slowdown: ['hw slowdown', 'thermal'],
  power_brake: ['power brake', 'thermal'],
  utilization: ['idle', 'info'],
};

export function statusOf(gpu) {
  const s = String(gpu.status || '').toLowerCase();
  if (gpu.present === false) return { state: 'fault', text: 'Missing' };
  if (!gpu.enabled) return { state: 'disabled', text: 'Disabled' };
  if (s.includes('fault') || s.includes('error')) return { state: 'fault', text: 'Fault' };
  if (gpu.mining) return { state: 'mining', text: 'Mining' };
  if (s.includes('start')) return { state: 'starting', text: 'Starting' };
  return { state: 'idle', text: gpu.status || 'Idle' };
}

export function fanStr(fan) {
  if (!fan || !fan.mode || fan.mode === 'auto') return 'auto';
  if (fan.mode === 'fixed') return `fixed ${fmt.num(fan.pct, 0)} %`;
  return `target ${fmt.num(fan.target_c, 0)} °C (${fmt.num(fan.min_pct, 0)}–${fmt.num(fan.max_pct, 0)} %)`;
}

function tempLevel(frac) {
  if (frac >= 0.94) return 'hot';
  if (frac >= 0.82) return 'warn';
  return 'ok';
}

function normFan(fan, dflt = {}) {
  return {
    mode: fan?.mode || 'auto',
    pct: fan?.pct ?? dflt.pct ?? 70,
    target_c: fan?.target_c ?? dflt.target_c ?? 70,
    min_pct: fan?.min_pct ?? dflt.min_pct ?? 40,
    max_pct: fan?.max_pct ?? dflt.max_pct ?? 100,
  };
}

function fanEqual(a, b) {
  if (a.mode !== b.mode) return false;
  if (a.mode === 'fixed') return a.pct === b.pct;
  if (a.mode === 'target') return a.target_c === b.target_c && a.min_pct === b.min_pct && a.max_pct === b.max_pct;
  return true;
}

export class GpuCard {
  constructor(pci, index, ctx) {
    this.pci = pci;
    this.ctx = ctx;
    this.color = GPU_COLORS[index % GPU_COLORS.length];
    const tpl = document.getElementById('tpl-gpu-card');
    this.el = tpl.content.firstElementChild.cloneNode(true);
    this.el.dataset.pci = pci;
    this.el.style.setProperty('--gpu-color', this.color);
    this.q = (sel) => this.el.querySelector(sel);
    this.gpu = null;
    this.miner = null;
    this.base = null;      // control values as saved on the backend
    this.draft = null;     // control values as edited; null = in sync with base
    this.togglePending = false;
    this.editingLabel = false;
    this.chipKey = '';
    this.m = {};
    this.buildMeters();
    this.bind();
    this.sparkHash = new Sparkline(this.q('.gpu-spark-hash'), { color: this.color, min: 0 });
    this.sparkTemp = new Sparkline(this.q('.gpu-spark-temp'), { color: COLORS.amber, fill: true });
    // "Tune" disclosure: controls are always open on desktop, collapsed by default on phones
    this.tune = this.q('.gpu-tune');
    this.tune.open = !isPhone();
    this.unsubLayout = onLayoutChange((phone) => { if (!phone) this.tune.open = true; });
  }

  // ---------------------------------------------------------------- build
  buildMeters() {
    const root = this.q('.meters');
    for (const d of METERS) {
      const num = h('span');
      const unit = h('small');
      const value = h('span.meter-value', null, num, unit);
      const sub = h('span.meter-sub');
      const fill = h('i.meter-fill');
      const mark = h('i.meter-mark', { hidden: true });
      const el = h('div.meter', { dataset: { m: d.key } },
        h('div.meter-head', null, h('span.meter-label', null, d.label), value),
        h('div.meter-bar', null, fill, mark),
        sub);
      root.appendChild(el);
      this.m[d.key] = { el, num, unit, sub, fill, mark };
    }
  }

  setMeter(key, { value, unit = '', sub = '', frac = 0, level = null, color = null, mark = null }) {
    const m = this.m[key];
    setText(m.num, value);
    setText(m.unit, unit, false);
    setText(m.sub, sub, false);
    const w = `${(Math.max(0, Math.min(1, frac || 0)) * 100).toFixed(1)}%`;
    if (m.fill.style.width !== w) m.fill.style.width = w;
    setAttr(m.el, 'data-level', level);
    setAttr(m.el, 'data-color', color);
    if (mark == null) show(m.mark, false);
    else {
      show(m.mark, true);
      const l = `${(Math.max(0, Math.min(1, mark)) * 100).toFixed(1)}%`;
      if (m.mark.style.left !== l) m.mark.style.left = l;
    }
  }

  bind() {
    const q = this.q;
    // enable toggle
    q('.gpu-enabled').addEventListener('change', () => this.onToggle());
    // label edit
    q('.gpu-label').addEventListener('click', () => this.startLabelEdit());
    const li = q('.gpu-label-input');
    li.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); this.commitLabel(); }
      if (e.key === 'Escape') { e.preventDefault(); this.cancelLabel(); }
    });
    li.addEventListener('blur', () => { if (this.editingLabel) this.commitLabel(); });

    // sliders & numbers
    const power = q('.ctl-power');
    power.addEventListener('input', () => { this.edit('power_w', Number(power.value)); });
    const core = q('.ctl-core');
    const coreNum = q('.ctl-core-num');
    core.addEventListener('input', () => this.edit('core_offset', Number(core.value)));
    coreNum.addEventListener('change', () => this.edit('core_offset', this.clampNum(coreNum, core)));
    const mem = q('.ctl-mem');
    const memNum = q('.ctl-mem-num');
    mem.addEventListener('input', () => this.edit('mem_offset', Number(mem.value)));
    memNum.addEventListener('change', () => this.edit('mem_offset', this.clampNum(memNum, mem)));
    // fan
    q('.ctl-fan-mode').addEventListener('click', (e) => {
      const b = e.target.closest('button[data-v]');
      if (!b) return;
      this.editFan({ mode: b.dataset.v });
    });
    const fanPct = q('.ctl-fan-pct');
    fanPct.addEventListener('input', () => this.editFan({ pct: Number(fanPct.value) }));
    q('.ctl-fan-target').addEventListener('change', (e) => this.editFan({ target_c: clampInt(e.target, 40, 90) }));
    q('.ctl-fan-min').addEventListener('change', (e) => this.editFan({ min_pct: clampInt(e.target, 0, 100) }));
    q('.ctl-fan-max').addEventListener('change', (e) => this.editFan({ max_pct: clampInt(e.target, 0, 100) }));
    // actions
    q('.ctl-apply').addEventListener('click', () => this.apply());
    q('.ctl-discard').addEventListener('click', () => { this.draft = null; this.setControls(this.base); this.refreshDirty(); });
    q('.ctl-reset').addEventListener('click', () => this.reset());
  }

  clampNum(numInput, range) {
    const min = Number(range.min);
    const max = Number(range.max);
    const step = Number(range.step) || 1;
    let v = Number(numInput.value);
    if (!Number.isFinite(v)) v = Number(range.value);
    v = Math.round(v / step) * step;
    v = Math.max(min, Math.min(max, v));
    numInput.value = String(v);
    return v;
  }

  // ---------------------------------------------------------------- state update
  update(gpu, miner) {
    this.gpu = gpu;
    this.miner = miner;
    const q = this.q;
    const st = statusOf(gpu);

    if (!this.editingLabel) setText(q('.gpu-label-text'), gpu.label || gpu.name || gpu.pci, false);
    setText(q('.gpu-name'), gpu.name || fmt.DASH, false);
    const pcie = gpu.pcie && gpu.pcie.gen ? ` · PCIe ${gpu.pcie.gen} ×${gpu.pcie.width}` : '';
    setText(q('.gpu-meta'), `${gpu.pci}${pcie}`, false);
    show(q('.gpu-source'), gpu.source === 'nvidia-smi');

    const pill = q('.gpu-status');
    setAttr(pill, 'data-state', st.state);
    setText(pill.querySelector('.pill-text'), st.text, false);
    if (gpu.status && gpu.status !== st.text) pill.title = gpu.status; else pill.removeAttribute('title');
    setAttr(this.el, 'data-state', st.state);

    const cb = q('.gpu-enabled');
    if (!this.togglePending && cb.checked !== !!gpu.enabled) cb.checked = !!gpu.enabled;

    // hero
    const hp = fmt.hashParts(fmt.isNum(gpu.live_hashrate) ? gpu.live_hashrate : gpu.hashrate);  // live 60 s rate
    setText(q('.gpu-hash-value'), hp.value);
    setText(q('.gpu-hash-unit'), hp.unit, false);
    setText(q('.gpu-avg'), fmt.hash(gpu.avg_hashrate));
    setText(q('.gpu-pool'), fmt.hash(gpu.pool_hashrate));
    show(q('.gpu-pool').parentElement, gpu.pool_hashrate != null);   // SRBMiner has no per-card pool rate
    setText(q('.gpu-acc'), fmt.num(gpu.accepted));
    setText(q('.gpu-rej'), fmt.num(gpu.rejected));
    setText(q('.gpu-stale'), fmt.num(gpu.stale));
    this.updateChips(gpu);

    // meters
    const limit = gpu.temp_limit_c || 85;
    const tfrac = fmt.isNum(gpu.temp_c) ? gpu.temp_c / limit : 0;
    this.setMeter('temp', {
      value: fmt.num(gpu.temp_c, 0), unit: '°C',
      sub: `limit ${fmt.num(limit, 0)} °C${fmt.isNum(gpu.hotspot_c) ? ` · hotspot ${fmt.num(gpu.hotspot_c, 0)} °C` : ''}`,
      frac: tfrac, level: tempLevel(tfrac), mark: 0.82,
    });
    if (fmt.isNum(gpu.mem_temp_c)) {
      const mf = gpu.mem_temp_c / MEM_TEMP_LIMIT;
      this.setMeter('memtemp', {
        value: fmt.num(gpu.mem_temp_c, 0), unit: '°C', sub: `limit ${MEM_TEMP_LIMIT} °C`,
        frac: gpu.mem_temp_c / MEM_TEMP_SCALE, level: tempLevel(mf), mark: MEM_TEMP_LIMIT / MEM_TEMP_SCALE,
      });
    } else {
      this.setMeter('memtemp', { value: fmt.DASH, unit: '', sub: 'no sensor', frac: 0, color: 'dim' });
    }
    const pmax = gpu.power_max_w || gpu.power_limit_w || 1;
    this.setMeter('power', {
      value: fmt.num(gpu.power_w, 0), unit: 'W',
      sub: `limit ${fmt.num(gpu.power_limit_w, 0)} W · max ${fmt.num(gpu.power_max_w, 0)} W`,
      frac: (gpu.power_w || 0) / pmax, mark: (gpu.power_limit_w || 0) / pmax,
    });
    const fanMode = gpu.settings?.fan?.mode === 'target' ? 'target' : gpu.fan_auto ? 'auto' : 'fixed';
    this.setMeter('fan', {
      value: fmt.num(gpu.fan_pct, 0), unit: '%',
      sub: `${fanMode}${fmt.isNum(gpu.fan_rpm) ? ` · ${fmt.num(gpu.fan_rpm, 0)} rpm` : ''}`,
      frac: (gpu.fan_pct || 0) / 100, color: 'violet',
    });
    this.setMeter('clock', {
      value: fmt.num(gpu.core_mhz, 0), unit: 'MHz',
      sub: `${fmt.signed(gpu.core_offset)} MHz offset · mem ${fmt.num(gpu.mem_mhz, 0)}`,
      frac: (gpu.core_mhz || 0) / CLOCK_SCALE, color: 'text',
    });
    this.setMeter('vram', {
      value: fmt.num((gpu.vram_used_mb || 0) / 1024, 1), unit: `/ ${fmt.num((gpu.vram_total_mb || 0) / 1024, 1)} GB`,
      sub: `${fmt.num(gpu.util_pct, 0)} % util${fmt.isNum(gpu.voltage_mv) ? ` · ${fmt.num(gpu.voltage_mv, 0)} mV` : ''}`,
      frac: gpu.vram_total_mb ? (gpu.vram_used_mb || 0) / gpu.vram_total_mb : 0, color: 'dim',
    });

    // controls
    this.updateBounds(gpu);
    const base = this.baseFrom(gpu);
    const baseChanged = !this.base || JSON.stringify(base) !== JSON.stringify(this.base);
    this.base = base;
    if (!this.draft && baseChanged) this.setControls(base);
    this.refreshDirty();
  }

  updateChips(gpu) {
    const flags = (gpu.perf_limits || []).filter((f) => FLAGS[f]);
    const key = flags.join('|');
    if (key === this.chipKey) return;
    this.chipKey = key;
    const root = clear(this.q('.gpu-chips'));
    for (const f of flags) {
      const [label, kind] = FLAGS[f];
      root.appendChild(h('span.chip-flag', { dataset: { kind }, title: `perf.limit.${f}` }, label));
    }
  }

  setHistory(hist) {
    const g = hist && hist.gpus && hist.gpus[this.pci];
    if (!g) return;
    this.sparkHash.set(hist.t, g.hashrate || []);
    this.sparkTemp.set(hist.t, g.temp_c || []);
  }

  // ---------------------------------------------------------------- controls
  baseFrom(gpu) {
    const s = gpu.settings || {};
    return {
      power_w: fmt.isNum(s.power_w) ? s.power_w : gpu.power_default_w,
      core_offset: fmt.isNum(s.core_offset) ? s.core_offset : 0,
      mem_offset: fmt.isNum(s.mem_offset) ? s.mem_offset : 0,
      fan: normFan(s.fan),
    };
  }

  updateBounds(gpu) {
    const q = this.q;
    const r = gpu.ranges || {};
    const [pmin, pmax] = r.power_w || [gpu.power_min_w, gpu.power_max_w];
    const power = q('.ctl-power');
    if (fmt.isNum(pmin) && fmt.isNum(pmax) && (Number(power.min) !== pmin || Number(power.max) !== pmax)) {
      power.min = String(pmin);
      power.max = String(pmax);
      fillRange(power);
    }
    const dflt = gpu.power_default_w;
    if (fmt.isNum(dflt)) {
      q('.ctl-power-mark').style.left = markPos(Number(power.min), Number(power.max), dflt);
      setText(q('.ctl-power-hint'), `default ${fmt.num(dflt, 0)} W`, false);
    }
    const [cmin, cmax] = r.core_offset || [CORE_MIN, CORE_MAX];
    this.setBounds(q('.ctl-core'), q('.ctl-core-num'), Math.max(CORE_MIN, cmin), Math.min(CORE_MAX, cmax), q('.ctl-core-mark'));
    const [mmin, mmax] = r.mem_offset || [MEM_MIN, MEM_MAX];
    this.setBounds(q('.ctl-mem'), q('.ctl-mem-num'), Math.max(MEM_MIN, mmin), Math.min(MEM_MAX, mmax), q('.ctl-mem-mark'));
  }

  setBounds(range, num, min, max, mark) {
    if (Number(range.min) !== min || Number(range.max) !== max) {
      range.min = String(min); range.max = String(max);
      num.min = String(min); num.max = String(max);
      fillRange(range);
      mark.style.left = markPos(min, max, 0);
    }
  }

  setControls(v) {
    const q = this.q;
    setRange(q('.ctl-power'), v.power_w);
    setText(q('.ctl-power-out'), fmt.watts(v.power_w), false);
    setRange(q('.ctl-core'), v.core_offset);
    if (q('.ctl-core-num').value !== String(v.core_offset)) q('.ctl-core-num').value = String(v.core_offset);
    setRange(q('.ctl-mem'), v.mem_offset);
    if (q('.ctl-mem-num').value !== String(v.mem_offset)) q('.ctl-mem-num').value = String(v.mem_offset);
    const f = v.fan;
    for (const b of q('.ctl-fan-mode').querySelectorAll('button')) b.classList.toggle('on', b.dataset.v === f.mode);
    show(q('.fan-fixed'), f.mode === 'fixed');
    show(q('.fan-target'), f.mode === 'target');
    show(q('.fan-auto'), f.mode === 'auto');
    setRange(q('.ctl-fan-pct'), f.pct);
    setText(q('.ctl-fan-pct-out'), fmt.pct(f.pct), false);
    const setNum = (sel, val) => { const el = q(sel); if (el.value !== String(val)) el.value = String(val); };
    setNum('.ctl-fan-target', f.target_c);
    setNum('.ctl-fan-min', f.min_pct);
    setNum('.ctl-fan-max', f.max_pct);
    setText(q('.gpu-tune-brief'), `${fmt.watts(v.power_w)} · ${fmt.signed(v.core_offset)} MHz · fan ${fanStr(f)}`, false);
  }

  edit(key, value) {
    if (!this.base) return;
    if (!this.draft) this.draft = JSON.parse(JSON.stringify(this.base));
    this.draft[key] = value;
    this.setControls(this.draft);
    this.refreshDirty();
  }

  editFan(patch) {
    if (!this.base) return;
    if (!this.draft) this.draft = JSON.parse(JSON.stringify(this.base));
    Object.assign(this.draft.fan, patch);
    if (this.draft.fan.min_pct > this.draft.fan.max_pct) this.draft.fan.max_pct = this.draft.fan.min_pct;
    this.setControls(this.draft);
    this.refreshDirty();
  }

  changes() {
    if (!this.draft || !this.base) return {};
    const c = {};
    if (this.draft.power_w !== this.base.power_w) c.power_w = this.draft.power_w;
    if (this.draft.core_offset !== this.base.core_offset) c.core_offset = this.draft.core_offset;
    if (this.draft.mem_offset !== this.base.mem_offset) c.mem_offset = this.draft.mem_offset;
    if (!fanEqual(this.draft.fan, this.base.fan)) {
      const f = this.draft.fan;
      c.fan = f.mode === 'auto' ? { mode: 'auto' }
        : f.mode === 'fixed' ? { mode: 'fixed', pct: f.pct }
          : { mode: 'target', target_c: f.target_c, min_pct: f.min_pct, max_pct: f.max_pct };
    }
    return c;
  }

  describe(c) {
    const parts = [];
    if ('power_w' in c) parts.push(`power ${fmt.watts(this.base.power_w)} → ${fmt.watts(c.power_w)}`);
    if ('core_offset' in c) parts.push(`core ${fmt.signed(this.base.core_offset)} → ${fmt.signed(c.core_offset)} MHz`);
    if ('mem_offset' in c) parts.push(`mem ${fmt.signed(this.base.mem_offset)} → ${fmt.signed(c.mem_offset)} MHz`);
    if ('fan' in c) parts.push(`fan ${fanStr(this.base.fan)} → ${fanStr(c.fan)}`);
    return parts.join(' · ');
  }

  refreshDirty() {
    const c = this.changes();
    const dirty = Object.keys(c).length > 0;
    if (!dirty && this.draft) this.draft = null;
    setDisabled(this.q('.ctl-apply'), !dirty);
    show(this.q('.ctl-discard'), dirty);
    show(this.q('.gpu-tune-dirty'), dirty);
    const note = this.q('.ctl-dirty-note');
    if (dirty) {
      const running = this.miner && (this.miner.state === 'mining' || this.miner.state === 'starting');
      const needsRestart = c.fan && (c.fan.mode === 'target' || this.base.fan.mode === 'target');
      const txt = needsRestart && running ? 'needs a miner restart' : running && this.gpu?.enabled ? 'applies live' : 'applies at next start';
      setText(note, txt, false);
      note.style.color = needsRestart && running ? 'var(--amber)' : '';
    } else {
      setText(note, '', false);
    }
  }

  async apply() {
    const c = this.changes();
    if (!Object.keys(c).length) return;
    const btn = this.q('.ctl-apply');
    const desc = this.describe(c);
    const label = this.gpu?.label || this.pci;
    try {
      const res = await busy(btn, () => api.gpu(this.pci, c));
      this.draft = null;
      if (res.restart_required) {
        toast({
          kind: 'warn', title: 'Saved — restart required', message: `${label}: ${desc}`, timeout: 12000,
          action: { label: 'Restart', kind: 'amber', onClick: () => this.ctx.restartMiner() },
        });
      } else if (res.applied_live && res.applied_live.length) {
        toast({ kind: 'success', title: 'Applied live', message: `${label}: ${desc}` });
      } else {
        toast({ kind: 'info', title: 'Saved', message: `${label}: ${desc} — applies at the next start` });
      }
      this.ctx.refresh();
    } catch (e) {
      toastError(e, 'Apply failed');
      this.refreshDirty();
    }
  }

  async reset() {
    const label = this.gpu?.label || this.pci;
    const dflt = this.gpu?.power_default_w;
    const r = await confirm({
      title: `Reset ${label} to driver defaults?`,
      body: [h('p', null, 'Core and memory offsets go to 0, the power limit to ', h('b', null, fmt.watts(dflt)), ' and the fan back to auto.')],
      buttons: [{ label: 'Reset', value: true, kind: 'danger' }],
    });
    if (!r) return;
    try {
      const res = await busy(this.q('.ctl-reset'), () => api.gpuReset(this.pci));
      this.draft = null;
      toast({
        kind: res.restart_required ? 'warn' : 'success',
        title: res.restart_required ? 'Reset saved — restart required' : 'Reset to defaults',
        message: label,
        action: res.restart_required ? { label: 'Restart', kind: 'amber', onClick: () => this.ctx.restartMiner() } : null,
      });
      this.ctx.refresh();
    } catch (e) {
      toastError(e, 'Reset failed');
    }
  }

  // ---------------------------------------------------------------- enable toggle
  async onToggle() {
    const cb = this.q('.gpu-enabled');
    const want = cb.checked;
    const label = this.gpu?.label || this.pci;
    const running = this.miner && (this.miner.state === 'mining' || this.miner.state === 'starting');
    this.togglePending = true;
    let restart = false;
    try {
      if (!want) {
        const r = await confirm({
          title: `Disable ${label}?`,
          body: running
            ? [h('p', null, 'Enabling or disabling a card is config-only, so the miner ', h('b', null, 'needs a restart'), ' before it stops using this GPU. Restart now, or later?')]
            : `${label} will be skipped at the next miner start.`,
          buttons: running
            ? [{ label: 'Later', value: 'later' }, { label: 'Restart now', value: 'now', kind: 'amber' }]
            : [{ label: 'Disable', value: 'later', kind: 'danger' }],
        });
        if (!r) { cb.checked = true; return; }
        restart = r === 'now';
      } else if (running) {
        const r = await confirm({
          title: `Enable ${label}?`,
          body: [h('p', null, 'The miner ', h('b', null, 'needs a restart'), ' to pick up the card. Restart now, or later?')],
          buttons: [{ label: 'Later', value: 'later' }, { label: 'Restart now', value: 'now', kind: 'amber' }],
        });
        if (!r) { cb.checked = false; return; }
        restart = r === 'now';
      }
      const res = await api.gpu(this.pci, { enabled: want, restart });
      if (restart) toast({ kind: 'info', title: `${label} ${want ? 'enabled' : 'disabled'}`, message: 'Restarting the miner…' });
      else if (res.restart_required) {
        toast({
          kind: 'warn', title: `${label} ${want ? 'enabled' : 'disabled'} — restart required`, timeout: 12000,
          message: (res.restart_reasons || []).join('; '),
          action: { label: 'Restart', kind: 'amber', onClick: () => this.ctx.restartMiner() },
        });
      } else toast({ kind: 'success', title: `${label} ${want ? 'enabled' : 'disabled'}` });
      this.ctx.refresh();
    } catch (e) {
      cb.checked = !want;
      toastError(e, 'Could not change GPU');
    } finally {
      this.togglePending = false;
    }
  }

  // ---------------------------------------------------------------- label edit
  startLabelEdit() {
    if (this.editingLabel) return;
    this.editingLabel = true;
    const input = this.q('.gpu-label-input');
    input.value = this.gpu?.label || '';
    show(this.q('.gpu-label'), false);
    show(input, true);
    input.focus();
    input.select();
  }

  cancelLabel() {
    this.editingLabel = false;
    show(this.q('.gpu-label-input'), false);
    show(this.q('.gpu-label'), true);
  }

  async commitLabel() {
    const input = this.q('.gpu-label-input');
    const v = input.value.trim();
    this.cancelLabel();
    if (!v || v === this.gpu?.label) return;
    try {
      setText(this.q('.gpu-label-text'), v, false);
      await api.gpu(this.pci, { label: v });
      toast({ kind: 'success', title: 'Renamed', message: `${this.pci} → ${v}` });
      this.ctx.refresh();
    } catch (e) {
      toastError(e, 'Rename failed');
    }
  }

  destroy() {
    this.sparkHash.destroy();
    this.sparkTemp.destroy();
    if (this.unsubLayout) this.unsubLayout();
    this.el.remove();
  }
}

function clampInt(input, min, max) {
  let v = Math.round(Number(input.value));
  if (!Number.isFinite(v)) v = min;
  v = Math.max(min, Math.min(max, v));
  input.value = String(v);
  return v;
}

/** Manages the grid of cards. */
export class GpuGrid {
  constructor(root, ctx) {
    this.root = root;
    this.ctx = ctx;
    this.cards = new Map();
    this.hist = null;
  }

  update(state) {
    const gpus = (state.gpus || []).slice().sort((a, b) => (a.index ?? 0) - (b.index ?? 0));
    const seen = new Set();
    gpus.forEach((g, i) => {
      seen.add(g.pci);
      let card = this.cards.get(g.pci);
      if (!card) {
        card = new GpuCard(g.pci, i, this.ctx);
        this.cards.set(g.pci, card);
        this.root.appendChild(card.el);
        if (this.hist) card.setHistory(this.hist);
      }
      card.update(g, state.miner || {});
    });
    for (const [pci, card] of this.cards) {
      if (!seen.has(pci)) { card.destroy(); this.cards.delete(pci); }
    }
  }

  setHistory(hist) {
    this.hist = hist;
    for (const card of this.cards.values()) card.setHistory(hist);
  }
}
