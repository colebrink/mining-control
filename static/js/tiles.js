// The four stat tiles under the top bar.
import { $, setText, show } from './dom.js';
import * as fmt from './format.js';
import { Sparkline, COLORS } from './charts.js';

let spark = null;

export function initTiles() {
  spark = new Sparkline($('#t-hash-spark'), { color: COLORS.accent, min: 0 });
}

export function setTilesHistory(h1) {
  if (spark && h1 && h1.t) spark.set(h1.t, h1.total_hashrate || []);
}

export function updateTiles(s) {
  const sum = s.summary || {};
  const x = s.external || {};
  const acct = x.account || {};
  const e = s.earnings || {};
  const running = s.miner && (s.miner.state === 'mining' || s.miner.state === 'starting');

  // hashrate
  const hp = fmt.hashParts(fmt.isNum(sum.live_hashrate) ? sum.live_hashrate : sum.hashrate);  // live 60 s rate
  setText($('#t-hash'), hp.value);
  setText($('#t-hash-unit'), hp.unit, false);
  setText($('#t-hash-avg'), fmt.hash(sum.avg_hashrate));
  setText($('#t-hash-pool24'), fmt.ths(acct.hashrate_24h_ths));
  setText($('#t-acc'), fmt.num(sum.accepted));
  setText($('#t-rej'), fmt.num(sum.rejected));
  setText($('#t-stale'), fmt.num(sum.stale));
  const badge = $('#tile-hash-badge');
  if (running && fmt.isNum(acct.hashrate_1h_ths) && fmt.isNum(sum.avg_hashrate) && sum.avg_hashrate > 0) {
    const ratio = (acct.hashrate_1h_ths * 1e12) / sum.avg_hashrate;
    show(badge, true);
    setText(badge, `pool 1 h ${fmt.ths(acct.hashrate_1h_ths)}`, false);
    badge.className = `badge ${ratio < 0.85 ? 'badge-warn' : ''}`;
    badge.title = `${fmt.num(ratio * 100, 0)} % of the rig's reported average`;
  } else show(badge, false);

  // power & efficiency
  setText($('#t-power'), fmt.num(sum.power_w, 0));
  setText($('#t-eff'), fmt.isNum(sum.efficiency_hpw) ? fmt.num(sum.efficiency_hpw / 1e12, 3) : fmt.DASH);
  const gpus = s.gpus || [];
  const limit = gpus.filter((g) => g.enabled).reduce((a, g) => a + (g.power_limit_w || 0), 0);
  setText($('#t-power-limit'), fmt.watts(limit));
  setText($('#t-power-split'), gpus.map((g) => `${g.label} ${fmt.num(g.power_w, 0)} W`).join(' · ') || fmt.DASH);
  const bar = $('#t-power-bar');
  const frac = limit > 0 ? Math.min(1, (sum.power_w || 0) / limit) : 0;
  const w = `${(frac * 100).toFixed(1)}%`;
  if (bar.style.width !== w) bar.style.width = w;

  // earnings
  setText($('#t-cad-day'), fmt.cad(e.cad_day));
  setText($('#t-cad-month'), fmt.cad(e.cad_month, 0));
  setText($('#t-cad-year'), fmt.cad(e.cad_year, 0));
  setText($('#t-prl-day'), fmt.num(e.prl_day, 2));
  setText($('#t-prl-price'), fmt.isNum(x.prl_cad) ? `${fmt.cad(x.prl_cad, 3)} CAD` : fmt.DASH);
  setText($('#t-earn-basis'), fmt.isNum(e.basis_ths)
    ? `basis ${fmt.ths(e.basis_ths)} · 10 min avg, net dev fee · US$${fmt.num(x.rev_per_ths_day_usd, 4)} per TH/s/day`
    : 'basis —', false);
  $('#t-earn-basis').title = fmt.isNum(x.btc_usd) ? `BTC US$${fmt.num(x.btc_usd, 0)} · USD/CAD ${fmt.num(x.usd_cad, 3)} · network ${fmt.num(x.network_ths / 1e6, 1)} EH/s` : '';
  show($('#t-earn-stale'), !!x.stale);

  // pool account
  setText($('#t-balance'), fmt.num(acct.balance_prl, 3));
  const pay = (acct.payments || [])[0];
  setText($('#t-last-pay'), pay ? `${fmt.ago(pay.ts)} · ${fmt.num(pay.prl, 3)} PRL` : fmt.DASH);
  setText($('#t-sh-good'), fmt.num(acct.shares_good));
  setText($('#t-sh-stale'), fmt.num(acct.shares_stale));
  setText($('#t-sh-bad'), fmt.num(acct.shares_invalid));
  setText($('#t-paid-24'), fmt.num(acct.paid_24h_prl, 3));
  setText($('#t-paid-7d'), fmt.num(acct.paid_7d_prl, 3));
  setText($('#t-paid-total'), fmt.num(acct.paid_prl, 2));
  const upd = $('#t-acct-updated');
  if (fmt.isNum(acct.updated)) {
    setText(upd, `updated ${fmt.ago(acct.updated)}`, false);
    upd.className = `badge ${Date.now() / 1000 - acct.updated > 1800 ? 'badge-warn' : ''}`;
    upd.title = `last share ${fmt.ago(acct.last_share)}`;
    show(upd, true);
  } else {
    setText(upd, 'no account data', false);
    upd.className = 'badge badge-warn';
    show(upd, true);
  }
}
