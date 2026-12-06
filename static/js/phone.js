// Settings drawer → "Phone access": toggle, PIN, LAN URL + QR, widget URL, firewall status, sign-out.
// Talks to GET/POST /api/remote and POST /api/logout (SPEC-PHONE.md). The QR is drawn with the
// vendored qrcode-generator (static/vendor/qrcode.js, global `qrcode`).
import { $, h, clear, setText, show, setDisabled } from './dom.js';
import { toast, toastError, busy, confirm } from './ui.js';
import { api } from './api.js';

let remote = null;        // last /api/remote document
let unavailable = null;   // error message when the backend has no /api/remote yet
let togglePending = false;
let lastQrText = '';

const PIN_RE = /^\d{4,8}$/;

export function initPhoneAccess() {
  $('#pa-enabled').addEventListener('change', onToggle);
  const form = $('#pa-pin-form');
  form.addEventListener('input', refreshPinForm);
  form.addEventListener('submit', (e) => { e.preventDefault(); savePin(); });
  $('#pa-widget-copy').addEventListener('click', copyWidgetUrl);
  $('#pa-widget-regen').addEventListener('click', regenerateToken);
  $('#pa-logout').addEventListener('click', logout);
  $('#pa-url').addEventListener('click', (e) => {
    // the LAN URL is for the phone; on the desktop a click just copies it
    if (isLoopback()) { e.preventDefault(); copyText(e.currentTarget.textContent, 'Phone URL copied'); }
  });
  document.addEventListener('drawer:open', load);
  show($('#pa-logout'), !isLoopback());
  refreshPinForm();
}

function isLoopback() {
  const hn = location.hostname;
  return hn === '127.0.0.1' || hn === 'localhost' || hn === '::1' || hn === '[::1]';
}

/** True when this page was served by the phone (LAN) listener rather than the desktop's loopback listener. */
function onPhoneListener() {
  if (!isLoopback()) return true;
  const p = remote && portOf(remote.url);
  return !!p && p === location.port;   // a test listener bound to 127.0.0.1 still counts
}

export async function load() {
  try {
    remote = await api.remote();
    unavailable = null;
  } catch (e) {
    remote = null;
    unavailable = e.status === 404
      ? 'This server does not have phone access yet — restart Mining Control after updating to enable it.'
      : `Could not read the phone access status: ${e.message}`;
  }
  render();
}

function render() {
  const cb = $('#pa-enabled');
  const un = $('#pa-unavailable');
  if (!remote) {
    show(un, !!unavailable);
    setText(un, unavailable || '', false);
    cb.disabled = true;
    if (!togglePending) cb.checked = false;
    show($('#pa-nopin'), false);
    show($('#pa-url-block'), false);
    show($('#pa-widget-block'), false);
    setBadge('#pa-badge-pin', 'PIN —', '');
    setBadge('#pa-badge-listen', 'listener —', '');
    setBadge('#pa-badge-fw', 'firewall rule —', '');
    setText($('#pa-pin-title'), 'Set PIN', false);
    setDisabled($('#pa-pin-save'), true);
    return;
  }
  show(un, false);
  // on the phone itself the settings are read-only (the backend refuses POST /api/remote there)
  const phone = onPhoneListener();
  cb.disabled = phone;
  show($('#pa-logout'), phone);
  show($('#pa-readonly'), phone);
  show($('#pa-pin-form'), !phone);
  setDisabled($('#pa-widget-regen'), phone);
  if (!togglePending && cb.checked !== !!remote.enabled) cb.checked = !!remote.enabled;
  const pinSet = !!remote.pin_set;
  show($('#pa-nopin'), !!remote.enabled && !pinSet);
  setBadge('#pa-badge-pin', pinSet ? 'PIN set' : 'no PIN', pinSet ? 'badge-ok' : 'badge-warn');
  setBadge('#pa-badge-listen', remote.listening ? `listening on :${portOf(remote.url) || remote.port || '?'}` : 'not listening',
    remote.listening ? 'badge-ok' : '');
  setBadge('#pa-badge-fw', remote.firewall_rule ? 'firewall rule present' : 'firewall rule missing',
    remote.firewall_rule ? 'badge-ok' : (remote.enabled ? 'badge-warn' : ''));
  setText($('#pa-pin-title'), pinSet ? 'Change PIN' : 'Set PIN', false);

  const url = remote.url || '';
  const showUrl = !!remote.enabled && !!url;
  show($('#pa-url-block'), showUrl);
  if (showUrl) {
    const a = $('#pa-url');
    setText(a, url, false);
    a.href = url;
    drawQr(url);
  }
  const wurl = remote.widget_url || '';
  show($('#pa-widget-block'), !!remote.enabled && !!wurl);
  const wi = $('#pa-widget-url');
  if (wi.value !== wurl) wi.value = wurl;
  refreshPinForm();
}

function portOf(url) {
  try { return new URL(url).port; } catch { return ''; }
}

function setBadge(sel, text, cls) {
  const el = $(sel);
  setText(el, text, false);
  el.className = `badge ${cls || ''}`.trim();
}

