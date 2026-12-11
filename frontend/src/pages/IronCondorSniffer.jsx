import React, { useCallback, useEffect, useRef, useState } from 'react';
import { ShieldCheck, RefreshCw, Activity, CalendarDays, Pause, Play, ChevronDown, AlertTriangle, Radio } from 'lucide-react';
import { API_BASE } from '../services/api';

const BASE = `${API_BASE}/iron-condor`;
const SLEEVE_KEYS = ['INTRADAY_0DTE_EXPIRY', 'MULTIDAY_THETA_HOLD'];
const SLEEVE_LABELS = {
  INTRADAY_0DTE_EXPIRY: '0-DTE Expiry Intraday',
  MULTIDAY_THETA_HOLD: 'Multi-Day Theta Hold',
  LEGACY_V1: 'Legacy V1',
};

const number = (v, digits = 2) => typeof v === 'number' && Number.isFinite(v)
  ? v.toLocaleString('en-IN', { maximumFractionDigits: digits }) : 'Unavailable';
const pts = (v, digits = 1) => typeof v === 'number' && Number.isFinite(v)
  ? `${number(v, digits)} pts` : 'Unavailable';
const pct = (v, digits = 2) => typeof v === 'number' && Number.isFinite(v)
  ? `${v >= 0 ? '+' : ''}${number(v, digits)}%` : 'Unavailable';
const ms = (v) => typeof v === 'number' && Number.isFinite(v)
  ? `${number(v, 0)} ms` : 'Unavailable';
const money = (v) => typeof v === 'number' && Number.isFinite(v) ? `₹${number(v)}` : 'Unavailable';
const text = (v) => v ? String(v).replaceAll('_', ' ') : 'Waiting for first cycle';
const time = (v) => v ? new Date(v).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', hour12: false }) : 'Not yet observed';

function Metric({ label, value, detail }) {
  return <div className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
    <div className="text-xs font-semibold uppercase tracking-wider text-slate-500">{label}</div>
    <div className="mt-2 text-2xl font-black tracking-tight text-slate-900">{value}</div>
    <div className="mt-1 text-xs leading-5 text-slate-500">{detail}</div>
  </div>;
}

function LegTable({ legs = [] }) {
  return <div className="overflow-x-auto"><table className="w-full text-left text-sm">
    <thead className="bg-slate-50 text-xs uppercase text-slate-500"><tr>
      {['Leg', 'Expiry', 'Strike', 'Quantity', 'Entry fill'].map((v) => <th key={v} className="px-4 py-3">{v}</th>)}
    </tr></thead><tbody>{legs.map((l) => <tr key={`${l.instrument_key}_${l.qty}`} className="border-t border-slate-100">
      <td className="px-4 py-3"><span className={l.qty > 0 ? 'font-semibold text-emerald-700' : 'font-semibold text-amber-700'}>{l.qty > 0 ? 'BUY' : 'SELL'}</span> {l.option_type}</td>
      <td className="px-4 py-3">{l.expiry}</td><td className="px-4 py-3 font-mono">{number(l.strike, 0)}</td>
      <td className="px-4 py-3">{l.qty}</td><td className="px-4 py-3">{money(l.entry_price)}</td>
    </tr>)}</tbody></table></div>;
}

