// Top bar: status pill, Start/Stop/Restart, KPI strip, guardian dot.
import { $, h, setText, setAttr, setDisabled, setClass } from './dom.js';
import * as fmt from './format.js';
import { confirm, toast, toastError, busy, openDrawer } from './ui.js';
import { api } from './api.js';

const PILL = {
  stopped: 'Stopped',
  starting: 'Starting',
  mining: 'Mining',
  stopping: 'Stopping',
  faulted: 'Faulted',
  restart: 'Restart required',
};

let state = null;
let minerName = 'bzminer';   // s.miner.name: bzminer or SRBMiner

export function initTopbar(ctx) {
  $('#btn-start').addEventListener('click', () => start(ctx));
  $('#btn-stop').addEventListener('click', () => stop(ctx));
  $('#btn-restart').addEventListener('click', () => ctx.restartMiner());
  $('#btn-settings').addEventListener('click', () => openDrawer());
  $('#btn-gaming').addEventListener('click', () => toggleGaming(ctx));
  $('#btn-ai').addEventListener('click', () => toggleAI(ctx));
  $('#btn-chat').addEventListener('click', () => openChat());
  $('#chat-back').addEventListener('click', () => closeChat());
}

/** Show the chat inside the app. The iframe is loaded once and kept, so Back + Chat doesn't lose the conversation. */
function openChat() {
  const ai = state?.ai || {};
  if (ai.phase !== 'ready') return;
  const frame = $('#chat-frame');
  const url = chatUrl(ai);
  if (frame.dataset.src !== url) {
    frame.src = url;
    frame.dataset.src = url;
  }
  $('#chat-view').hidden = false;
  document.documentElement.classList.add('chat-open');
}

function closeChat() {
  $('#chat-view').hidden = true;
  document.documentElement.classList.remove('chat-open');
}

/** Chat link: Open WebUI on this PC, or through the Tailscale port when the app is opened from the phone. */
function chatUrl(ai) {
  const local = ['127.0.0.1', 'localhost'].includes(location.hostname);
  return local ? `http://localhost:${ai.webui_port || 3000}/` : `http://${location.hostname}:${ai.phone_port || 3080}/`;
}

/** AI mode: mining pauses, the local model loads onto both GPUs; back to mining by hand or after idle_min unused. */
async function toggleAI(ctx) {
  const ai = state?.ai || {};
  const on = !ai.active;
  const mining = ['mining', 'starting'].includes(state?.miner?.state);
  const body = on
    ? [h('p', null, mining ? 'Mining stops' : 'The miner stays off', ' and the AI model loads onto both GPUs (10–40 s).'),
       h('p', null, `After ${ai.idle_min || 30} min without a chat it unloads and `,
         mining ? 'mining starts again on its own.' : 'AI mode switches off.')]
    : [h('p', null, 'The model unloads from the GPUs', ai.resume_mining ? ' and mining starts again.' : '.')];
  const r = await confirm({
    title: on ? 'Switch to AI mode?' : (ai.resume_mining ? 'Back to mining?' : 'Turn AI mode off?'),
    body,
    buttons: [{ label: on ? 'AI mode on' : (ai.resume_mining ? 'Back to mining' : 'AI off'), value: true,
                kind: on ? 'primary' : 'amber' }],
  });
  if (!r) return;
  try {
    await busy($('#btn-ai'), () => api.ai(on));
    toast(on
      ? { kind: 'success', title: 'AI mode on', message: 'Loading the model — Chat opens when it says Ready' }
      : { kind: 'info', title: 'AI mode off', message: ai.resume_mining ? 'Mining restarts' : 'Model unloaded' });
    ctx.refresh();
  } catch (e) {
    toastError(e, 'AI mode failed');
  }
}

