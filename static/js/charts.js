// uPlot wrappers: sparklines and the two history charts with a custom legend.
import uPlot from '../vendor/uPlot.esm.js';
import { h, clear } from './dom.js';
import * as fmt from './format.js';

const css = getComputedStyle(document.documentElement);
export const COLORS = {
  text: css.getPropertyValue('--text').trim() || '#e8edf5',
  dim: css.getPropertyValue('--dim').trim() || '#8a96a8',
  line: css.getPropertyValue('--line').trim() || '#1f2836',
  accent: css.getPropertyValue('--accent').trim() || '#3ddc84',
  amber: css.getPropertyValue('--amber').trim() || '#f5b83d',
  red: css.getPropertyValue('--red').trim() || '#ff5d5d',
  blue: css.getPropertyValue('--blue').trim() || '#5aa7ff',
  violet: css.getPropertyValue('--violet').trim() || '#a78bfa',
};
export const GPU_COLORS = [COLORS.blue, COLORS.violet, COLORS.accent, COLORS.amber, COLORS.red];
const FONT = '11px Inter, "Segoe UI", system-ui, sans-serif';

function hexA(hex, a) {
  const m = /^#([0-9a-f]{6})$/i.exec(hex.trim());
  if (!m) return hex;
  const n = parseInt(m[1], 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
}

function lastValue(arr) {
  if (!arr) return null;
  for (let i = arr.length - 1; i >= 0; i--) if (arr[i] != null) return arr[i];
  return null;
}

// ------------------------------------------------------------------ sparkline
export class Sparkline {
  constructor(el, { color = COLORS.blue, fill = true, min = null } = {}) {
    this.el = el;
    this.color = color;
    this.fill = fill;
    this.min = min;
    this.u = null;
    this.data = null;
    this.ro = new ResizeObserver(() => this.resize());
    this.ro.observe(el);
  }

  size() {
    return { width: Math.max(10, this.el.clientWidth), height: Math.max(10, this.el.clientHeight) };
  }

  build() {
    if (this.u) { this.u.destroy(); this.u = null; }
    const { width, height } = this.size();
    if (width < 20 || !this.data) return;
    const opts = {
      width, height,
      pxAlign: 0,
      cursor: { show: false },
      select: { show: false },
      legend: { show: false },
      padding: [3, 0, 2, 0],
      scales: { x: { time: false }, y: { range: (u, mn, mx) => rangeY(mn, mx, this.min) } },
      axes: [{ show: false }, { show: false }],
      series: [
        {},
        { stroke: this.color, width: 1.25, fill: this.fill ? hexA(this.color, 0.12) : null, spanGaps: false, points: { show: false } },
      ],
    };
    this.u = new uPlot(opts, this.data, this.el);
  }

  set(t, v) {
    this.data = [t, v];
    if (!this.u) this.build();
    else this.u.setData(this.data);
  }

  resize() {
    if (!this.u) { if (this.data) this.build(); return; }
    const { width, height } = this.size();
    if (width < 20) return;
    if (this.u.width !== width || this.u.height !== height) this.u.setSize({ width, height });
  }

  destroy() {
    this.ro.disconnect();
    if (this.u) this.u.destroy();
    this.u = null;
  }
}

function rangeY(mn, mx, floor) {
  if (mn == null || mx == null) return [0, 1];
  if (floor != null) mn = Math.min(mn, floor);
  if (mn === mx) return [mn - 1, mx + 1];
  const pad = (mx - mn) * 0.15;
  return [floor != null ? Math.max(floor, mn - pad) : mn - pad, mx + pad];
}

// ------------------------------------------------------------------ time chart
/**
 * series: [{ key, label, color, scale:'y'|'y2', dash?, unit(fn), width }]
 * axes: { y: {label, format}, y2?: {label, format} }
 */
export class TimeChart {
  constructor(el, legendEl, { series, yFormat, y2Format, yRange, y2Range, showY2 = false, emptyText = 'No data yet', ySize = 48, y2Size = 46 }) {
    this.el = el;
    this.legendEl = legendEl;
    this.seriesDefs = series;
    this.yFormat = yFormat || ((v) => String(v));
    this.y2Format = y2Format || ((v) => String(v));
    this.ySize = ySize;
    this.y2Size = y2Size;
    this.yRange = yRange;
    this.y2Range = y2Range;
    this.showY2 = showY2;
    this.emptyText = emptyText;
    this.u = null;
    this.data = null;
    this.live = {};
    this.hoverIdx = null;
    this.empty = h('div.chart-empty', null, emptyText);
    this.el.appendChild(this.empty);
    this.legendItems = new Map();
    this.buildLegend();
    this.ro = new ResizeObserver(() => this.resize());
    this.ro.observe(el);
  }

  buildLegend() {
    clear(this.legendEl);
    this.legendItems.clear();
    for (const s of this.seriesDefs) {
      const item = h('span.lg', { style: { color: s.color } },
        h('i', { class: s.dash ? 'dashed' : '' }),
        h('span.lg-name', { style: { color: 'var(--dim)' } }, s.label),
        h('b.lg-val', null, fmt.DASH));
      this.legendItems.set(s.key, item);
      this.legendEl.appendChild(item);
    }
  }

  opts(width, height) {
    const self = this;
    const axes = [
      {
        stroke: COLORS.dim, font: FONT, gap: 6, size: 38,   /* room for the two-line "HH:mm / MMM D" labels */
        grid: { stroke: COLORS.line, width: 1 },
        ticks: { stroke: COLORS.line, width: 1, size: 4 },
        values: [
          [3600 * 24 * 365, '{YYYY}', null, null, null, null, null, null, 1],
          [3600 * 24 * 28, '{MMM}', '\n{YYYY}', null, null, null, null, null, 1],
          [3600 * 24, '{MMM} {D}', '\n{YYYY}', null, null, null, null, null, 1],
          [3600, '{HH}:{mm}', '\n{MMM} {D}', null, '\n{MMM} {D}', null, null, null, 1],
          [60, '{HH}:{mm}', '\n{MMM} {D}', null, '\n{MMM} {D}', null, null, null, 1],
          [1, ':{ss}', '\n{MMM} {D} {HH}:{mm}', null, '\n{HH}:{mm}', null, null, null, 1],
          [0.001, ':{ss}.{fff}', '\n{MMM} {D} {HH}:{mm}', null, '\n{HH}:{mm}', null, null, null, 1],
        ],
      },
      {
        scale: 'y', stroke: COLORS.dim, font: FONT, gap: 6, size: this.ySize,
        grid: { stroke: COLORS.line, width: 1 },
        ticks: { show: false },
        values: (u, vals) => vals.map((v) => self.yFormat(v)),
      },
    ];
    if (this.showY2) {
      axes.push({
        scale: 'y2', side: 1, stroke: COLORS.dim, font: FONT, gap: 6, size: this.y2Size,
        grid: { show: false }, ticks: { show: false },
        values: (u, vals) => vals.map((v) => self.y2Format(v)),
      });
    }
    const series = [{}];
    for (const s of this.seriesDefs) {
      series.push({
        label: s.label,
        scale: s.scale || 'y',
        stroke: s.color,
        width: s.width || 1.5,
        dash: s.dash ? [5, 4] : undefined,
        fill: s.fill ? hexA(s.color, 0.06) : undefined,
        spanGaps: false,
        points: { show: false },
        show: s.scale === 'y2' ? this.showY2 : true,
      });
    }
    return {
      width, height,
      pxAlign: 0,
      legend: { show: false },
      cursor: {
        x: true, y: false,
        points: { size: 6, width: 1.5, fill: (u, i) => (self.seriesDefs[i - 1] || {}).color || COLORS.text, stroke: COLORS.text },
        drag: { x: true, y: false, setScale: true },
      },
      scales: {
        x: { time: true },
        y: { range: this.yRange || ((u, mn, mx) => rangeY(mn, mx, 0)) },
        y2: { range: this.y2Range || ((u, mn, mx) => rangeY(mn, mx, 0)) },
      },
      axes,
      series,
      hooks: {
        setCursor: [(u) => { self.hoverIdx = u.cursor.idx ?? null; self.updateLegend(); }],
      },
    };
  }

  size() {
    return { width: Math.max(10, this.el.clientWidth), height: Math.max(10, this.el.clientHeight) };
  }

  build() {
    if (this.u) { this.u.destroy(); this.u = null; }
    const { width, height } = this.size();
    if (width < 40 || !this.data) return;
    this.u = new uPlot(this.opts(width, height), this.data, this.el);
    this.el.appendChild(this.empty);
  }

  /** data: { t:[], series: { key: [] } } */
  set(t, byKey) {
    const data = [t];
    let any = false;
    for (const s of this.seriesDefs) {
      const arr = byKey[s.key] || new Array(t.length).fill(null);
      if (!any && arr.some((v) => v != null)) any = true;
      data.push(arr);
    }
    this.data = data;
    this.empty.hidden = any;
    if (!this.u) this.build();
    else this.u.setData(this.data);
    this.updateLegend();
  }

  setLive(byKey) {
    this.live = byKey || {};
    if (this.hoverIdx == null) this.updateLegend();
  }

  setShowY2(flag) {
    if (this.showY2 === flag) return;
    this.showY2 = flag;
    for (const [key, item] of this.legendItems) {
      const def = this.seriesDefs.find((d) => d.key === key);
      if (def.scale === 'y2') item.classList.toggle('off', !flag);
    }
    this.build();
    this.updateLegend();
  }

  updateLegend() {
    const idx = this.hoverIdx;
    this.seriesDefs.forEach((s, i) => {
      const item = this.legendItems.get(s.key);
      if (!item) return;
      const valEl = item.lastElementChild;
      let v = null;
      if (idx != null && this.data) v = this.data[i + 1][idx];
      else if (s.key in this.live && this.live[s.key] != null) v = this.live[s.key];
      else if (this.data) v = lastValue(this.data[i + 1]);
      const str = v == null ? fmt.DASH : (s.format ? s.format(v) : String(v));
      if (valEl.textContent !== str) valEl.textContent = str;
    });
  }

  resize() {
    if (!this.u) { if (this.data) this.build(); return; }
    const { width, height } = this.size();
    if (width < 40) return;
    if (this.u.width !== width || this.u.height !== height) this.u.setSize({ width, height });
  }

  destroy() {
    this.ro.disconnect();
    if (this.u) this.u.destroy();
    this.u = null;
  }
}