function CandidateCard({ title, cand }) {
  const risk = cand?.accounting_preview?.risk;
  return <section className="overflow-hidden rounded-2xl border border-slate-200 bg-white">
    <div className="flex flex-wrap items-center justify-between gap-3 p-5">
      <h2 className="font-black text-slate-900">{title}</h2>
      {cand && <span className="rounded-full bg-teal-50 px-3 py-1 text-xs font-bold text-teal-800">
        {cand.width_pts}pt wings · {number(cand.short_put, 0)} / {number(cand.short_call, 0)}
      </span>}
    </div>
    {cand ? <>
      <LegTable legs={cand.legs} />
      <div className="grid gap-3 border-t border-slate-100 p-5 sm:grid-cols-3 lg:grid-cols-4">
        {[
          ['Entry credit', money(cand.credit_inr)],
          ['Est. 8-order costs', money(cand.entry_est_friction_inr ?? cand.accounting_preview?.total_friction)],
          ['Net target / stop', `${money(cand.target_net_pnl_inr)} / ${money(cand.stop_net_pnl_inr)}`],
          ['Ratchet trigger / lock', cand.ratchet_activation_net_pnl_inr != null ? `${money(cand.ratchet_activation_net_pnl_inr)} → ${money(cand.ratchet_lock_net_pnl_inr)}` : 'Unavailable'],
          ['Gamma breach cut', cand.max_short_abs_delta_exit != null ? `|Δ| ≥ ${cand.max_short_abs_delta_exit}` : 'Not set (Multi-Day)'],
          ['Structural max loss', money(risk?.final_package_max_loss_after_friction_inr)],
          ['Wing outlay exposure', money(risk?.buy_first_incomplete_leg_exposure_inr)],
          ['Entry VRP', cand.vrp_meta?.vrp_ratio != null ? `${cand.vrp_meta.vrp_ratio}x (${cand.vrp_meta.vrp_diff_pts >= 0 ? '+' : ''}${cand.vrp_meta.vrp_diff_pts}pt)` : 'Unavailable'],
        ].map(([label, value]) => <div key={label}><div className="text-xs text-slate-500">{label}</div><div className="mt-1 font-black text-slate-900">{value}</div></div>)}
      </div>
    </> : <p className="px-5 pb-6 text-sm text-slate-500">No eligible package at this observation. Missing wings, stale depth, low VRP, VIX spikes, or failed range gates remain explicit abstentions.</p>}
  </section>;
}

function summarizeEval(x) {
  const sl = x?.sleeves || {};
  const parts = SLEEVE_KEYS.filter((k) => sl[k]).map((k) => {
    const s = sl[k];
    const rc = Object.entries(s.reject_counts || {}).slice(0, 2).map(([rk, rv]) => `${rk}:${rv}`).join(', ');
    const failedGate = (s.gates || []).find((g) => !g.passed);
    const why = rc || (failedGate ? `${failedGate.name}` : '');
    return `${SLEEVE_LABELS[k] || k}: ${text(s.status)}${why ? ` (${why})` : ''}`;
  });
  if (parts.length) return parts.join(' | ');
  const rc = Object.entries(x?.reject_counts || {}).slice(0, 3).map(([rk, rv]) => `${rk}:${rv}`).join(', ');
  return rc || text(x?.status);
}