/** Gaming mode: the gaming card (5070) leaves mining and gets its Afterburner profile; the others keep mining. */
async function toggleGaming(ctx) {
  const gm = state?.gaming || {};
  const card = gm.label || 'RTX 5070';
  const others = (state?.gpus || []).filter((g) => g.enabled && g.pci !== gm.gpu).map((g) => g.label);
  const on = !gm.active;
  const body = on
    ? [h('p', null, h('b', null, card), ' stops mining', others.length ? [' — ', h('b', null, others.join(', ')), ' keeps going'] : '', '.'),
       h('p', null, `Then Afterburner profile ${gm.afterburner_profile || 1} is applied to it automatically` +
         (gm.afterburner_found === false ? ' — but MSIAfterburner.exe was not found, so apply it yourself.' : '.')),
       h('p', null, 'Miner restarts no longer touch it, so your overclock stays on while you play.')]
    : [h('p', null, h('b', null, card), ` goes back to mining. ${minerName} takes over its power limit, clocks and fan.`),
       h('p', null, 'Close your game first.')];
  const r = await confirm({
    title: on ? 'Switch to gaming mode?' : 'Back to mining?',
    body,
    buttons: [{ label: on ? 'Gaming mode on' : 'Back to mining', value: true, kind: on ? 'primary' : 'amber' }],
  });
  if (!r) return;
  try {
    await busy($('#btn-gaming'), () => api.gaming(on));
    toast(on
      ? { kind: 'success', title: 'Gaming mode on', message: `${card} is off mining; Afterburner profile in ~15 s` }
      : { kind: 'info', title: 'Back to mining', message: `${card} rejoins the miner` });
    ctx.refresh();
  } catch (e) {
    toastError(e, 'Gaming mode failed');
  }
}

async function start(ctx) {
  const enabled = (state?.gpus || []).filter((g) => g.enabled).map((g) => g.label);
  if (!enabled.length) {
    toast({ kind: 'warn', title: 'No GPU enabled', message: 'Enable at least one card before starting.' });
    return;
  }
  try {
    await busy($('#btn-start'), () => api.minerStart());
    toast({ kind: 'success', title: 'Starting miner', message: `${minerName} on ${enabled.join(', ')}` });
    ctx.refresh();
  } catch (e) {
    toastError(e, 'Start failed');
  }
}

async function stop(ctx) {
  const r = await confirm({
    title: 'Stop mining?',
    body: [h('p', null, `${minerName} exits cleanly and `, h('b', null, 'driver defaults are restored'), ' on every card. Earnings stop until you start it again.')],
    buttons: [{ label: 'Stop mining', value: true, kind: 'danger' }],
  });
  if (!r) return;
  try {
    await busy($('#btn-stop'), () => api.minerStop());
    toast({ kind: 'info', title: 'Stopping miner' });
    ctx.refresh();
  } catch (e) {
    toastError(e, 'Stop failed');
  }
}

/** Shared restart flow (also used by toasts and the restart banner). */
export async function restartMiner(ctx, { skipConfirm = false } = {}) {
  if (!skipConfirm) {
    const reasons = state?.miner?.restart_reasons || [];
    const body = [h('p', null, `Mining pauses for roughly 30–60 s while ${minerName} restarts with the saved settings.`)];
    if (reasons.length) body.push(h('ul', null, ...reasons.map((r) => h('li', null, r))));
    const r = await confirm({ title: 'Restart the miner?', body, buttons: [{ label: 'Restart', value: true, kind: 'amber' }] });
    if (!r) return false;
  }
  try {
    await busy($('#btn-restart'), () => api.minerRestart());
    toast({ kind: 'info', title: 'Restarting miner' });
    ctx.refresh();
    return true;
  } catch (e) {
    toastError(e, 'Restart failed');
    return false;
  }
}

