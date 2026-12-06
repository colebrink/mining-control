// Backend API client. GET never mutates; every POST carries X-Control: 1 (spec).

export class ApiError extends Error {
  constructor(message, status, body) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
  }
}

let redirecting = false;

/** On the phone listener an expired/missing session answers 401 — send the phone to the login page. */
function onUnauthorized() {
  if (redirecting || location.pathname.startsWith('/login')) return;
  redirecting = true;
  const next = location.pathname + location.search;
  location.replace(`/login${next && next !== '/' ? `?next=${encodeURIComponent(next)}` : ''}`);
}

async function parse(res) {
  const text = await res.text();
  let body = null;
  try { body = text ? JSON.parse(text) : null; } catch { body = null; }
  if (res.status === 401) onUnauthorized();
  if (!res.ok || (body && body.ok === false)) {
    const msg = (body && body.error) || `${res.status} ${res.statusText || 'request failed'}`;
    throw new ApiError(msg, res.status, body);
  }
  return body;
}

export async function get(path, { timeout = 8000 } = {}) {
  const ctl = new AbortController();
  const t = setTimeout(() => ctl.abort(), timeout);
  try {
    const res = await fetch(path, { signal: ctl.signal, cache: 'no-store', headers: { Accept: 'application/json' } });
    return await parse(res);
  } catch (e) {
    if (e.name === 'AbortError') throw new ApiError('timeout', 0, null);
    if (e instanceof ApiError) throw e;
    throw new ApiError(e.message || 'network error', 0, null);
  } finally {
    clearTimeout(t);
  }
}

export async function post(path, body = {}, { timeout = 30000 } = {}) {
  const ctl = new AbortController();
  const t = setTimeout(() => ctl.abort(), timeout);
  try {
    const res = await fetch(path, {
      method: 'POST',
      signal: ctl.signal,
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json', 'X-Control': '1' },
      body: JSON.stringify(body),
    });
    return await parse(res);
  } catch (e) {
    if (e.name === 'AbortError') throw new ApiError('timeout', 0, null);
    if (e instanceof ApiError) throw e;
    throw new ApiError(e.message || 'network error', 0, null);
  } finally {
    clearTimeout(t);
  }
}

function pciPath(pci) {
  const s = String(pci || '');
  if (!/^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}$/i.test(s)) throw new ApiError(`bad PCI id ${s}`, 0, null);
  return s;
}

export const api = {
  get,
  post,
  state: () => get('/api/state'),
  history: (range) => get(`/api/history?range=${encodeURIComponent(range)}`, { timeout: 15000 }),
  // the backend may fetch CoinGecko on demand (10 s timeout) before answering
  price: (days) => get(`/api/price?days=${encodeURIComponent(days)}`, { timeout: 15000 }),
  difficulty: (days) => get(`/api/difficulty?days=${encodeURIComponent(days)}`, { timeout: 15000 }),
  events: (limit = 200) => get(`/api/events?limit=${limit}`),
  log: (lines = 300) => get(`/api/log?lines=${lines}`),
  settings: () => get('/api/settings'),
  saveSettings: (patch) => post('/api/settings', patch),
  profiles: () => get('/api/profiles'),
  saveProfile: (name, gpus) => post('/api/profiles', { name, gpus }),
  deleteProfile: (name) => post('/api/profiles/delete', { name }),
  applyProfile: (name, restart = false) => post('/api/profiles/apply', { name, restart }),
  minerStart: () => post('/api/miner/start'),
  minerStop: () => post('/api/miner/stop'),
  minerRestart: () => post('/api/miner/restart'),
  gaming: (active) => post('/api/gaming', { active }, { timeout: 60000 }),
  ai: (active) => post('/api/ai', { active }, { timeout: 60000 }),
  // PCI ids are "hhhh:hh:hh"; a colon is legal in a path, so send it literally
  // (the backend matches the raw path).
  gpu: (pci, body) => post(`/api/gpu/${pciPath(pci)}`, body),
  gpuReset: (pci) => post(`/api/gpu/${pciPath(pci)}/reset`),
  guardian: (enabled) => post('/api/guardian', { enabled }),
  autostart: () => get('/api/autostart'),
  setAutostart: (enabled) => post('/api/autostart', { enabled }),
  // phone access (SPEC-PHONE.md)
  remote: () => get('/api/remote'),
  setRemote: (body) => post('/api/remote', body),
  login: (pin) => post('/api/login', { pin }),
  logout: () => post('/api/logout'),
};
