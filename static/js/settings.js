// Settings drawer: wallet, worker, pool, safety, autostart, scheduled task, console.
import { $, setText, setDisabled } from './dom.js';
import { toast, toastError, busy, closeDrawer } from './ui.js';
import { api } from './api.js';

let saved = null;         // flat snapshot of the fields we edit
let autostartInstalled = null;
let taskPending = false;
let ctxRef = null;

const FIELDS = ['wallet', 'worker', 'pool_url', 'max_temp_c', 'autostart_mining', 'show_miner_console'];

export function initSettings(ctx) {
  ctxRef = ctx;
  const form = $('#settings-form');
  form.addEventListener('input', refreshDirty);
  form.addEventListener('submit', (e) => { e.preventDefault(); save(); });
  $('#settings-save').addEventListener('click', save);
  $('#settings-revert').addEventListener('click', () => { fill(saved); refreshDirty(); });
  $('#s-autostart-task').addEventListener('change', onTaskToggle);
  document.addEventListener('drawer:open', load);
}

function flat(s) {
  return {
    wallet: s.wallet || '',
    worker: s.worker || '',
    pool_url: (s.pool && s.pool.url) || '',
    max_temp_c: s.safety ? Number(s.safety.max_temp_c) : 85,
    autostart_mining: !!s.autostart_mining,
    show_miner_console: !!s.show_miner_console,
  };
}

export function applySettings(s) {
  if (!s) return;
  const f = flat(s);
  const changed = JSON.stringify(f) !== JSON.stringify(saved);
  const wasDirty = isDirty();
  saved = f;
  if (!wasDirty && changed) fill(f);
  refreshDirty();
}

async function load() {
  setText($('#settings-status'), 'loading…', false);
  try {
    const [s, a] = await Promise.all([api.settings(), api.autostart().catch(() => null)]);
    applySettings(s && s.settings ? s.settings : s);
    if (a && typeof a.installed === 'boolean') {
      autostartInstalled = a.installed;
      $('#s-autostart-task').checked = a.installed;
      $('#s-autostart-task').disabled = false;
    } else {
      $('#s-autostart-task').disabled = true;
    }
    setText($('#settings-status'), '', false);
  } catch (e) {
    setText($('#settings-status'), `could not load: ${e.message}`, false);
  }
}

function fill(f) {
  if (!f) return;
  const form = $('#settings-form');
  form.elements.wallet.value = f.wallet;
  form.elements.worker.value = f.worker;
  form.elements.pool_url.value = f.pool_url;
  form.elements.max_temp_c.value = String(f.max_temp_c);
  form.elements.autostart_mining.checked = f.autostart_mining;
  form.elements.show_miner_console.checked = f.show_miner_console;
}

function read() {
  const form = $('#settings-form');
  return {
    wallet: form.elements.wallet.value.trim(),
    worker: form.elements.worker.value.trim(),
    pool_url: form.elements.pool_url.value.trim(),
    max_temp_c: Number(form.elements.max_temp_c.value),
    autostart_mining: form.elements.autostart_mining.checked,
    show_miner_console: form.elements.show_miner_console.checked,
  };
}

function isDirty() {
  if (!saved) return false;
  const cur = read();
  return FIELDS.some((k) => cur[k] !== saved[k]);
}

function refreshDirty() {
  const d = isDirty();
  setDisabled($('#settings-save'), !d);
  $('#settings-revert').hidden = !d;
}

async function save() {
  if (!saved) return;
  const cur = read();
  const patch = {};
  if (cur.wallet !== saved.wallet) patch.wallet = cur.wallet;
  if (cur.worker !== saved.worker) patch.worker = cur.worker;
  if (cur.pool_url !== saved.pool_url) patch.pool = { url: cur.pool_url };
  if (cur.max_temp_c !== saved.max_temp_c) patch.safety = { max_temp_c: cur.max_temp_c };
  if (cur.autostart_mining !== saved.autostart_mining) patch.autostart_mining = cur.autostart_mining;
  if (cur.show_miner_console !== saved.show_miner_console) patch.show_miner_console = cur.show_miner_console;
  if (!Object.keys(patch).length) return;
  if (patch.wallet !== undefined && !/^prl1[0-9a-z]{20,}$/i.test(patch.wallet)) {
    toast({ kind: 'warn', title: 'Wallet looks wrong', message: 'Pearl addresses start with prl1.' });
    return;
  }
  try {
    const res = await busy($('#settings-save'), () => api.saveSettings(patch));
    saved = cur;
    refreshDirty();
    if (res && res.restart_required) {
      toast({
        kind: 'warn', title: 'Settings saved — restart required', timeout: 12000,
        message: (res.restart_reasons || []).join('; ') || 'Changes apply after a miner restart.',
        action: { label: 'Restart', kind: 'amber', onClick: () => ctxRef.restartMiner() },
      });
    } else {
      toast({ kind: 'success', title: 'Settings saved' });
    }
    ctxRef.refresh();
    ctxRef.reloadSettings();
    closeDrawer();
  } catch (e) {
    toastError(e, 'Save failed');
  }
}

async function onTaskToggle(e) {
  const want = e.target.checked;
  if (taskPending) return;
  taskPending = true;
  try {
    const res = await api.setAutostart(want);
    autostartInstalled = typeof res.installed === 'boolean' ? res.installed : want;
    e.target.checked = autostartInstalled;
    toast({ kind: 'success', title: autostartInstalled ? 'Starts with Windows' : 'Removed from Windows startup', message: 'Scheduled task "Pearl Mining Control"' });
  } catch (err) {
    e.target.checked = !want;
    toastError(err, 'Could not change the scheduled task');
  } finally {
    taskPending = false;
  }
}