export function updateTopbar(s) {
  state = s;
  const m = s.miner || {};
  minerName = m.name || 'bzminer';
  const sb = s.screen_boost || {};
  const boost = sb.active ? ` · screen off, mem ${sb.mem_lock_mhz} boost` : '';
  setText($('#miner-ver'), (m.version ? ` · ${m.version}` : ` · ${minerName}`) + boost, false);
  const st = m.state || 'stopped';
  const pillState = st === 'mining' && m.restart_required ? 'restart' : st;
  const pill = $('#miner-pill');
  setAttr(pill, 'data-state', pillState);
  setText($('#miner-pill-text'), PILL[pillState] || st, false);
  const lastExit = m.last_exit;
  pill.title = st === 'stopped' && lastExit ? `Last exit: ${lastExit.reason || 'code ' + lastExit.code} at ${fmt.clock(lastExit.ts)}` : (m.adopted ? `Adopted an already-running ${minerName}` : '');

  const running = st === 'mining' || st === 'starting';
  const transitioning = st === 'starting' || st === 'stopping';
  // a faulted miner can still own a live process tree (miner.running): Stop must stay available for it
  const hasProcess = running || (st === 'faulted' && !!m.running);
  setDisabled($('#btn-start'), running || transitioning);
  setDisabled($('#btn-stop'), !hasProcess || st === 'stopping');
  setDisabled($('#btn-restart'), !running || transitioning);
  setClass($('#btn-restart'), 'btn-amber', !!m.restart_required && running);
  const gm = s.gaming || {};
  setDisabled($('#btn-gaming'), transitioning || !gm.gpu);
  setClass($('#btn-gaming'), 'btn-gaming-on', !!gm.active);
  setText($('#btn-gaming-text'), gm.active ? 'Gaming on' : 'Gaming', false);
  const ai = s.ai || {};
  const aiBusy = ['starting', 'loading', 'stopping'].includes(ai.phase);
  setDisabled($('#btn-ai'), transitioning || ai.phase === 'stopping');
  setClass($('#btn-ai'), 'btn-amber', !!ai.active);
  setClass($('#actions'), 'ai-mode', !!ai.active);
  setText($('#btn-ai-text'), ai.active ? (ai.resume_mining ? 'Mine' : 'AI off') : 'AI', false);
  const chat = $('#btn-chat');
  chat.hidden = !ai.active;
  if (!ai.active && !$('#chat-view').hidden) closeChat();   // AI mode ended (idle / Mine): back to the dashboard
  setText($('#chat-status'), ai.active ? `${ai.idle_min || 30} min idle → mining` : '', false);
  setClass(chat, 'btn-disabled', aiBusy);
  chat.title = ai.phase === 'ready' ? 'Open the chat' : (ai.message || ai.phase || '');
  setText(chat.querySelector('.btn-text'), ai.phase === 'ready' ? 'Chat' : (ai.phase === 'error' ? 'AI error' : 'Loading'), false);

  const sum = s.summary || {};
  const hp = fmt.hashParts(fmt.isNum(sum.live_hashrate) ? sum.live_hashrate : sum.hashrate);  // live 60 s rate
  setText($('#kpi-hash'), hp.value);
  setText($('#kpi-hash-unit'), hp.unit, false);
  const e = s.earnings || {};
  setText($('#kpi-cad'), fmt.cad(e.cad_day));
  const x = s.external || {};
  setText($('#kpi-prl'), fmt.cad(x.prl_usd, 3).replace('$', 'US$'));
  const chg = $('#kpi-prl-chg');
  setText(chg, fmt.pctChange(x.prl_change_24h_pct), false);
  setClass(chg, 'up', (x.prl_change_24h_pct || 0) > 0);
  setClass(chg, 'down', (x.prl_change_24h_pct || 0) < 0);
  const pool = s.pool || {};
  setText($('#kpi-latency'), pool.connected ? fmt.ms(pool.latency_ms) : running ? 'offline' : fmt.DASH);
  setClass($('#kpi-pool-dot'), 'off', !pool.connected);
  setText($('#kpi-uptime'), running ? fmt.duration(m.uptime_s) : fmt.DASH);

  const g = s.guardian || {};
  const gk = $('#kpi-guardian');
  setAttr(gk, 'data-state', g.enabled ? (g.state || 'idle') : 'idle');
  setText($('#kpi-guardian-text'), g.enabled ? `Guardian · ${labelOf(g.state)}` : 'Guardian off', false);
  gk.title = g.last_action ? `Last action: ${g.last_action}` : 'Guardian';
}

function labelOf(st) {
  return { idle: 'idle', watching: 'watching', cooldown: 'cooldown', gave_up: 'gave up' }[st] || st || 'idle';
}
