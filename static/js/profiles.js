// Profiles: chips, diff preview, apply with confirm, save-as, delete.
import { $, h, clear, setText, show, setDisabled } from './dom.js';
import * as fmt from './format.js';
import { confirm, promptText, toast, toastError, busy } from './ui.js';
import { api } from './api.js';
import { fanStr } from './gpu-card.js';

const BUILTIN = new Set(['Quiet', 'Balanced', 'Max']);

let profiles = {};
let selected = null;
let state = null;
let ctxRef = null;
let lastKey = '';

export function initProfiles(ctx) {
  ctxRef = ctx;
  $('#profile-apply').addEventListener('click', applySelected);
  $('#profile-save-as').addEventListener('click', saveAs);
  $('#profile-chips').addEventListener('click', (e) => {
    const x = e.target.closest('.chip-x');
    if (x) { e.stopPropagation(); deleteProfile(x.dataset.name); return; }
    const chip = e.target.closest('.chip');
    if (!chip) return;
    select(chip.dataset.name);
  });
  $('#profile-table').addEventListener('click', (e) => {
    const row = e.target.closest('tr[data-name]');
    if (row) select(row.dataset.name);
  });
  loadProfiles();
}

export async function loadProfiles() {
  try {
    const res = await api.profiles();
    profiles = (res && res.profiles) || (res && typeof res === 'object' && !('ok' in res) ? res : {}) || {};
    lastKey = '';
    render();
  } catch (e) {
    console.warn('profiles load failed', e);
  }
}

export function updateProfiles(s) {
  state = s;
  render();
}

function currentGpuSettings() {
  const out = {};
  for (const g of state?.gpus || []) {
    const s = g.settings || {};
    out[g.pci] = {
      power_w: fmt.isNum(s.power_w) ? s.power_w : g.power_default_w,
      core_offset: s.core_offset ?? 0,
      mem_offset: s.mem_offset ?? 0,
      fan: s.fan ? { ...s.fan } : { mode: 'auto' },
    };
  }
  return out;
}

/** Returns [{ gpu, items:[{what, from, to, restart}] }] for a profile vs the live settings. */
export function profileDiff(prof) {
  const rows = [];
  for (const g of state?.gpus || []) {
    const p = prof[g.pci];
    if (!p) continue;
    const s = g.settings || {};
    const cur = { power_w: fmt.isNum(s.power_w) ? s.power_w : g.power_default_w, core_offset: s.core_offset ?? 0, mem_offset: s.mem_offset ?? 0, fan: s.fan || { mode: 'auto' } };
    const items = [];
    if ('power_w' in p && p.power_w !== cur.power_w) items.push({ what: 'power', from: fmt.watts(cur.power_w), to: fmt.watts(p.power_w) });
    if ('core_offset' in p && p.core_offset !== cur.core_offset) items.push({ what: 'core', from: `${fmt.signed(cur.core_offset)} MHz`, to: `${fmt.signed(p.core_offset)} MHz` });
    if ('mem_offset' in p && p.mem_offset !== cur.mem_offset) items.push({ what: 'mem', from: `${fmt.signed(cur.mem_offset)} MHz`, to: `${fmt.signed(p.mem_offset)} MHz` });
    if (p.fan) {
      const next = { ...cur.fan, ...p.fan };
      const a = fanStr(cur.fan);
      const b = fanStr(next);
      if (a !== b) items.push({ what: 'fan', from: a, to: b, restart: next.mode === 'target' || cur.fan.mode === 'target' });
    }
    if (items.length) rows.push({ gpu: g, items });
  }
  return rows;
}

function select(name) {
  selected = selected === name ? null : name;
  render();
}

function cellFor(p) {
  if (!p) return [h('span', { style: { color: 'var(--dim-2)' } }, 'unchanged')];
  const parts = [];
  if ('power_w' in p) parts.push(h('b', null, fmt.watts(p.power_w)));
  if ('core_offset' in p) parts.push([h('b', null, fmt.signed(p.core_offset)), ' MHz']);
  if ('mem_offset' in p && p.mem_offset) parts.push(['mem ', h('b', null, fmt.signed(p.mem_offset))]);
  if (p.fan) parts.push(['fan ', h('b', null, fanStr(p.fan))]);
  const out = [];
  parts.forEach((x, i) => { if (i) out.push(' · '); out.push(x); });
  return out;
}