// ------------------------------------------------------------------ QR
function drawQr(text) {
  const root = $('#pa-qr');
  if (text === lastQrText && root.firstChild) return;
  lastQrText = text;
  clear(root);
  const lib = window.qrcode;
  if (typeof lib !== 'function') {
    root.appendChild(h('span.muted', null, 'QR library not loaded'));
    return;
  }
  try {
    const qr = lib(0, 'M');
    qr.addData(text);
    qr.make();
    const n = qr.getModuleCount();
    const margin = 2;
    const size = n + margin * 2;
    let d = '';
    for (let r = 0; r < n; r++) {
      for (let c = 0; c < n; c++) {
        if (qr.isDark(r, c)) d += `M${c + margin} ${r + margin}h1v1h-1z`;
      }
    }
    const NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', `0 0 ${size} ${size}`);
    svg.setAttribute('shape-rendering', 'crispEdges');
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', `QR code for ${text}`);
    const bg = document.createElementNS(NS, 'rect');
    bg.setAttribute('width', String(size));
    bg.setAttribute('height', String(size));
    bg.setAttribute('fill', '#ffffff');
    const path = document.createElementNS(NS, 'path');
    path.setAttribute('d', d);
    path.setAttribute('fill', '#0b0e14');
    svg.appendChild(bg);
    svg.appendChild(path);
    root.appendChild(svg);
  } catch (e) {
    root.appendChild(h('span.muted', null, `QR failed: ${e.message}`));
  }
}

// ------------------------------------------------------------------ toggle
async function onToggle(e) {
  const want = e.target.checked;
  if (togglePending) return;
  if (want && remote && !remote.pin_set) {
    e.target.checked = false;
    toast({ kind: 'warn', title: 'Set a PIN first', message: 'Phones need a PIN to log in. Set one below, then turn phone access on.' });
    $('#pa-pin1').focus();
    return;
  }
  togglePending = true;
  try {
    const res = await api.setRemote({ enabled: want });
    if (res && typeof res.enabled === 'boolean') remote = { ...remote, ...res };
    toast({
      kind: want ? 'success' : 'info',
      title: want ? 'Phone access on' : 'Phone access off',
      message: want ? 'Listening on the LAN; the Windows Firewall rule was added.' : 'Listener stopped and the firewall rule removed.',
    });
    await load();
  } catch (err) {
    e.target.checked = !want;
    toastError(err, want ? 'Could not enable phone access' : 'Could not disable phone access');
  } finally {
    togglePending = false;
  }
}

// ------------------------------------------------------------------ PIN
function pinValues() {
  return [$('#pa-pin1').value.trim(), $('#pa-pin2').value.trim()];
}

function refreshPinForm() {
  const [a, b] = pinValues();
  const status = $('#pa-pin-status');
  let msg = '';
  let ok = false;
  if (!a && !b) msg = '';
  else if (!PIN_RE.test(a)) msg = a.length < 4 ? 'at least 4 digits' : /^\d+$/.test(a) ? 'at most 8 digits' : 'digits only';
  else if (a !== b) msg = b ? 'PINs do not match' : 'repeat the PIN';
  else ok = true;
  setText(status, msg, false);
  status.style.color = msg ? 'var(--amber)' : '';
  setDisabled($('#pa-pin-save'), !ok || !remote);
}

async function savePin() {
  const [a, b] = pinValues();
  if (!PIN_RE.test(a) || a !== b || !remote) return;
  try {
    const res = await busy($('#pa-pin-save'), () => api.setRemote({ pin: a }));
    $('#pa-pin1').value = '';
    $('#pa-pin2').value = '';
    if (res && typeof res.pin_set === 'boolean') remote = { ...remote, ...res };
    else remote = { ...remote, pin_set: true };
    toast({ kind: 'success', title: 'PIN saved', message: remote.enabled ? 'Phones log in with the new PIN from now on.' : 'Now turn phone access on.' });
    await load();
  } catch (e) {
    toastError(e, 'Could not save the PIN');
  }
}

// ------------------------------------------------------------------ widget token
async function copyWidgetUrl() {
  const v = $('#pa-widget-url').value;
  if (!v) return;
  await copyText(v, 'Widget URL copied');
}

async function copyText(text, title) {
  let ok = false;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      ok = true;
    }
  } catch { ok = false; }
  if (!ok) {
    // http on the LAN is not a secure context: fall back to a selection + execCommand
    const ta = h('textarea', { value: text, readonly: true, style: { position: 'fixed', top: '0', left: '0', opacity: '0', height: '1px' } });
    document.body.appendChild(ta);
    ta.select();
    try { ok = document.execCommand('copy'); } catch { ok = false; }
    ta.remove();
  }
  if (ok) toast({ kind: 'success', title, timeout: 2500 });
  else {
    const inp = $('#pa-widget-url');
    inp.focus();
    inp.select();
    toast({ kind: 'warn', title: 'Copy blocked by the browser', message: 'The URL is selected — long-press / Ctrl+C to copy it.' });
  }
}

async function regenerateToken() {
  const r = await confirm({
    title: 'Regenerate the widget token?',
    body: [h('p', null, 'The widget URL changes. Any KWGT widget (or bookmark) that uses the current URL ', h('b', null, 'stops updating'), ' until you paste the new one.')],
    buttons: [{ label: 'Regenerate', value: true, kind: 'danger' }],
  });
  if (!r) return;
  try {
    const res = await busy($('#pa-widget-regen'), () => api.setRemote({ regenerate_widget_token: true }));
    if (res && res.widget_url) remote = { ...remote, ...res };
    toast({ kind: 'success', title: 'Widget token regenerated', message: 'Copy the new URL into the widget.' });
    await load();
  } catch (e) {
    toastError(e, 'Could not regenerate the token');
  }
}

// ------------------------------------------------------------------ sign out (phone listener only)
async function logout() {
  try {
    await busy($('#pa-logout'), () => api.logout());
  } catch (e) {
    // a 401 here just means the session was already gone
    if (e.status !== 401) { toastError(e, 'Sign out failed'); return; }
  }
  location.replace('/login');
}
