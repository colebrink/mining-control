// Phone / desktop layout switch. CSS handles most of it; this module moves the few nodes that
// have to live somewhere else on a phone:
//   - .kpi-hash (total hashrate) into the sticky top bar,
//   - the remaining .kpis strip into the main column (non-sticky),
//   - .actions (Start / Stop / Restart) into the fixed bottom bar (#phone-bar), within thumb reach.
// PHONE_QUERY must match the phone media query in styles.css.
import { $ } from './dom.js';

export const PHONE_QUERY = '(max-width: 700px)';
const mq = window.matchMedia(PHONE_QUERY);

export function isPhone() {
  return mq.matches;
}

/** Subscribe to phone/desktop changes. Returns an unsubscribe function. */
export function onLayoutChange(fn) {
  const handler = () => fn(mq.matches);
  mq.addEventListener('change', handler);
  return () => mq.removeEventListener('change', handler);
}

function applyLayout(phone) {
  const topbar = $('#topbar');
  const kpis = $('.kpis');
  const kpiHash = $('.kpi-hash');
  const actions = $('#actions');
  const tools = $('#tools');
  const bar = $('#phone-bar');
  const main = $('.main');
  if (!topbar || !kpis || !kpiHash || !actions || !bar || !main) return;
  document.documentElement.classList.toggle('phone', phone);
  if (phone) {
    if (kpiHash.parentElement !== topbar) topbar.insertBefore(kpiHash, tools);
    if (kpis.parentElement !== main) main.prepend(kpis);
    if (actions.parentElement !== bar) bar.appendChild(actions);
    bar.hidden = false;
  } else {
    if (kpiHash.parentElement !== kpis) kpis.insertBefore(kpiHash, kpis.firstElementChild);
    if (kpis.parentElement !== topbar) topbar.insertBefore(kpis, tools);
    if (actions.parentElement !== topbar) topbar.insertBefore(actions, tools);
    bar.hidden = true;
  }
}

export function initLayout() {
  applyLayout(mq.matches);
  mq.addEventListener('change', () => applyLayout(mq.matches));
}
