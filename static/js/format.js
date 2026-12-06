// Number / time formatting. Everything returns strings ready for tabular-nums text.

const cache = new Map();
function nf(min, max) {
  const k = `${min}:${max}`;
  let f = cache.get(k);
  if (!f) {
    f = new Intl.NumberFormat('en-CA', { minimumFractionDigits: min, maximumFractionDigits: max });
    cache.set(k, f);
  }
  return f;
}

export const DASH = '—';
export const MINUS = '−';

export function isNum(v) {
  return typeof v === 'number' && Number.isFinite(v);
}

export function num(v, d = 0) {
  if (!isNum(v)) return DASH;
  return nf(d, d).format(v).replace('-', MINUS);
}

export function numMax(v, d = 2) {
  if (!isNum(v)) return DASH;
  return nf(0, d).format(v).replace('-', MINUS);
}

/** Hashrate in H/s -> { value, unit } with a sensible unit. */
export function hashParts(h, digits = 1) {
  if (!isNum(h)) return { value: DASH, unit: 'TH/s' };
  const a = Math.abs(h);
  if (a >= 1e15) return { value: num(h / 1e15, 2), unit: 'PH/s' };
  if (a >= 1e12) return { value: num(h / 1e12, digits), unit: 'TH/s' };
  if (a >= 1e9) return { value: num(h / 1e9, digits), unit: 'GH/s' };
  if (a >= 1e6) return { value: num(h / 1e6, digits), unit: 'MH/s' };
  if (a === 0) return { value: num(0, digits), unit: 'TH/s' };
  return { value: num(h, 0), unit: 'H/s' };
}

export function hash(h, digits = 1) {
  const p = hashParts(h, digits);
  return p.value === DASH ? DASH : `${p.value} ${p.unit}`;
}

/** TH/s number (already divided) */
export function ths(v, d = 1) {
  return isNum(v) ? `${num(v, d)} TH/s` : DASH;
}

export function watts(w, d = 0) {
  return isNum(w) ? `${num(w, d)} W` : DASH;
}

export function cad(v, d = 2) {
  if (!isNum(v)) return DASH;
  const s = nf(d, d).format(Math.abs(v));
  return `${v < 0 ? MINUS : ''}$${s}`;
}

export function usd(v, d = 2) {
  return cad(v, d);
}

export function prl(v, d = 3) {
  return isNum(v) ? `${num(v, d)} PRL` : DASH;
}

export function pct(v, d = 0) {
  return isNum(v) ? `${num(v, d)} %` : DASH;
}

export function signed(v, d = 0) {
  if (!isNum(v)) return DASH;
  if (v > 0) return `+${num(v, d)}`;
  return num(v, d);
}

export function temp(v) {
  return isNum(v) ? `${num(v, 0)} °C` : DASH;
}

export function mhz(v) {
  return isNum(v) ? `${num(v, 0)} MHz` : DASH;
}

export function gb(mb, d = 1) {
  return isNum(mb) ? `${num(mb / 1024, d)} GB` : DASH;
}

export function duration(s) {
  if (!isNum(s)) return DASH;
  s = Math.max(0, Math.floor(s));
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${String(m).padStart(2, '0')}m`;
  if (m) return `${m}m ${String(sec).padStart(2, '0')}s`;
  return `${sec}s`;
}

export function ago(ts, now = Date.now() / 1000) {
  if (!isNum(ts) || ts <= 0) return DASH;
  const s = Math.max(0, now - ts);
  if (s < 45) return 'just now';
  if (s < 90) return '1 min ago';
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400 * 1.5) {
    const h = Math.floor(s / 3600);
    const m = Math.round((s % 3600) / 60);
    return m ? `${h} h ${m} min ago` : `${h} h ago`;
  }
  return `${Math.floor(s / 86400)} d ago`;
}

export function clock(ts) {
  if (!isNum(ts)) return DASH;
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString('en-CA', { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

export function dateTime(ts) {
  if (!isNum(ts)) return DASH;
  const d = new Date(ts * 1000);
  return d.toLocaleString('en-CA', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false });
}

export function ms(v) {
  return isNum(v) ? `${num(v, 0)} ms` : DASH;
}

export function pctChange(v) {
  if (!isNum(v)) return '';
  return `${v > 0 ? '+' : ''}${num(v, 1)}%`;
}