export default function IronCondorSniffer() {
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [tab, setTab] = useState('setups');
  const [activeSleeve, setActiveSleeve] = useState('INTRADAY_0DTE_EXPIRY');
  const [lastRead, setLastRead] = useState(null);
  const mounted = useRef(false);
  const inFlight = useRef(false);
  const controllers = useRef(new Set());

  const request = useCallback(async (suffix, method = 'GET', body) => {
    const controller = new AbortController();
    controllers.current.add(controller);
    const timeout = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch(`${BASE}/${suffix}`, {
        method, signal: controller.signal,
        ...(body ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
      });
      const payload = await response.json().catch(() => ({ detail: `HTTP ${response.status}` }));
      if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
      if (mounted.current) {
        setData(payload); setError(''); setLastRead(new Date());
      }
    } finally {
      clearTimeout(timeout); controllers.current.delete(controller);
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    const refresh = async () => {
      if (inFlight.current) return;
      inFlight.current = true;
      try { await request('status'); }
      catch (err) { if (mounted.current && err.name !== 'AbortError') setError(err.message); }
      finally { inFlight.current = false; }
    };
    refresh();
    const timer = setInterval(refresh, 5000);
    return () => {
      mounted.current = false; clearInterval(timer);
      controllers.current.forEach((c) => c.abort()); controllers.current.clear();
    };
  }, [request]);

  const action = async (suffix, body) => {
    setBusy(true);
    try { await request(suffix, 'POST', body); }
    catch (err) { if (mounted.current) setError(err.message); }
    finally { if (mounted.current) setBusy(false); }
  };

  const a = data?.assessment;
  const sleeves = a?.sleeves || {};
  const selectedSleeve = sleeves[activeSleeve] || a || {};
  const vrp = selectedSleeve?.vrp_meta || a?.vrp_meta || {};
  const t = a?.telemetry || {};
  const p = data?.portfolio;
  const pin = data?.pin_status || {};
  const overlap = data?.short_vol_overlap || {};
  const ml = a?.ml || {};
  const open = (data?.packages || []).filter((x) => x.status !== 'CLOSED');
  const activeExpiries = SLEEVE_KEYS
    .map((k) => sleeves[k]?.expiry ? `${k === 'INTRADAY_0DTE_EXPIRY' ? '0-DTE' : 'Multi-Day'}: ${sleeves[k].expiry}` : null)
    .filter(Boolean);

  const vixDisplay = typeof t.india_vix === 'number' && Number.isFinite(t.india_vix)
    ? `${number(t.india_vix)}${typeof t.vix_intraday_chg_pct === 'number' && Number.isFinite(t.vix_intraday_chg_pct) ? ` (${pct(t.vix_intraday_chg_pct, 1)})` : ''}`
    : 'Unavailable';
  const vrpDisplay = typeof vrp.vrp_ratio === 'number' && Number.isFinite(vrp.vrp_ratio)
    ? `${number(vrp.vrp_ratio, 2)}x (${vrp.vrp_diff_pts >= 0 ? '+' : ''}${number(vrp.vrp_diff_pts, 2)}pt)`
    : 'Unavailable';
  const gexDisplay = typeof t.chain_net_gex_cr === 'number' && Number.isFinite(t.chain_net_gex_cr)
    ? `${number(t.chain_net_gex_cr, 1)} Cr (${t.gex_regime_advisory === 'POSITIVE_NET_GEX' ? '+GEX' : '-GEX'})`
    : 'Unavailable';

  return <div className="mx-auto max-w-7xl space-y-6 pb-10">
    <header className="relative overflow-hidden rounded-3xl bg-slate-950 p-6 text-white shadow-xl sm:p-8">
      <div className="absolute -right-8 -top-16 h-64 w-64 rounded-full bg-teal-500/10" />
      <div className="relative flex flex-wrap items-start justify-between gap-5">
        <div>
          <div className="mb-3 flex items-center gap-2 text-xs font-bold uppercase tracking-[0.2em] text-teal-300"><ShieldCheck size={17} /> Independent dual-sleeve paper strategy</div>
          <h1 className="text-3xl font-black tracking-tight sm:text-4xl">Iron Condor Sniffer</h1>
          <p className="mt-3 max-w-2xl text-sm leading-6 text-slate-300">NIFTY · Dual-sleeve (0-DTE Expiry + Multi-Day Mon–Fri) · Causal VRP & VIX gates · Breakeven ratchet · Gamma breach cut</p>
          <div className="mt-4 flex flex-wrap gap-2 text-[11px] font-bold">
            <span className="rounded-full border border-teal-700 bg-teal-950 px-3 py-1.5 text-teal-200">PAPER ONLY</span>
            <span className="rounded-full border border-slate-700 px-3 py-1.5 text-slate-300">FORWARD VALIDATION PENDING</span>
            <span className="flex items-center gap-1.5 rounded-full border border-slate-700 px-3 py-1.5 text-slate-300">
              <Radio size={12} className={pin.active_pins_count ? 'text-teal-300' : 'text-slate-400'} />
              Open-leg pins: {pin.active_pins_count ?? 0}
            </span>
          </div>
        </div>
        <div className="flex flex-wrap gap-2">
          <button disabled={busy || !data} onClick={() => action('settings', { entries_enabled: !data.entries_enabled })}
            className="flex items-center gap-2 rounded-xl border border-slate-600 px-4 py-2.5 text-xs font-bold disabled:opacity-40">
            {data?.entries_enabled ? <Pause size={14} /> : <Play size={14} />}
            {data?.entries_enabled ? 'Pause new paper entries' : 'Resume paper entries'}
          </button>
          <button disabled={busy} onClick={() => action('scan')} className="flex items-center gap-2 rounded-xl bg-teal-400 px-4 py-2.5 text-xs font-black text-slate-950 disabled:opacity-40">
            <RefreshCw size={15} className={busy ? 'animate-spin' : ''} /> Evaluate now
          </button>
        </div>
      </div>
      <div className="relative mt-6 flex flex-wrap justify-between gap-2 border-t border-slate-800 pt-4 text-xs text-slate-400">
        <span>{text(a?.status)} · Last decision: {time(a?.observed_at)}</span>
        <span>Read refresh: {lastRead ? lastRead.toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata' }) : 'Waiting'}</span>
      </div>
    </header>

    {(error || data?.cycle_error) && <div role="alert" className="flex gap-3 rounded-2xl border border-rose-200 bg-rose-50 p-4 text-sm text-rose-800"><AlertTriangle size={19} className="shrink-0" /><div><strong>Data unavailable.</strong> {error || data.cycle_error.message} {data ? 'The last successful snapshot remains visible.' : 'The new API registration must be loaded by the backend.'}</div></div>}
    {p?.unpriced_exposure && <div role="alert" className="rounded-2xl border border-amber-300 bg-amber-50 p-4 text-sm text-amber-900">An open package lacks fresh closing quotes during market hours (or requires post-expiry settlement). Equity is unavailable, its risk remains reserved, and new entries are blocked.</div>}
    {p?.mark_context === 'MARKET_CLOSED_LAST_MARK' && <div className="rounded-2xl border border-slate-200 bg-slate-50 p-4 text-sm text-slate-700">Market closed — displaying last verified closing mark for open Multi-Day position(s). Live exit monitoring resumes at 09:15 IST.</div>}
    {overlap?.overlap_warning && <div role="alert" className="rounded-2xl border border-indigo-200 bg-indigo-50 p-4 text-sm text-indigo-900">Cross-strategy short-volatility overlap advisory: {overlap.v2_book_a_open} open V2 Book A short-vol package(s) active concurrently with open Iron Condor exposure.</div>}
    {!!pin?.skipped_due_to_headroom?.length && <div role="alert" className="rounded-2xl border border-amber-300 bg-amber-50 p-4 text-sm text-amber-900">Open-leg pin capacity warning: {pin.skipped_due_to_headroom.length} key(s) skipped due to V1 WebSocket headroom reservation.</div>}

    <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
      <Metric label="Paper equity" value={money(p?.equity_inr)} detail={`Initial research wallet ${money(p?.starting_capital_inr)}${p?.mark_context === 'MARKET_CLOSED_LAST_MARK' ? ' · Market closed last mark' : ''}`} />
      <Metric label="Realized after costs" value={money(p?.realized_net_inr)} detail={`${p?.closed_trades ?? '—'} closed packages · ${p?.win_rate_pct == null ? 'Win rate pending' : `${number(p.win_rate_pct, 1)}% win rate`}`} />
      <Metric label="Reserved paper capital" value={money(p?.reserved_inr)} detail={`${p?.open_packages ?? '—'} open package(s) · Max 2 across sleeves`} />
      <Metric label="Observed expiries" value={a?.expiry || 'Waiting for quotes'} detail={activeExpiries.length ? activeExpiries.join(' · ') : '0-DTE on expiry day · 1–7 DTE on Mon–Fri'} />
    </div>

    <div className="grid gap-4 md:grid-cols-2">
      {SLEEVE_KEYS.map((sid) => {
        const s = sleeves[sid] || {};
        const stats = p?.by_sleeve?.[sid] || {};
        const isActive = activeSleeve === sid;
        return <button key={sid} type="button" onClick={() => setActiveSleeve(sid)}
          className={`rounded-2xl border p-4 text-left transition ${isActive ? 'border-teal-500 bg-teal-50/40 ring-1 ring-teal-500' : 'border-slate-200 bg-white hover:border-slate-300'}`}>
          <div className="flex items-center justify-between gap-2">
            <span className="text-sm font-black text-slate-900">{SLEEVE_LABELS[sid]}</span>
            <span className={`rounded-lg px-2.5 py-1 text-[10px] font-black ${s.candidate ? 'bg-teal-100 text-teal-800' : 'bg-slate-100 text-slate-700'}`}>{text(s.status || 'WAITING')}</span>
          </div>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-600">
            <span>Expiry: <strong>{s.expiry || 'None'}</strong></span>
            <span>Open: <strong>{stats.open_packages ?? 0}</strong></span>
            <span>Closed: <strong>{stats.closed_trades ?? 0}</strong></span>
            <span>Net: <strong>{money(stats.realized_net_inr)}</strong></span>
          </div>
        </button>;
      })}
    </div>

    <nav className="flex gap-1 overflow-x-auto rounded-2xl border border-slate-200 bg-white p-1.5" aria-label="Iron Condor views">
      {['setups', 'positions', 'audit'].map((v) => <button key={v} onClick={() => setTab(v)} className={`rounded-xl px-5 py-2.5 text-sm font-bold capitalize ${tab === v ? 'bg-slate-900 text-white' : 'text-slate-500 hover:bg-slate-50'}`}>{v}</button>)}
    </nav>

    {tab === 'setups' && <>
      <div className="grid gap-5 lg:grid-cols-[1.1fr_1fr]">
        <section className="rounded-2xl border border-slate-200 bg-white p-5">
          <div className="flex items-center justify-between gap-2">
            <h2 className="flex items-center gap-2 font-black text-slate-900"><Activity size={18} className="text-teal-600" /> Entry gates — {SLEEVE_LABELS[activeSleeve]}</h2>
            <span className="text-xs text-slate-500">{selectedSleeve?.candidates_checked ?? 0} checked</span>
          </div>
          <div className="mt-4 divide-y divide-slate-100">{(selectedSleeve?.gates || []).map((g) => <div key={g.name} className="flex items-start justify-between gap-4 py-3">
            <div><div className="text-sm font-bold text-slate-800">{g.name}</div><div className="mt-1 text-xs leading-5 text-slate-500">{g.detail}</div></div>
            <span className={`shrink-0 rounded-lg px-2 py-1 text-[10px] font-black ${g.passed ? 'bg-teal-50 text-teal-700' : 'bg-amber-50 text-amber-800'}`}>{g.passed ? 'PASS' : 'WAIT'}</span>
          </div>)}{!a && <p className="py-6 text-sm text-slate-500">Waiting for the first paper cycle. Evaluating now cannot bypass VRP, VIX, DTE, window, or data checks.</p>}</div>
          {!!selectedSleeve?.portfolio_blocks?.length && <div className="mt-3 rounded-xl bg-amber-50 p-3 text-xs leading-6 text-amber-900">{selectedSleeve.portfolio_blocks.map(text).join(' · ')}</div>}
        </section>
        <section className="rounded-2xl border border-slate-200 bg-white p-5">
          <h2 className="font-black text-slate-900">Market, volatility & model context</h2>
          <div className="mt-4 grid grid-cols-2 gap-3">{[
            ['NIFTY reference', number(t.spot)], ['RSI 14', number(t.rsi14, 1)],
            ['ADX 14', number(t.adx14, 1)], ['Efficiency 20', number(t.er20, 3)],
            ['ATR 5 / 20', number(t.atr_ratio, 3)], ['Remaining move (0-DTE)', pts(t.remaining_move_pts, 1)],
            ['Daily 1D sigma (Multi-Day)', pts(t.daily_1d_sigma_pts, 1)], ['Causal Ref RV (%)', number(t.causal_ref_rv_ann_pct, 2)],
            ['ATM IV / VRP', vrpDisplay], ['India VIX (intraday %)', vixDisplay],
            ['PCR (OI)', number(t.pcr_oi, 3)], ['Dealer GEX (advisory)', gexDisplay],
            [text(t.benchmark_kind || 'Benchmark'), number(t.vwap)], ['Futures basis', number(t.futures_basis_pts)],
            ['Observed chain OBI', number(t.chain_obi, 3)], ['Feed upstream lag', ms(t.feed_upstream_lag_ms)],
            ['HAR forecast (annual %)', number(ml.forecast_ann_pct)], ['V2 short-vol overlap', overlap.v2_book_a_open == null ? 'Unavailable' : `${overlap.v2_book_a_open} open`],
          ].map(([label, value]) => <div key={label} className="rounded-xl bg-slate-50 p-3"><div className="text-[10px] font-bold uppercase tracking-wide text-slate-500">{label}</div><div className="mt-1 font-mono text-sm font-bold text-slate-800">{value}</div></div>)}</div>
          <p className="mt-4 rounded-xl bg-indigo-50 p-3 text-xs leading-5 text-indigo-900">ML: {text(ml.status)}. Frozen volatility forecast is advisory only; entry selection uses deterministic causal RV (`{t.vrp_rv_basis || 'pending'}`). No condor win probability is claimed.</p>
        </section>
      </div>
      <CandidateCard title={`Best eligible four-leg setup — ${SLEEVE_LABELS[activeSleeve]}`} cand={selectedSleeve?.candidate} />
    </>}

    {tab === 'positions' && <div className="space-y-4">
      {!data?.packages?.length && <div className="rounded-2xl border border-slate-200 bg-white p-8 text-center text-sm text-slate-500">No paper packages recorded yet. Both sleeves wait for eligible VRP, VIX, range-regime, and observed-L5 liquidity setups.</div>}
      {(data?.packages || []).map((x) => {
        const sLabel = SLEEVE_LABELS[x.sleeve_id] || x.sleeve_id || 'Paper Package';
        const isClosed = x.status === 'CLOSED';
        return <details key={x.package_id} open={open.some((o) => o.package_id === x.package_id)} className="overflow-hidden rounded-2xl border border-slate-200 bg-white">
          <summary className="flex cursor-pointer flex-wrap items-center justify-between gap-3 p-5">
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-black text-slate-900">{x.entry_day} · {text(x.status)}</span>
                <span className="rounded-full bg-slate-100 px-2.5 py-0.5 text-[11px] font-bold text-slate-700">{sLabel}</span>
                {x.ratchet_stop_net_pnl_inr != null && <span className="rounded-full bg-emerald-50 px-2.5 py-0.5 text-[11px] font-bold text-emerald-700">Ratchet Locked {money(x.ratchet_stop_net_pnl_inr)}</span>}
              </div>
              <div className="mt-1 text-xs text-slate-500">
                {x.expiry} expiry · {text(x.exit_reason || x.mark_status)}
                {x.target_net_pnl_inr != null ? ` · Target ${money(x.target_net_pnl_inr)} / Stop ${money(x.stop_net_pnl_inr)}` : ''}
                {x.best_mark_net_pnl_inr != null ? ` · Peak ${money(x.best_mark_net_pnl_inr)}` : ''}
              </div>
            </div>
            <div className="flex items-center gap-3 font-mono font-bold">{money(isClosed ? x.net_pnl : x.mark_net_pnl)}<ChevronDown size={16} /></div>
          </summary>
          <LegTable legs={x.legs} />
          <div className="border-t border-slate-100 p-4 text-xs leading-6 text-slate-500">
            Entered {time(x.entered_at)} · Exit {x.exited_at ? time(x.exited_at) : 'Pending'} · {x.fill_model}
            {x.last_short_max_abs_delta != null ? ` · Max short |Δ| ${x.last_short_max_abs_delta}` : ''}
            {x.mark_reason ? ` · ${x.mark_reason}` : ''}
          </div>
        </details>;
      })}
    </div>}

    {tab === 'audit' && <div className="space-y-5">
      <section className="rounded-2xl border border-slate-200 bg-white p-5">
        <h2 className="flex items-center gap-2 font-black"><CalendarDays size={18} /> Paper experiment boundaries & risk disclosure</h2>
        <p className="mt-3 text-sm leading-7 text-slate-600">
          Sleeve A (<strong>0-DTE Expiry Intraday</strong>) trades observed same-day expiries (`cal_dte = 0`, 10:00–13:15 IST) with a close-only breakeven ratchet (+₹50 net after +22% gain), |Δ| ≥ 0.55 gamma breach cut, and 15:15 IST squareoff.
          Sleeve B (<strong>Multi-Day Theta Hold</strong>) trades Mon–Fri (`1–7 DTE`, 10:15–14:30 IST, wider Friday weekend gap buffer ≥150pt / ≤0.28Δ) until 35% net target, breakeven ratchet, -₹2,500 net stop, or 14:45 IST on expiry day.
        </p>
        <p className="mt-3 text-sm leading-7 text-slate-600">
          <strong>Statistical & Gap Warning:</strong> Both sleeves require causal VRP richness (`IV/RV ≥ 1.05x` and `+1.0pt`) and calm India VIX (`≤ 22.0`, intraday spike `≤ +8%`), yet remain unvalidated forward paper until 40–60 clean forward sessions accumulate. Overnight gaps on Multi-Day holds can jump past the -₹2,500 stop up to the full ₹5,500 structural wing loss.
        </p>
        <div className="mt-4 break-all rounded-xl bg-slate-50 p-3 font-mono text-xs text-slate-500">Protocol SHA256: {data?.protocol_hash || 'Unavailable'}</div>
      </section>
      <section className="rounded-2xl border border-slate-200 bg-white p-5">
        <h2 className="font-black">Recent evaluation history</h2>
        <div className="mt-4 divide-y divide-slate-100">
          {(data?.evaluations || []).map((x) => <div key={x.scan_id || x.observed_at} className="flex flex-wrap items-center justify-between gap-2 py-3 text-xs">
            <span className="text-slate-500">{time(x.observed_at)}</span>
            <span className="font-semibold text-slate-800">{summarizeEval(x)}</span>
          </div>)}
          {!data?.evaluations?.length && <p className="text-sm text-slate-500">No evaluations recorded yet.</p>}
        </div>
      </section>
    </div>}
  </div>;
}
