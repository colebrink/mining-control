// Payouts (actual PRL paid by the pool) and the Pearl FP8 fork watcher tiles.
import { $, setText, setAttr, show, clear, h, append } from './dom.js';
import * as fmt from './format.js';

export function updateExtras(s) {
  updatePayouts(s.payouts);
  updateFork(s.fork);
}

function updatePayouts(p) {
  if (!p) return;
  setText($('#p-today'), fmt.num(p.today_prl, 2));
  const withCad = (prl, cad) => (fmt.isNum(cad) ? `${fmt.prl(prl, 2)} (${fmt.cad(cad)})` : fmt.prl(prl, 2));
  setText($('#p-7d'), withCad(p.d7_prl, p.d7_cad), false);
  setText($('#p-30d'), withCad(p.d30_prl, p.d30_cad), false);
  setText($('#p-life'), fmt.num(p.lifetime_prl, 2), false);
  setText($('#p-held'), fmt.isNum(p.held_cad) ? fmt.cad(p.held_cad, 0) : fmt.DASH, false);

  const bars = $('#p-bars');
  const days = p.days || [];
  const max = Math.max(0.0001, ...days.map((d) => d.prl));
  clear(bars);
  append(bars, days.map((d, i) => {
    const bar = h('i', { title: `${d.day}: ${fmt.prl(d.prl, 2)}` });
    bar.style.height = `${Math.max(4, (d.prl / max) * 100)}%`;
    if (i === days.length - 1) bar.classList.add('today');
    return bar;
  }));

  const badge = $('#p-vs-est');
  if (fmt.isNum(p.actual_vs_est)) {
    show(badge, true);
    setText(badge, `${fmt.num(p.actual_vs_est * 100, 0)} % of estimate`, false);
    badge.className = `badge ${p.actual_vs_est < 0.85 ? 'badge-warn' : ''}`;
    badge.title = 'Last 7 days of real payouts vs the current estimate (payouts lag about a day)';
  } else show(badge, false);

  let note = p.count ? `${fmt.num(p.count)} payouts since ${new Date(p.first_ts * 1000).toLocaleDateString()}` : 'loading payout history…';
  if (fmt.isNum(p.pending_prl)) note += ` · ${fmt.prl(p.pending_prl, 2)} PRL pending`;
  if (p.error) note += ` · sync error: ${p.error}`;
  setText($('#p-note'), note, false);
}

function updateFork(f) {
  if (!f) return;
  const tile = $('#tile-fork');
  setAttr(tile, 'data-status', f.status);
  const badge = $('#f-badge');
  const label = { quiet: 'no fork scheduled', merged: 'PR MERGED', scheduled: 'FORK SCHEDULED', unknown: 'checking' }[f.status] || f.status;
  setText(badge, label, false);
  badge.className = `badge ${f.status === 'merged' || f.status === 'scheduled' ? 'badge-warn' : ''}`;

  let big = 'Not merged yet';
  let note = 'Past forks went live within ~1 day of the PR merging. You will see it here first.';
  if (f.status === 'merged') {
    big = 'Merged – fork likely within a day';
    note = 'Watch for a new node release. Update the miner; the 3060 likely stops earning on Pearl after the fork.';
  } else if (f.status === 'scheduled') {
    big = `Block ${fmt.num(f.fork_height)}`;
    if (fmt.isNum(f.eta_ts)) big += ` · ${new Date(f.eta_ts * 1000).toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' })}`;
    note = fmt.isNum(f.blocks_left) ? `${fmt.num(f.blocks_left)} blocks to go. Have the miner updated before then.` : note;
  } else if (f.status === 'unknown') {
    big = 'Checking…';
  }
  setText($('#f-big'), big, false);
  const pr = f.pr || {};
  setText($('#f-pr'), pr.merged ? 'merged' : (pr.state || fmt.DASH), false);
  setText($('#f-pr-upd'), pr.updated_at ? fmt.ago(Date.parse(pr.updated_at) / 1000) : fmt.DASH, false);
  const rel = f.release || {};
  setText($('#f-rel'), rel.tag ? `${rel.tag}${rel.mentions_fp8 ? ' (mentions FP8!)' : ''}` : fmt.DASH, false);
  if (f.error) note += ` · last check failed: ${f.error}`;
  if (fmt.isNum(f.checked)) note += ` · checked ${fmt.ago(f.checked)}`;
  setText($('#f-note'), note, false);
}