function render() {
  if (!state) return;
  const names = Object.keys(profiles);
  const active = names.filter((n) => profileDiff(profiles[n]).length === 0 && Object.keys(profiles[n]).length);
  const gpus = (state.gpus || []).slice().sort((a, b) => (a.index ?? 0) - (b.index ?? 0));
  const key = JSON.stringify([names, active, selected, currentGpuSettings(), profiles, gpus.map((g) => g.label)]);
  if (key === lastKey) return;
  lastKey = key;

  const root = clear($('#profile-chips'));
  if (!names.length) root.appendChild(h('span.profile-empty', null, 'No profiles yet.'));
  for (const name of names) {
    const chip = h('button.chip', { type: 'button', dataset: { name }, title: active.includes(name) ? 'Matches the current settings' : '' }, name);
    if (selected === name) chip.classList.add('on');
    if (active.includes(name)) chip.classList.add('active');
    if (!BUILTIN.has(name)) chip.appendChild(h('span.chip-x', { dataset: { name }, title: `Delete ${name}`, role: 'button' }, '×'));
    root.appendChild(chip);
  }

  const wrap = clear($('#profile-table'));
  if (names.length && gpus.length) {
    const table = h('table.profile-table', null,
      h('thead', null, h('tr', null, h('th', null, 'Profile'), ...gpus.map((g) => h('th', null, g.label || g.pci)))),
      h('tbody', null, ...names.map((name) => {
        const tr = h('tr', { dataset: { name } }, h('td', null, name), ...gpus.map((g) => h('td', null, ...cellFor(profiles[name][g.pci]))));
        if (selected === name) tr.classList.add('on');
        if (active.includes(name)) tr.classList.add('active');
        return tr;
      })));
    wrap.appendChild(table);
  }

  const diffEl = $('#profile-diff');
  const actions = $('#profile-actions');
  if (!selected || !profiles[selected]) {
    show(diffEl, false);
    show(actions, false);
    return;
  }
  const rows = profileDiff(profiles[selected]);
  clear(diffEl);
  if (!rows.length) {
    diffEl.appendChild(h('span.profile-empty', null, `${selected} already matches the current settings.`));
  } else {
    for (const r of rows) diffEl.appendChild(diffRow(r));
  }
  show(diffEl, true);
  show(actions, true);
  setDisabled($('#profile-apply'), rows.length === 0);
  const needsRestart = rows.some((r) => r.items.some((i) => i.restart));
  const running = state.miner && (state.miner.state === 'mining' || state.miner.state === 'starting');
  setText($('#profile-status'), !rows.length ? '' : needsRestart && running ? 'includes a config-only change — restart needed' : running ? 'applies live' : 'applies at next start', false);
}

function diffRow(r) {
  const items = h('div.diff-items');
  for (const it of r.items) {
    items.appendChild(h('span', { class: it.restart ? 'needs-restart' : '' },
      `${it.what} `, h('span.from', null, it.from), h('span.arrow', null, '→'), h('span.to', null, it.to)));
  }
  return h('div.profile-diff-row', null, h('span.who', null, r.gpu.label || r.gpu.pci), items);
}

async function applySelected() {
  const name = selected;
  if (!name || !profiles[name]) return;
  const rows = profileDiff(profiles[name]);
  if (!rows.length) return;
  const running = state.miner && (state.miner.state === 'mining' || state.miner.state === 'starting');
  const needsRestart = rows.some((r) => r.items.some((i) => i.restart));
  const body = [h('p', null, 'This changes:')];
  const ul = h('ul');
  for (const r of rows) {
    ul.appendChild(h('li', null, h('b', null, r.gpu.label || r.gpu.pci), ': ',
      r.items.map((i) => `${i.what} ${i.from} → ${i.to}`).join(', ')));
  }
  body.push(ul);
  let restartCb = null;
  if (needsRestart && running) {
    restartCb = h('input', { type: 'checkbox', checked: true });
    body.push(h('label.check', { style: { marginTop: '8px' } }, restartCb, ' Restart the miner now (fan target curves are config-only)'));
  } else if (running) {
    body.push(h('p', null, 'Power, offsets and fan speed apply live — no restart.'));
  }
  const r = await confirm({ title: `Apply ${name}?`, body, buttons: [{ label: 'Apply', value: true, kind: 'primary' }] });
  if (!r) return;
  try {
    const res = await busy($('#profile-apply'), () => api.applyProfile(name, !!(restartCb && restartCb.checked)));
    if (res.restart_required && !(restartCb && restartCb.checked)) {
      toast({
        kind: 'warn', title: `${name} saved — restart required`, message: (res.restart_reasons || []).join('; '), timeout: 12000,
        action: { label: 'Restart', kind: 'amber', onClick: () => ctxRef.restartMiner() },
      });
    } else if (res.applied_live && res.applied_live.length) {
      toast({ kind: 'success', title: `${name} applied live`, message: `${res.applied_live.length} field${res.applied_live.length === 1 ? '' : 's'} changed` });
    } else {
      toast({ kind: 'info', title: `${name} saved`, message: running ? 'Restarting the miner…' : 'Applies at the next start' });
    }
    selected = null;
    lastKey = '';
    ctxRef.refresh();
  } catch (e) {
    toastError(e, 'Profile apply failed');
  }
}

async function saveAs() {
  const name = await promptText({
    title: 'Save current settings as a profile',
    label: 'Power limit, offsets and fan mode of every GPU are captured as they are saved right now.',
    placeholder: 'Profile name',
    validate: (v) => (BUILTIN.has(v) ? 'That name is a built-in profile.' : ''),
  });
  if (!name) return;
  if (BUILTIN.has(name)) { toast({ kind: 'warn', title: 'Built-in name', message: 'Choose another name.' }); return; }
  if (profiles[name]) {
    const r = await confirm({ title: `Overwrite ${name}?`, body: 'A profile with that name already exists.', buttons: [{ label: 'Overwrite', value: true, kind: 'danger' }] });
    if (!r) return;
  }
  try {
    const res = await api.saveProfile(name, currentGpuSettings());
    if (res && res.profiles) profiles = res.profiles; else await loadProfiles();
    selected = name;
    lastKey = '';
    render();
    toast({ kind: 'success', title: 'Profile saved', message: name });
  } catch (e) {
    toastError(e, 'Save failed');
  }
}

async function deleteProfile(name) {
  const r = await confirm({ title: `Delete profile ${name}?`, body: 'This cannot be undone.', buttons: [{ label: 'Delete', value: true, kind: 'danger' }] });
  if (!r) return;
  try {
    const res = await api.deleteProfile(name);
    if (res && res.profiles) profiles = res.profiles; else await loadProfiles();
    if (selected === name) selected = null;
    lastKey = '';
    render();
    toast({ kind: 'info', title: 'Profile deleted', message: name });
  } catch (e) {
    toastError(e, 'Delete failed');
  }
}
