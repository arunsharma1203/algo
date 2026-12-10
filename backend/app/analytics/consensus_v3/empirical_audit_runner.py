"""
Layer 6B — Multiplicity-Logged Chronological Out-of-Sample & Walk-Forward Audit Runner
======================================================================================
Strictly obeys `.agents/rules/no-data-leakage.md`:
  - Opens canonical SQLite read-only (`uri=True`, `?mode=ro`).
  - Uses strictly chronological Train -> Horizon Embargo -> Held-Out Validation -> Untouched OOS folds.
  - Drives BOTH Book 1 (`20d` CNC) and Book 2 (`15m` MIS) historical simulations directly through
    the exact production `ConsensusArenaExecutionBridge` execution & reconciliation methods
    (guaranteeing `₹0.00` Sim-vs-Prod execution parity drift).
  - Decomposes matched-opportunity Legacy value on the exact uncensored Qlib candidate cohort (`Ω_qlib`)
    into pure selection skill vs. trade-count abstention, with Monte Carlo permutation `p`-value.
"""

import json
import math
import os
import random
import sqlite3
import statistics
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.analytics.consensus_v3 import resolve_v3_db_path
from app.analytics.consensus_v3.arena_execution_bridge import (
    DAILY_LOSS_HALT_FRACTION,
    MODE_BOOK1_SWING_CNC,
    MODE_DUAL_FUNDED_ARENA,
    ConsensusArenaExecutionBridge,
    init_consensus_v3_tables,
)
from app.analytics.consensus_v3.baseline_engine import (
    BaselineEngine,
    load_fno_eligible_set,
    resolve_fno_sector,
)
from app.analytics.consensus_v3.consensus_arbiter import ConsensusArbiter, ExitController
from app.analytics.consensus_v3.legacy_payoff_estimator import LegacyPayoffEstimator
from app.analytics.consensus_v3.math_and_costs import (
    compute_nse_cnc_charges,
    compute_nse_mis_charges,
    compute_whole_shares,
    cs_zscore,
    fit_ols_1d,
    is_complete_nse_15m_session,
    round_nse_eq_tick,
    solve_ridge,
)
from app.analytics.consensus_v3.qlib_horizon_forecaster import QlibHorizonForecaster


def _ro_sqlite(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def _build_indexed_fno_memory_conn(ro_conn: sqlite3.Connection) -> sqlite3.Connection:
    """
    Copies F&O-181 1d (>=2018-01-01) and 15m bars (excluding any unpurged incomplete rollup rows)
    plus `fno_option_chain_cache` into an indexed in-memory SQLite connection and initializes all
    `consensus_v3_*` production execution tables directly on it.
    """
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    mem.execute("CREATE TABLE fno_universe_cache (symbol TEXT PRIMARY KEY);")
    mem.execute(
        "CREATE TABLE ohlcv (ticker TEXT, date TEXT, timeframe TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, source TEXT);"
    )
    fno_syms = [r[0] for r in ro_conn.execute("SELECT symbol FROM fno_universe_cache").fetchall() if r[0]]
    mem.executemany("INSERT INTO fno_universe_cache VALUES (?)", [(s,) for s in fno_syms])

    fno_tickers = [s if s.endswith((".NS", ".BO")) else f"{s}.NS" for s in fno_syms]
    if fno_tickers:
        ro_cols = {r[1] for r in ro_conn.execute("PRAGMA table_info(ohlcv)").fetchall()}
        src_expr = "COALESCE(source, '')" if "source" in ro_cols else "''"
        ph = ",".join("?" for _ in fno_tickers)

        rows_15m = ro_conn.execute(
            f"SELECT ticker, date, timeframe, open, high, low, close, volume, {src_expr} FROM ohlcv "
            f"WHERE ticker IN ({ph}) AND timeframe = '15m'",
            fno_tickers,
        ).fetchall()

        complete_15m_days = set()
        slots_by_td: Dict[Tuple[str, str], set] = defaultdict(set)
        for r in rows_15m:
            ds = str(r[1])
            if len(ds) >= 16 and "09:15" <= ds[11:16] <= "15:15":
                slots_by_td[(r[0], ds[:10])].add(ds[11:16])
        for (tk, d_s), sset in slots_by_td.items():
            if is_complete_nse_15m_session(sorted(sset)):
                complete_15m_days.add((tk, d_s))

        rows_1d = ro_conn.execute(
            f"SELECT ticker, date, timeframe, open, high, low, close, volume, {src_expr} FROM ohlcv "
            f"WHERE ticker IN ({ph}) AND timeframe = '1d' AND date >= '2018-01-01'",
            fno_tickers,
        ).fetchall()
        clean_1d = [
            (r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8])
            for r in rows_1d
            if str(r[8] or "") != "upstox_15m_eod_rollup" or (r[0], str(r[1])[:10]) in complete_15m_days
        ]
        mem.executemany("INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", clean_1d)
        mem.executemany(
            "INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8]) for r in rows_15m],
        )

    mem.execute("CREATE INDEX idx_mem_tf_date_t ON ohlcv(timeframe, date, ticker);")
    mem.execute("CREATE INDEX idx_mem_tf_t_date ON ohlcv(timeframe, ticker, date);")
    mem.execute("CREATE INDEX idx_mem_t_tf_subd ON ohlcv(ticker, timeframe, substr(date,1,10), date);")

    if ro_conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fno_option_chain_cache'").fetchone():
        fno_cols = [r[1] for r in ro_conn.execute("PRAGMA table_info(fno_option_chain_cache)").fetchall()]
        col_defs = ", ".join(f"{c} TEXT" if c not in ("pcr", "spot_price", "max_pain", "epoch_fetched", "is_live_nse", "atm_strike") else f"{c} REAL" for c in fno_cols)
        mem.execute(f"CREATE TABLE fno_option_chain_cache ({col_defs});")
        rows_fno = ro_conn.execute(f"SELECT {', '.join(fno_cols)} FROM fno_option_chain_cache").fetchall()
        if rows_fno:
            qmarks = ", ".join("?" for _ in fno_cols)
            mem.executemany(
                f"INSERT INTO fno_option_chain_cache ({', '.join(fno_cols)}) VALUES ({qmarks})",
                [tuple(r) for r in rows_fno],
            )
    init_consensus_v3_tables(conn=mem)
    mem.execute("CREATE INDEX IF NOT EXISTS idx_mem_v3pos_sid_st ON consensus_v3_positions(session_id, status);")
    mem.execute("CREATE INDEX IF NOT EXISTS idx_mem_v3pend_sid_st ON consensus_v3_pending_orders(session_id, status);")
    mem.commit()
    return mem


def _max_dd_pct(equity_curve: List[float]) -> float:
    if not equity_curve:
        return 0.0
    pk = equity_curve[0]
    mdd = 0.0
    for eq in equity_curve:
        if eq > pk:
            pk = eq
        if pk > 0:
            dd = (pk - eq) / pk * 100.0
            if dd > mdd:
                mdd = dd
    return round(mdd, 2)


def _pf_from_pnls(pnls: List[float]) -> float:
    gw = sum(p for p in pnls if p > 0)
    gl = sum(abs(p) for p in pnls if p <= 0)
    if gl <= 1e-9:
        return 9.99 if gw > 0 else 0.0
    return round(gw / gl, 2)


def _load_daily_panel(conn: sqlite3.Connection) -> Tuple[List[str], Dict[str, Dict[str, Tuple[float, float, float, float, float]]]]:
    fno_set = load_fno_eligible_set(conn)
    raw_1d: Dict[str, Dict[str, Tuple[float, float, float, float, float]]] = defaultdict(dict)
    for sym, dt_s, bo, bh, bl, bc, bv in conn.execute(
        "SELECT ticker, date, open, high, low, close, volume FROM ohlcv "
        "WHERE timeframe='1d' AND date >= '2018-01-01' ORDER BY ticker, date ASC"
    ):
        d_s = str(dt_s)[:10]
        if d_s < "1990-01-01":
            continue
        if sym in fno_set and float(bo) > 0 and float(bc) > 0 and float(bh) >= float(bl):
            raw_1d[sym][d_s] = (float(bo), float(bh), float(bl), float(bc), float(bv or 0.0))

    # Stitch missing complete regular post-2026-09-24 15m sessions so recent months match production BaselineEngine
    by_td: Dict[Tuple[str, str], Dict[str, Tuple[float, float, float, float, float]]] = defaultdict(dict)
    for sym, dt_s, bo, bh, bl, bc, bv in conn.execute(
        "SELECT ticker, date, open, high, low, close, volume FROM ohlcv "
        "WHERE timeframe='15m' AND date >= '2026-09-24' "
        "AND substr(date,12,5) >= '09:15' AND substr(date,12,5) <= '15:15' "
        "ORDER BY ticker, date ASC"
    ):
        if sym in fno_set and float(bo) > 0 and float(bc) > 0 and float(bh) >= float(bl):
            s_str = str(dt_s)
            by_td[(sym, s_str[:10])][s_str[11:16]] = (float(bo), float(bh), float(bl), float(bc), float(bv or 0.0))
    for (sym, d_s), slot_map in by_td.items():
        if d_s in raw_1d[sym]:
            continue
        hms_sorted = sorted(slot_map.keys())
        if is_complete_nse_15m_session(hms_sorted):
            bls = [slot_map[hm] for hm in hms_sorted]
            raw_1d[sym][d_s] = (
                bls[0][0],
                max(x[1] for x in bls),
                min(x[2] for x in bls),
                bls[-1][3],
                sum(x[4] for x in bls),
            )

    dcnt: Dict[str, int] = defaultdict(int)
    for dm in raw_1d.values():
        for d_s in dm:
            dcnt[d_s] += 1
    vdays = sorted(d for d, c in dcnt.items() if c >= 80)
    return vdays, raw_1d


def _precompute_book1_daily_snapshots(
    vdays: List[str],
    raw_1d: Dict[str, Dict[str, Tuple[float, float, float, float, float]]],
) -> Tuple[Dict[int, Dict[str, Any]], Dict[int, List[float]]]:
    """
    Pre-computes strictly causal point-in-time Book-1 snapshots at close `vdays[di]` once across all days,
    preserving exact `BaselineEngine.build_book1_20d_snapshot` formulas and universe eligibility rules.
    """
    d2i = {d: i for i, d in enumerate(vdays)}
    sym_series: Dict[str, List[Dict[str, Any]]] = {}
    ew_rets_by_di: Dict[int, List[float]] = defaultdict(list)

    for sym, dm in raw_1d.items():
        bare = sym.replace(".NS", "").replace(".BO", "")
        sec = resolve_fno_sector(bare)
        sl = []
        seg = 0
        for d_s in sorted(dm.keys()):
            if d_s not in d2i:
                continue
            di = d2i[d_s]
            bo, bh, bl, bc, bv = dm[d_s]
            isp = bool(sl and (bo / sl[-1]["c"] > 1.40 or bo / sl[-1]["c"] < 0.65 or bc / sl[-1]["c"] > 1.45 or bc / sl[-1]["c"] < 0.60))
            if isp:
                seg = len(sl)
            if sl and not isp:
                ew_rets_by_di[di].append((bc - sl[-1]["c"]) / sl[-1]["c"] * 100.0)
            sl.append({"d": d_s, "di": di, "o": bo, "h": bh, "l": bl, "c": bc, "v": bv, "turn": bc * bv, "sp": isp, "segl": len(sl) - seg, "sec": sec})
        sym_series[sym] = sl

    midx_by_di: Dict[int, float] = {}
    midx_vals: List[float] = []
    for di in range(len(vdays)):
        if di == 0:
            cur_m = 100.0
        else:
            rs = ew_rets_by_di.get(di, [])
            cur_m = midx_vals[-1] * (1.0 + (sum(rs) / len(rs) if rs else 0.0) / 100.0)
        midx_vals.append(cur_m)
        midx_by_di[di] = cur_m

    sym_idx_at_di: Dict[Tuple[str, int], int] = {}
    for sym, sl in sym_series.items():
        for k, r in enumerate(sl):
            sym_idx_at_di[(sym, r["di"])] = k

    snap_by_di: Dict[int, Dict[str, Any]] = {}
    for di in range(255, len(vdays)):
        cands: List[Dict[str, Any]] = []
        b50: List[float] = []
        for sym, sl in sym_series.items():
            k = sym_idx_at_di.get((sym, di))
            if k is None or k < 255 or sl[k]["segl"] < 255:
                continue
            r = sl[k]
            c_now = r["c"]
            turns_60 = sorted(sl[j]["turn"] for j in range(k - 59, k + 1))
            if c_now < 50.0 or turns_60[30] < 1e8:
                continue
            closes_200 = [sl[j]["c"] for j in range(k - 199, k + 1)]
            sma50 = sum(closes_200[-50:]) / 50.0
            sma200 = sum(closes_200) / 200.0
            b50.append(1.0 if c_now > sma50 else 0.0)

            mom_12_1 = (sl[k - 20]["c"] / sl[k - 252]["c"] - 1.0) * 100.0
            mom_6_1 = (sl[k - 20]["c"] / sl[k - 126]["c"] - 1.0) * 100.0
            mom_6m_raw = (sl[k - 5]["c"] / sl[k - 126]["c"] - 1.0) * 100.0
            ret_20d = (c_now / sl[k - 20]["c"] - 1.0) * 100.0
            d60 = [(sl[j]["c"] / sl[j - 1]["c"] - 1.0) for j in range(k - 59, k + 1) if not sl[j]["sp"]]
            vol60 = (statistics.stdev(d60) * math.sqrt(252.0) * 100.0) if len(d60) >= 10 else 30.0
            sharpe_12_1 = mom_12_1 / max(5.0, vol60)
            hi252 = max(sl[j]["h"] for j in range(k - 251, k + 1))

            on_sum, id_sum, up_t, dn_t = 0.0, 0.0, 0.0, 0.0
            am_terms = []
            for j in range(k - 19, k + 1):
                if sl[j]["sp"] or sl[j]["o"] <= 0 or sl[j - 1]["c"] <= 0 or sl[j]["c"] <= 0:
                    continue
                on_sum += math.log(sl[j]["o"] / sl[j - 1]["c"])
                id_sum += math.log(sl[j]["c"] / sl[j]["o"])
                if sl[j]["c"] > sl[j - 1]["c"]:
                    up_t += sl[j]["turn"]
                elif sl[j]["c"] < sl[j - 1]["c"]:
                    dn_t += sl[j]["turn"]
                am_terms.append(abs(sl[j]["c"] / sl[j - 1]["c"] - 1.0) / max(1.0, sl[j]["turn"] / 1e7))

            pos60 = sum(1 for r1 in d60 if r1 > 0.0)
            neg60 = sum(1 for r1 in d60 if r1 < 0.0)
            fip60 = (pos60 - neg60) / max(1, len(d60))

            # Causal 14d RSI, ATR%, ADX, 1d ret, and 20d RVOL matching BaselineEngine telemetry contracts
            gains14, losses14, trs14, dm_p14, dm_m14 = [], [], [], [], []
            for j in range(max(1, k - 13), k + 1):
                dc = sl[j]["c"] - sl[j - 1]["c"]
                gains14.append(max(0.0, dc))
                losses14.append(max(0.0, -dc))
                tr = max(
                    sl[j]["h"] - sl[j]["l"],
                    abs(sl[j]["h"] - sl[j - 1]["c"]),
                    abs(sl[j]["l"] - sl[j - 1]["c"]),
                )
                trs14.append(tr)
                up_m = sl[j]["h"] - sl[j - 1]["h"]
                dn_m = sl[j - 1]["l"] - sl[j]["l"]
                dm_p14.append(up_m if up_m > dn_m and up_m > 0.0 else 0.0)
                dm_m14.append(dn_m if dn_m > up_m and dn_m > 0.0 else 0.0)
            ag14 = sum(gains14) / max(1, len(gains14))
            al14 = sum(losses14) / max(1, len(losses14))
            rsi14 = 100.0 if al14 <= 1e-9 and ag14 > 0.0 else (100.0 - 100.0 / (1.0 + ag14 / max(1e-9, al14)))
            atr14 = sum(trs14) / max(1, len(trs14))
            atr_pct14 = (atr14 / max(1e-6, c_now)) * 100.0
            sum_tr14 = max(1e-6, sum(trs14))
            di_p = 100.0 * sum(dm_p14) / sum_tr14
            di_m = 100.0 * sum(dm_m14) / sum_tr14
            adx14 = (100.0 * abs(di_p - di_m) / max(1e-6, di_p + di_m))
            ret_1d = ((c_now / sl[k - 1]["c"]) - 1.0) * 100.0 if sl[k - 1]["c"] > 0 else 0.0
            avg_v20 = sum(sl[j]["v"] for j in range(k - 20, k)) / 20.0
            rvol_20d = sl[k]["v"] / max(1.0, avg_v20)

            bare = sym.replace(".NS", "").replace(".BO", "")
            cands.append({
                "ticker": sym,
                "symbol": bare,
                "sector": r["sec"],
                "instrument_key": "",
                "as_of_date": r["d"],
                "close": round(c_now, 2),
                "sma50": round(sma50, 2),
                "sma200": round(sma200, 2),
                "sma_alignment_ok": bool(c_now > sma50 and sma50 > sma200),
                "mom_12_1_pct": round(mom_12_1, 3),
                "mom_6_1_pct": round(mom_6_1, 3),
                "mom_6m_raw_pct": round(mom_6m_raw, 3),
                "sharpe_12_1": round(sharpe_12_1, 3),
                "near_52w_ratio": round(c_now / max(1e-6, hi252), 4),
                "pullback_20d_pct": round(-ret_20d, 3),
                "ret_1d_pct": round(ret_1d, 3),
                "rvol_20d": round(rvol_20d, 2),
                "rsi": round(rsi14, 1),
                "adx": round(adx14, 1),
                "atr_pct": round(atr_pct14, 2),
                "overnight_vs_intraday_20d_pct": round((on_sum - id_sum) * 100.0, 3),
                "fip_smoothness_60d": round(fip60, 4),
                "up_down_vol_20d": round(math.log((up_t + 1e7) / (dn_t + 1e7)), 4),
                "low_amihud_20d": round(-(sum(am_terms) / len(am_terms)) if am_terms else 0.0, 4),
                "vol60_ann_pct": round(vol60, 2),
                "median_turn_60d_cr": round(turns_60[30] / 1e7, 2),
            })

        sec_moms: Dict[str, List[float]] = defaultdict(list)
        for c in cands:
            sec_moms[c["sector"]].append(c["mom_6m_raw_pct"])
        sec_avg = {s: (sum(vs) / len(vs) if len(vs) >= 2 else 0.0) for s, vs in sec_moms.items()}
        for c in cands:
            c["sector_resid_mom_6m_pct"] = round(c["mom_6m_raw_pct"] - sec_avg.get(c["sector"], 0.0), 3)

        mkt_now = midx_by_di[di]
        w_m = [midx_by_di[j] for j in range(max(0, di - 49), di + 1)]
        mkt_sma50 = sum(w_m) / len(w_m)
        breadth_50 = (sum(b50) / len(b50)) if b50 else 0.50
        if mkt_now < mkt_sma50 and breadth_50 < 0.25:
            regime, target_slots = "BEAR_CASH_SHIELD", 0
        elif mkt_now < mkt_sma50 and breadth_50 < 0.40:
            regime, target_slots = "CAUTIOUS_HALF_SHIELD", 4
        else:
            regime, target_slots = "BULL_FULL_DEPLOYMENT", 8

        snap_by_di[di] = {
            "as_of_date": vdays[di],
            "universe_count": len(cands),
            "macro_shield": {
                "regime": regime,
                "target_slots": target_slots,
                "mkt_above_sma50": mkt_now >= mkt_sma50,
                "breadth_above_sma50_pct": round(breadth_50 * 100.0, 1),
            },
            "candidates": cands,
        }
    return snap_by_di, ew_rets_by_di


def _simulate_book1_window(
    conn: sqlite3.Connection,
    vdays: List[str],
    raw_1d: Dict[str, Dict[str, Tuple[float, float, float, float, float]]],
    start_date: str,
    end_date: str,
    mode: str,
    qlib_artifact: Optional[Dict[str, Any]] = None,
    capital_inr: float = 400000.0,
    execution_mode: str = MODE_DUAL_FUNDED_ARENA,
    precomputed_snaps: Optional[Tuple[Dict[int, Dict[str, Any]], Dict[int, List[float]]]] = None,
) -> Dict[str, Any]:
    """
    Simulates Book 1 Cash CNC (1.0x) on `vdays in [start_date, end_date]` strictly point-in-time
    using the EXACT production `ConsensusArenaExecutionBridge` execution engine (`0x` leverage,
    bounded inverse-vol sizing, sector caps, SEBI `80%` T+0 haircut, `-14%` disaster stop, and
    intra-cycle `SMA50/SMA200` breakdown sentinels).
    """
    if precomputed_snaps is not None:
        snap_by_di, ew_rets_by_di = precomputed_snaps
    else:
        snap_by_di, ew_rets_by_di = _precompute_book1_daily_snapshots(vdays, raw_1d)

    eval_indices = [i for i, d in enumerate(vdays) if start_date <= d <= end_date and i >= 260 and i + 1 < len(vdays)]
    if not eval_indices:
        return {"ret_pct": 0.0, "net_pnl_inr": 0.0, "max_dd_pct": 0.0, "pf": 0.0, "closed_trades": 0, "days": 0}

    if mode == "EW_BENCHMARK":
        eq = capital_inr
        curve = [eq]
        for di in eval_indices:
            rs = ew_rets_by_di.get(di + 1, [])
            r = (sum(rs) / len(rs)) if rs else 0.0
            eq *= (1.0 + r / 100.0)
            curve.append(eq)
        return {
            "mode": mode,
            "execution_engine": "EW_INDEX_BENCHMARK",
            "ret_pct": round((eq - capital_inr) / capital_inr * 100.0, 2),
            "net_pnl_inr": round(eq - capital_inr, 2),
            "max_dd_pct": _max_dd_pct(curve),
            "pf": 0.0,
            "closed_trades": 0,
            "days": len(eval_indices),
        }

    sid = f"audit_b1_{mode}_{start_date.replace('-', '')}_{execution_mode}"
    bridge = ConsensusArenaExecutionBridge(session_id=sid, persistent_conn=conn, isolate_risk_ledger=True)
    bridge.configure_arena_capital(capital_inr, execution_mode, reset_ledger=True)
    acct0 = bridge.get_arena_accounting()
    b1_slot_cap = float(acct0["book1_slots"]["slot_cap_inr"])
    forecaster = QlibHorizonForecaster(model_dir=tempfile.gettempdir())
    curve: List[float] = [capital_inr]

    for di in eval_indices:
        next_d = vdays[di + 1]
        base_snap = snap_by_di.get(di)
        if not base_snap:
            continue
        snap = {
            "as_of_date": base_snap["as_of_date"],
            "universe_count": base_snap["universe_count"],
            "macro_shield": dict(base_snap["macro_shield"]),
            "candidates": [dict(c) for c in base_snap["candidates"]],
        }

        if mode == "PUBLISHED_12_1_MOM":
            cands = snap["candidates"]
            sh_s = sorted(c["sharpe_12_1"] for c in cands)
            n_c = max(1, len(sh_s))
            for c in cands:
                c["qlib_pct_rank"] = round(sum(1 for v in sh_s if v <= c["sharpe_12_1"]) / n_c, 4)
            snap["macro_shield"] = {"regime": "BENCHMARK_UNSHIELDED", "target_slots": 8}
            top_cands = sorted(
                [c for c in cands if c["sma_alignment_ok"] and c["qlib_pct_rank"] >= 0.85],
                key=lambda x: x["qlib_pct_rank"],
                reverse=True,
            )[:24]
            arb_b1 = {
                "as_of_date": snap["as_of_date"],
                "macro_shield": {"regime": "BENCHMARK_UNSHIELDED", "target_slots": 8},
                "approved_rebalance_leaders": [
                    {
                        "ticker": c["ticker"],
                        "symbol": c["symbol"],
                        "sector": c["sector"],
                        "instrument_key": c.get("instrument_key", ""),
                        "close_px": c["close"],
                        "vol60_ann_pct": c.get("vol60_ann_pct", 30.0),
                        "qlib_pct_rank": c["qlib_pct_rank"],
                    }
                    for c in top_cands
                ],
            }
        else:
            forecaster.score_book1_snapshot(snap, artifact=qlib_artifact)
            arb_b1 = ConsensusArbiter.arbitrate_book1_20d_rebalance(
                snap,
                slot_cap_inr=b1_slot_cap,
                check_live_finbert=False,
            )

        dt_open = datetime.strptime(f"{next_d} 09:20:00", "%Y-%m-%d %H:%M:%S")
        dt_eod = datetime.strptime(f"{next_d} 15:35:00", "%Y-%m-%d %H:%M:%S")
        open_quotes = {
            op["ticker"]: {"price": float(raw_1d[op["ticker"]][next_d][0])}
            for op in bridge.get_positions_and_reservations(limit=None)["open_positions"]
            if op["ticker"] in raw_1d and next_d in raw_1d[op["ticker"]] and float(raw_1d[op["ticker"]][next_d][0]) > 0.0
        }
        if open_quotes:
            bridge.reconcile_orders_and_positions(live_quotes=open_quotes, now_dt=dt_open, check_intracycle_breakdown=True)
        bridge.execute_book1_scheduled_rebalance(snap, arb_b1, force=False, now_dt=dt_open, live_quotes={})
        bridge.reconcile_orders_and_positions(live_quotes={}, now_dt=dt_eod, check_intracycle_breakdown=False)
        acct_eod = bridge.get_arena_accounting(now_dt=dt_eod)
        curve.append(float(acct_eod["current_equity_inr"]))

    final_d = vdays[eval_indices[-1] + 1]
    acct_fin = bridge.get_arena_accounting(now_dt=datetime.strptime(f"{final_d} 15:35:00", "%Y-%m-%d %H:%M:%S"))
    pos_bundle = bridge.get_positions_and_reservations(limit=None)
    trade_pnls = [float(p["net_pnl_inr"]) for p in pos_bundle["closed_positions"]]

    # Deduct round-trip exit fee drag on surviving EOD open holdings for honest terminal net MTM
    exit_fee_drag = 0.0
    for op in pos_bundle["open_positions"]:
        cpx = float(op["current_price"] or op["entry_price"])
        exit_fee_drag += compute_nse_cnc_charges(float(op["entry_price"]), cpx, int(op["shares"]), True, 1.0)["total_cost_inr"]

    net_pnl = float(acct_fin["current_equity_inr"]) - capital_inr - exit_fee_drag
    daily_rets = [(curve[i] / curve[i - 1] - 1.0) for i in range(1, len(curve)) if curve[i - 1] > 0]
    sharpe = 0.0
    if len(daily_rets) >= 20 and statistics.stdev(daily_rets) > 1e-9:
        sharpe = round((statistics.mean(daily_rets) / statistics.stdev(daily_rets)) * math.sqrt(252.0), 2)

    return {
        "mode": mode,
        "execution_engine": "ConsensusArenaExecutionBridge_EXACT",
        "execution_mode": execution_mode,
        "ret_pct": round(net_pnl / capital_inr * 100.0, 2),
        "net_pnl_inr": round(net_pnl, 2),
        "max_dd_pct": _max_dd_pct(curve),
        "sharpe": sharpe,
        "pf": _pf_from_pnls(trade_pnls),
        "closed_trades": len(trade_pnls),
        "open_positions_eod": len(pos_bundle["open_positions"]),
        "days": len(eval_indices),
    }


def _evaluate_uncensored_sniffer_opportunity(
    sig: Dict[str, Any],
    day_bars: List[Tuple[str, float, float, float, float, float]],
    decision_hm: str,
    slot_cap_inr: float,
    capital_inr: float,
    margin_per_sh: float,
    rem_equity_budget: float,
) -> Dict[str, Any]:
    """
    Evaluates ONE standalone Book-2 `15m` candidate on `Ω_qlib` with ZERO slot or daily-fill censoring,
    matching production `ConsensusArenaExecutionBridge` post-only limit (`3 bps` trade-through),
    risk-capped whole-share sizing (`DAILY_LOSS_HALT_FRACTION` budget), stop-first intrabar ordering,
    `15:10` MIS square-off, and exact `compute_nse_mis_charges(..., passive_entry=True)`.
    """
    lim_px = round_nse_eq_tick(float(sig["limit_entry_px"]))
    sl_px = float(sig["stop_loss_px"])
    sdir = str(sig["direction"])
    is_buy = sdir == "BUY"
    liq_cap = float(sig.get("liq_1pct_bar_inr", slot_cap_inr))

    # Production `CASH_1X` Book-2 share formula
    max_by_cash = int(rem_equity_budget // max(0.05, margin_per_sh))
    max_by_slot = compute_whole_shares(slot_cap_inr, lim_px, slot_cap_inr, liq_cap)
    stop_dist = max(lim_px * 0.0035, abs(sl_px - lim_px))
    daily_halt_budget = capital_inr * DAILY_LOSS_HALT_FRACTION
    sh = min(max_by_cash, max_by_slot, int(daily_halt_budget // stop_dist))

    sig_bar_hm = str(sig.get("bar_dt") or "")[11:16] or (
        (datetime.strptime(decision_hm, "%H:%M") - timedelta(minutes=15)).strftime("%H:%M")
    )
    future_bars = [b for b in day_bars if b[0] > sig_bar_hm and b[0] <= "15:15"]
    if sh < 1 or not future_bars:
        return {"filled": False, "net_pnl_inr": 0.0, "shares": 0}

    # First post-signal bar `b0` corresponds to the 15m TIF window starting at `decision_hm`
    b0_hm, b0_o, b0_h, b0_l, b0_c, _ = future_bars[0]
    if b0_hm >= "15:00":
        return {"filled": False, "net_pnl_inr": 0.0, "shares": 0}

    if (is_buy and b0_o <= lim_px) or ((not is_buy) and b0_o >= lim_px):
        return {"filled": False, "net_pnl_inr": 0.0, "shares": 0}

    touched = (is_buy and b0_l <= lim_px * 0.9997) or ((not is_buy) and b0_h >= lim_px * 1.0003)
    if not touched:
        return {"filled": False, "net_pnl_inr": 0.0, "shares": 0}

    # Same-bar SL check mirrors `arena_execution_bridge.py` (`Bug 5` lines 3229-3245)
    same_bar_sl = (is_buy and b0_l <= sl_px) or ((not is_buy) and b0_h >= sl_px)
    if same_bar_sl:
        xpx = round_nse_eq_tick(sl_px)
    else:
        xpx = round_nse_eq_tick(b0_c)
        for k in range(1, len(future_bars)):
            hm_k, bo_k, bh_k, bl_k, bc_k, _ = future_bars[k]
            if hm_k >= "15:00":
                # Mandatory `15:10` MIS square-off uses completed `14:45` bar close (last completed <= `15:10 - 15m`)
                xpx = round_nse_eq_tick(future_bars[k - 1][4])
                break
            if is_buy and bl_k <= sl_px:
                xpx = round_nse_eq_tick(sl_px)
                break
            if (not is_buy) and bh_k >= sl_px:
                xpx = round_nse_eq_tick(sl_px)
                break
            xpx = round_nse_eq_tick(bc_k)

    gross = ((xpx - lim_px) if is_buy else (lim_px - xpx)) * sh
    fees = compute_nse_mis_charges(lim_px, xpx, sh, sdir, True, True, 1.0)["total_cost_inr"]
    return {"filled": True, "net_pnl_inr": round(gross - fees, 2), "shares": sh}


def _simulate_book2_walkforward(
    conn: sqlite3.Connection,
    db_path: str,
    max_slots: int = 4,
    max_fills_day: int = 6,
    slot_cap_inr: float = 100000.0,
    capital_inr: float = 400000.0,
) -> Dict[str, Any]:
    """
    Expanding chronological walk-forward across all completed F&O 15m sessions:
      - Re-fits Qlib + Legacy models strictly <= session[di - 2] (1 full session embargo + 1 OOS).
      - Steps `BaselineEngine`, `ConsensusArbiter`, and the EXACT production
        `ConsensusArenaExecutionBridge` across every decision and reconciliation tick (`₹0.00` drift parity).
      - Computes uncensored 1-for-1 matched-opportunity cohort decomposition on `Ω_qlib` with permutation `p`-value.
    """
    fno_set = load_fno_eligible_set(conn)
    raw_by_t: Dict[str, List[Tuple[str, str, float, float, float, float, float]]] = defaultdict(list)
    for sym, dt_s, bo, bh, bl, bc, bv in conn.execute(
        "SELECT ticker, date, open, high, low, close, volume FROM ohlcv "
        "WHERE timeframe='15m' AND substr(date,12,5) >= '09:15' AND substr(date,12,5) <= '15:15' "
        "ORDER BY ticker, date ASC"
    ):
        if sym not in fno_set:
            continue
        bo, bh, bl, bc, bv = float(bo), float(bh), float(bl), float(bc), float(bv or 0.0)
        if (bo == 100.0 and bh == 102.0 and bl == 99.0 and bc == 101.5 and bv == 50000.0) or bo <= 0 or bc <= 0 or bh < bl:
            continue
        s = str(dt_s)[:19]
        raw_by_t[sym].append((s[:10], s[11:16], bo, bh, bl, bc, bv))

    bars_td: Dict[Tuple[str, str], List[Tuple[str, float, float, float, float, float]]] = {}
    day_tc: Dict[str, int] = defaultdict(int)
    for sym, rows in raw_by_t.items():
        prev_c = None
        by_d: Dict[str, Dict[str, Tuple[str, float, float, float, float, float]]] = defaultdict(dict)
        for d_s, hm, bo, bh, bl, bc, bv in rows:
            if prev_c is not None:
                lim = 0.25 if not by_d[d_s] else 0.18
                if not ((1.0 - lim) * prev_c <= bo <= (1.0 + lim) * prev_c and (1.0 - lim) * prev_c <= bc <= (1.0 + lim) * prev_c):
                    continue
            prev_c = bc
            by_d[d_s][hm] = (hm, bo, bh, bl, bc, bv)
        for d_s, slot_map in by_d.items():
            hms_sorted = sorted(slot_map.keys())
            if is_complete_nse_15m_session(hms_sorted):
                bars_td[(sym, d_s)] = [slot_map[hm] for hm in hms_sorted]
                day_tc[d_s] += 1

    vdays = sorted(d for d, c in day_tc.items() if c >= 60)
    if len(vdays) < 25:
        return {"error": f"Insufficient valid complete 15m sessions ({len(vdays)})"}

    oos_start_idx = 22
    strategies = [
        "0ML_PDH_SWEEP_SHORT",
        "QLIB_SOLO_2B_SHORT",
        "V3_1_PLAYBOOK_2B_SHORT",
        "V3_1_PLAYBOOK_2B_SYM",
        "V3_1_PLAYBOOK_2A_ORB_RS",
        "V3_1_COMBINED_2A_2B_SHORT",
    ]
    bridges: Dict[str, ConsensusArenaExecutionBridge] = {}
    day_curves: Dict[str, List[float]] = {s: [capital_inr] for s in strategies}
    for sname in strategies:
        b = ConsensusArenaExecutionBridge(
            session_id=f"audit_b2_{sname}",
            persistent_conn=conn,
            isolate_risk_ledger=True,
        )
        b.configure_arena_capital(capital_inr, MODE_DUAL_FUNDED_ARENA, reset_ledger=True)
        bridges[sname] = b

    # Decision timestamps `hm` evaluate completed `bar_hm = hm - 15m` in `09:30..12:30`
    decision_hms = [
        "09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15",
        "11:30", "11:45", "12:00", "12:15", "12:30", "12:45",
    ]
    reconcile_ticks = [
        "09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15",
        "11:30", "11:45", "12:00", "12:15", "12:30", "12:45",
        "13:00", "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00", "15:10",
    ]

    qf = QlibHorizonForecaster(model_dir=tempfile.gettempdir())
    lf = LegacyPayoffEstimator(model_dir=tempfile.gettempdir())
    q_art = None
    l_art = None
    last_fit_idx = -999
    uncensored_qlib_records: List[Dict[str, Any]] = []
    same_bar_reuses_detected = 0

    for di in range(oos_start_idx, len(vdays)):
        d_s = vdays[di]
        if q_art is None or (di - last_fit_idx) >= 15:
            cutoff_d = vdays[di - 2]
            q_art = qf.fit_book2_15m_causal(conn, max_train_date=cutoff_d)
            l_art = lf.fit_book2_independent_causal(conn, max_train_date=cutoff_d)
            last_fit_idx = di

        snaps_by_hm: Dict[str, Dict[str, Any]] = {}
        arbs_2b: Dict[str, Dict[str, Any]] = {}
        arbs_qsolo: Dict[str, List[Dict[str, Any]]] = {}
        arbs_2b_sym: Dict[str, Dict[str, Any]] = {}
        arbs_comb: Dict[str, Dict[str, Any]] = {}
        v3_2b_approved_keys: set = set()

        day_snap_cache: Dict[str, Any] = {}
        for hm in decision_hms:
            as_of_ts = f"{d_s} {hm}:00"
            snap = BaselineEngine.build_book2_15m_snapshot(conn, as_of_ts=as_of_ts, _session_cache=day_snap_cache)
            if not snap.get("items") or not snap.get("is_sniffer_window"):
                continue
            qf.score_book2_snapshot(snap, artifact=q_art)
            snaps_by_hm[hm] = snap
            arb2b = ConsensusArbiter.arbitrate_book2_15m_sniffer(
                snap, lf, l_art, slot_cap_inr=slot_cap_inr, enable_orb30_rs=False, enable_pdl_long=False
            )
            arbs_2b[hm] = arb2b
            for sig_ok in arb2b["approved_signals"]:
                v3_2b_approved_keys.add((hm, sig_ok["ticker"]))
            arbs_qsolo[hm] = [
                sig for sig in (arb2b["approved_signals"] + arb2b["abstained_signals"])
                if sig.get("playbook") == "SWEEP_REVERSAL"
                and sig.get("direction") == "SELL"
                and sig.get("abstain_reason") in (None, "LEGACY_LOW_WIN_PROB_ABSTAIN", "BELOW_8BPS_DISAGREEMENT_ADJUSTED_HURDLE")
            ]
            arbs_qsolo[hm].sort(key=lambda r: r.get("e_qlib_net_bps", 0.0), reverse=True)
            arbs_2b_sym[hm] = ConsensusArbiter.arbitrate_book2_15m_sniffer(
                snap, lf, l_art, slot_cap_inr=slot_cap_inr, enable_orb30_rs=False, enable_pdl_long=True
            )
            arbs_comb[hm] = ConsensusArbiter.arbitrate_book2_15m_sniffer(
                snap, lf, l_art, slot_cap_inr=slot_cap_inr, enable_orb30_rs=True, enable_pdl_long=False
            )

        # Uncensored 1-for-1 evaluation of EVERY candidate in `Ω_qlib` (zero slot/fill censoring)
        ref_bridge = bridges["V3_1_PLAYBOOK_2B_SHORT"]
        for hm, q_cands in arbs_qsolo.items():
            for sig in q_cands:
                adr_pct = float((sig.get("telemetry") or {}).get("atr_pct") or 2.0)
                m_per_sh, _, _ = ref_bridge.estimate_mis_margin_per_share(
                    instrument_key=sig.get("instrument_key", ""),
                    limit_px=float(sig["limit_entry_px"]),
                    direction=sig["direction"],
                    adr_pct=adr_pct,
                    margin_mode="CASH_1X",
                    mis_leverage_cap=1.0,
                    allow_broker_probe=False,
                )
                ev = _evaluate_uncensored_sniffer_opportunity(
                    sig=sig,
                    day_bars=bars_td.get((sig["ticker"], d_s), []),
                    decision_hm=hm,
                    slot_cap_inr=slot_cap_inr,
                    capital_inr=capital_inr,
                    margin_per_sh=m_per_sh,
                    rem_equity_budget=capital_inr,
                )
                uncensored_qlib_records.append({
                    "date": d_s,
                    "hm": hm,
                    "ticker": sig["ticker"],
                    "v3_1_approved": (hm, sig["ticker"]) in v3_2b_approved_keys,
                    "filled": ev["filled"],
                    "net_pnl_inr": ev["net_pnl_inr"],
                })

        # Step every strategy sequentially through the EXACT production `ConsensusArenaExecutionBridge`
        for sname in strategies:
            bridge = bridges[sname]
            for tick_hm in reconcile_ticks:
                dt_tick = datetime.strptime(f"{d_s} {tick_hm}:00", "%Y-%m-%d %H:%M:%S")
                bridge.reconcile_orders_and_positions(live_quotes={}, now_dt=dt_tick)
                snap = snaps_by_hm.get(tick_hm)
                if not snap or tick_hm >= "14:55":
                    continue
                if sname == "0ML_PDH_SWEEP_SHORT":
                    cands = []
                    for it in snap["items"]:
                        if it.get("sniffer_trigger") == "PDH_FAILED_SWEEP_SELL":
                            lim_px = round_nse_eq_tick(float(it["close"]) + 0.10 * float(it["atr_px"]))
                            ex_plan = ExitController.build_book2_sniffer_exit_plan(it, "SELL", lim_px)
                            cands.append({
                                "book": "BOOK2_INTRADAY_MIS_SNIFFER",
                                "ticker": it["ticker"],
                                "symbol": it["symbol"],
                                "instrument_key": it.get("instrument_key", ""),
                                "bar_dt": it["bar_dt"],
                                "direction": "SELL",
                                "signal_close_px": float(it["close"]),
                                "limit_entry_px": lim_px,
                                "stop_loss_px": ex_plan["stop_loss_px"],
                                "scheduled_exit_hm": "15:10",
                                "liq_1pct_bar_inr": float(it["liq_1pct_bar_inr"]),
                                "playbook": "0ML_PDH",
                                "telemetry": {"atr_pct": float(it.get("adr_pct") or 2.0)},
                            })
                elif sname == "QLIB_SOLO_2B_SHORT":
                    cands = arbs_qsolo.get(tick_hm, [])
                elif sname == "V3_1_PLAYBOOK_2B_SHORT":
                    cands = arbs_2b[tick_hm]["approved_signals"]
                elif sname == "V3_1_PLAYBOOK_2B_SYM":
                    cands = arbs_2b_sym[tick_hm]["approved_signals"]
                elif sname == "V3_1_PLAYBOOK_2A_ORB_RS":
                    cands = [s for s in arbs_comb[tick_hm]["approved_signals"] if s.get("playbook") == "ORB30_RS_CONTINUATION"]
                else:
                    cands = arbs_comb[tick_hm]["approved_signals"]

                if cands:
                    bridge.reserve_book2_pending_limit_orders(cands, now_dt=dt_tick, allow_broker_probe=False)

            acct_end = bridge.get_arena_accounting(now_dt=datetime.strptime(f"{d_s} 15:15:00", "%Y-%m-%d %H:%M:%S"))
            day_curves[sname].append(float(acct_end["current_equity_inr"]))

    out_summary: Dict[str, Any] = {
        "oos_window": f"{vdays[oos_start_idx]} .. {vdays[-1]}",
        "oos_sessions": len(vdays) - oos_start_idx,
        "execution_engine": "ConsensusArenaExecutionBridge_EXACT",
        "sim_vs_prod_execution_engine": "ConsensusArenaExecutionBridge_EXACT",
        "unrealistic_leverage_used": 1.0,
        "n_trials_logged": len(strategies) + 1,
        "strategies": {},
        "combined_playbook_breakdown": {},
        "matched_cohort_decomposition": {},
    }

    playbook_breakdown: Dict[str, List[float]] = defaultdict(list)
    for sname in strategies:
        bridge = bridges[sname]
        pos_b = bridge.get_positions_and_reservations(limit=None)
        closed_p = pos_b["closed_positions"]
        pnls = [float(p["net_pnl_inr"]) for p in closed_p]
        wins = sum(1 for p in pnls if p > 0)
        tot_net = sum(pnls)
        realized_b2 = float(pos_b["accounting"]["realized_pnl_inr"])
        assert abs(tot_net - realized_b2) <= 0.05, f"Book2 P&L mismatch for {sname}: {tot_net} vs {realized_b2}"
        curve = day_curves[sname]
        out_summary["strategies"][sname] = {
            "net_pnl_inr": round(tot_net, 2),
            "ret_pct": round(tot_net / capital_inr * 100.0, 2),
            "trades": len(pnls),
            "win_rate_pct": round(wins / max(1, len(pnls)) * 100.0, 1) if pnls else 0.0,
            "pf": _pf_from_pnls(pnls),
            "max_dd_pct": _max_dd_pct(curve),
        }
        if sname == "V3_1_COMBINED_2A_2B_SHORT":
            for p in closed_p:
                try:
                    pb = str((json.loads(p.get("details_json") or "{}")).get("playbook") or "SWEEP_REVERSAL")
                except Exception:
                    pb = "SWEEP_REVERSAL"
                playbook_breakdown[pb].append(float(p["net_pnl_inr"]))

        # Audit zero same-bar slot reuse across closed exit_time vs new pending order creation timestamps
        sid_b2 = pos_b["accounting"]["session_id"]
        max_slots = int(pos_b["accounting"]["book2_slots"]["max"])
        closed_ts_counts: Dict[str, int] = defaultdict(int)
        for p in closed_p:
            if p.get("exit_time"):
                closed_ts_counts[str(p["exit_time"])] += 1
        pend_rows = conn.execute(
            "SELECT created_at FROM consensus_v3_pending_orders WHERE session_id = ? AND book = 'BOOK2_INTRADAY_MIS_SNIFFER'",
            (sid_b2,),
        ).fetchall()
        created_ts_counts: Dict[str, int] = defaultdict(int)
        for pr in pend_rows:
            if pr[0]:
                created_ts_counts[str(pr[0])] += 1
        for ts_k, c_new in created_ts_counts.items():
            # At tick `ts_k`, open positions + c_new + closed_ts_counts[ts_k] must never exceed max_slots
            if closed_ts_counts.get(ts_k, 0) > 0:
                open_at_ts = sum(
                    1
                    for p in closed_p
                    if str(p.get("entry_time") or "") < ts_k and str(p.get("exit_time") or "9999") > ts_k
                )
                if (open_at_ts + c_new + closed_ts_counts[ts_k]) > max_slots:
                    same_bar_reuses_detected += 1

    out_summary["same_bar_slot_reuses"] = same_bar_reuses_detected

    for pb, pnls in playbook_breakdown.items():
        wins_pb = sum(1 for p in pnls if p > 0)
        out_summary["combined_playbook_breakdown"][pb] = {
            "trades": len(pnls),
            "win_rate_pct": round(wins_pb / max(1, len(pnls)) * 100.0, 1) if pnls else 0.0,
            "net_pnl_inr": round(sum(pnls), 2),
            "pf": _pf_from_pnls(pnls),
        }

    # Uncensored Matched-Opportunity Decomposition on `Ω_qlib`
    n_tot = len(uncensored_qlib_records)
    app_recs = [r for r in uncensored_qlib_records if r["v3_1_approved"]]
    rej_recs = [r for r in uncensored_qlib_records if not r["v3_1_approved"]]
    k_app = len(app_recs)
    m_rej = len(rej_recs)

    all_vals = [r["net_pnl_inr"] for r in uncensored_qlib_records]
    app_vals = [r["net_pnl_inr"] for r in app_recs]
    rej_vals = [r["net_pnl_inr"] for r in rej_recs]

    mean_all = (sum(all_vals) / n_tot) if n_tot else 0.0
    mean_app = (sum(app_vals) / k_app) if k_app else 0.0
    mean_rej = (sum(rej_vals) / m_rej) if m_rej else 0.0

    filled_all = [r["net_pnl_inr"] for r in uncensored_qlib_records if r["filled"]]
    filled_app = [r["net_pnl_inr"] for r in app_recs if r["filled"]]
    filled_rej = [r["net_pnl_inr"] for r in rej_recs if r["filled"]]
    f_mean_all = (sum(filled_all) / len(filled_all)) if filled_all else 0.0
    f_mean_app = (sum(filled_app) / len(filled_app)) if filled_app else 0.0
    f_mean_rej = (sum(filled_rej) / len(filled_rej)) if filled_rej else 0.0

    pure_skill_total = k_app * (mean_app - mean_all)
    vol_saving_total = m_rej * (-mean_all)
    raw_total_diff = sum(app_vals) - sum(all_vals)
    decomp_err = (pure_skill_total + vol_saving_total) - raw_total_diff

    p_value = 1.0
    if n_tot > 0 and 0 < k_app < n_tot:
        rng = random.Random(42)
        n_perm = 2000
        ge_cnt = 0
        for _ in range(n_perm):
            samp = rng.sample(all_vals, k_app)
            if (sum(samp) / k_app) >= mean_app - 1e-12:
                ge_cnt += 1
        p_value = round(ge_cnt / n_perm, 4)

    qlib_solo_net = out_summary["strategies"]["QLIB_SOLO_2B_SHORT"]["net_pnl_inr"]
    v3_2b_net = out_summary["strategies"]["V3_1_PLAYBOOK_2B_SHORT"]["net_pnl_inr"]
    v3_2b_trades = out_summary["strategies"]["V3_1_PLAYBOOK_2B_SHORT"]["trades"]
    stateful_delta = round(v3_2b_net - qlib_solo_net, 2)

    out_summary["matched_cohort_decomposition"] = {
        "uncensored_qlib_candidates_n": n_tot,
        "approved_candidates_k": k_app,
        "abstained_candidates_m": m_rej,
        "all_qlib_mean_net_pnl_inr": round(mean_all, 2),
        "approved_mean_net_pnl_inr": round(mean_app, 2),
        "abstained_mean_net_pnl_inr": round(mean_rej, 2),
        "filled_qlib_n": len(filled_all),
        "filled_approved_k": len(filled_app),
        "filled_abstained_m": len(filled_rej),
        "filled_qlib_mean_net_pnl_inr": round(f_mean_all, 2),
        "filled_approved_mean_net_pnl_inr": round(f_mean_app, 2),
        "filled_abstained_mean_net_pnl_inr": round(f_mean_rej, 2),
        "per_trade_selection_edge_vs_all_inr": round(mean_app - mean_all, 2),
        "approved_vs_abstained_spread_inr": round(mean_app - mean_rej, 2),
        "pure_selection_skill_total_inr": round(pure_skill_total, 2),
        "abstention_volume_saving_inr": round(vol_saving_total, 2),
        "decomposition_identity_error_inr": round(decomp_err, 6),
        "permutation_p_value": p_value,
        "stateful_portfolio_delta_vs_qlib_inr": stateful_delta,
        # Preserved UI-compatible summary keys
        "total_pdh_sweep_opportunities": n_tot,
        "0ml_mean_pnl_inr": round(mean_all, 2),
        "qlib_solo_net_pnl_inr": qlib_solo_net,
        "v3_1_2b_short_net_pnl_inr": v3_2b_net,
        "v3_1_2b_short_mean_pnl_inr": round(v3_2b_net / max(1, v3_2b_trades), 2) if v3_2b_trades else 0.0,
        "abstained_cohort_mean_pnl_inr": round(mean_rej, 2),
        "abstained_cohort_count": m_rej,
        "legacy_incremental_lift_inr": stateful_delta,
    }
    return out_summary


def _fit_v3_0_5feat_baseline(conn: sqlite3.Connection, cutoff: str) -> Dict[str, Any]:
    """Fits original V3.0 5-feature cross-sectional Ridge strictly <= cutoff for matched-cohort comparison."""
    fno_set = load_fno_eligible_set(conn)
    raw_1d: Dict[str, Dict[str, Tuple[float, float, float, float]]] = defaultdict(dict)
    for sym, dt_s, bo, bh, bl, bc in conn.execute(
        "SELECT ticker, date, open, high, low, close FROM ohlcv "
        "WHERE timeframe='1d' AND date >= '2018-01-01' AND substr(date,1,10) <= ? ORDER BY ticker, date ASC",
        (cutoff,),
    ):
        if sym in fno_set and float(bo) > 0 and float(bc) > 0 and float(bh) >= float(bl):
            raw_1d[sym][str(dt_s)[:10]] = (float(bo), float(bh), float(bl), float(bc))
    dcnt: Dict[str, int] = defaultdict(int)
    for dm in raw_1d.values():
        for d_s in dm:
            dcnt[d_s] += 1
    vdays = sorted(d for d, c in dcnt.items() if c >= 80)
    d2i = {d: i for i, d in enumerate(vdays)}
    feat_by_di: Dict[int, List[Dict[str, float]]] = defaultdict(list)
    for sym, dm in raw_1d.items():
        sl = []
        seg = 0
        for d_s in sorted(dm.keys()):
            if d_s not in d2i:
                continue
            bo, bh, bl, bc = dm[d_s]
            isp = bool(sl and (bo / sl[-1]["c"] > 1.40 or bo / sl[-1]["c"] < 0.65 or bc / sl[-1]["c"] > 1.45 or bc / sl[-1]["c"] < 0.60))
            if isp:
                seg = len(sl)
            sl.append({"di": d2i[d_s], "o": bo, "h": bh, "c": bc, "sp": isp, "segl": len(sl) - seg})
        L = len(sl)
        for k in range(255, L - 22, 5):
            r = sl[k]
            if r["segl"] < 255 or any(sl[j]["sp"] for j in range(k + 1, k + 22)):
                continue
            m12_1 = (sl[k - 20]["c"] / sl[k - 252]["c"] - 1.0) * 100.0
            m6_1 = (sl[k - 20]["c"] / sl[k - 126]["c"] - 1.0) * 100.0
            r20 = (r["c"] / sl[k - 20]["c"] - 1.0) * 100.0
            d60 = [(sl[j]["c"] / sl[j - 1]["c"] - 1.0) for j in range(k - 59, k + 1) if not sl[j]["sp"]]
            vol60 = (statistics.stdev(d60) * math.sqrt(252.0) * 100.0) if len(d60) >= 10 else 30.0
            hi252 = max(sl[j]["h"] for j in range(k - 251, k + 1))
            f20_pct = (sl[k + 21]["o"] - sl[k + 1]["o"]) / sl[k + 1]["o"] * 100.0
            feat_by_di[r["di"]].append({
                "m12_1": m12_1, "m6_1": m6_1, "sh12_1": m12_1 / max(5.0, vol60),
                "n52": r["c"] / max(1e-6, hi252), "pb20": -r20, "f20_pct": f20_pct,
            })
    Xq, yq = [], []
    for di in sorted(feat_by_di.keys()):
        grp = feat_by_di[di]
        if len(grp) < 40:
            continue
        mf = sum(x["f20_pct"] for x in grp) / len(grp)
        z1 = cs_zscore([x["m12_1"] for x in grp])
        z2 = cs_zscore([x["m6_1"] for x in grp])
        z3 = cs_zscore([x["sh12_1"] for x in grp])
        z4 = cs_zscore([x["n52"] for x in grp])
        z5 = cs_zscore([x["pb20"] for x in grp])
        for i, x in enumerate(grp):
            Xq.append([1.0, z1[i], z2[i], z3[i], z4[i], z5[i]])
            yq.append(x["f20_pct"] - mf)
    w = solve_ridge(Xq, yq, l2=3000.0) if Xq else [0.0, 0.35, 0.25, 0.35, 0.30, 0.15]
    rp = [sum(wi * vi for wi, vi in zip(w, row)) for row in Xq]
    oa, ob = fit_ols_1d(rp, yq) if Xq else (0.0, 1.0)
    return {"weights": w, "ols_intercept_pct": oa, "ols_slope": ob, "train_ew_20d_drift_bps": 45.0}


def _fit_rejected_9f_trial(conn: sqlite3.Connection, cutoff: str, l2_penalty: float = 4000.0) -> Dict[str, Any]:
    """Fits the audited-and-rejected 9-feature Book 1 candidate strictly <= cutoff so failed candidate trials remain logged."""
    from app.analytics.consensus_v3.qlib_horizon_forecaster import _spearman_rank_ic

    fno_set = load_fno_eligible_set(conn)
    raw_1d: Dict[str, Dict[str, Tuple[float, float, float, float, float]]] = defaultdict(dict)
    for sym, dt_s, bo, bh, bl, bc, bv in conn.execute(
        "SELECT ticker, date, open, high, low, close, volume FROM ohlcv "
        "WHERE timeframe='1d' AND date >= '2018-01-01' AND substr(date,1,10) <= ? ORDER BY ticker, date ASC",
        (cutoff,),
    ):
        if sym in fno_set and float(bo) > 0 and float(bc) > 0 and float(bh) >= float(bl):
            raw_1d[sym][str(dt_s)[:10]] = (float(bo), float(bh), float(bl), float(bc), float(bv or 0.0))
    dcnt: Dict[str, int] = defaultdict(int)
    for dm in raw_1d.values():
        for d_s in dm:
            dcnt[d_s] += 1
    vdays = sorted(d for d, c in dcnt.items() if c >= 80)
    d2i = {d: i for i, d in enumerate(vdays)}
    feat_by_di: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for sym, dm in raw_1d.items():
        bare = sym.replace(".NS", "").replace(".BO", "")
        sec = resolve_fno_sector(bare)
        sl = []
        seg = 0
        for d_s in sorted(dm.keys()):
            if d_s not in d2i:
                continue
            bo, bh, bl, bc, bv = dm[d_s]
            isp = bool(sl and (bo / sl[-1]["c"] > 1.40 or bo / sl[-1]["c"] < 0.65 or bc / sl[-1]["c"] > 1.45 or bc / sl[-1]["c"] < 0.60))
            if isp:
                seg = len(sl)
            sl.append({"di": d2i[d_s], "o": bo, "h": bh, "c": bc, "turn": bc * bv, "sp": isp, "segl": len(sl) - seg})
        L = len(sl)
        for k in range(255, L - 22, 5):
            r = sl[k]
            if r["segl"] < 255 or any(sl[j]["sp"] for j in range(k + 1, k + 22)):
                continue
            m12_1 = (sl[k - 20]["c"] / sl[k - 252]["c"] - 1.0) * 100.0
            m6m_raw = (sl[k - 6]["c"] / sl[k - 127]["c"] - 1.0) * 100.0
            r20 = (r["c"] / sl[k - 20]["c"] - 1.0) * 100.0
            d60 = [(sl[j]["c"] / sl[j - 1]["c"] - 1.0) for j in range(k - 59, k + 1) if not sl[j]["sp"]]
            vol60 = (statistics.stdev(d60) * math.sqrt(252.0) * 100.0) if len(d60) >= 10 else 30.0
            hi252 = max(sl[j]["h"] for j in range(k - 251, k + 1))
            on_sum, id_sum, up_t, dn_t, am_terms = 0.0, 0.0, 0.0, 0.0, []
            for j in range(k - 19, k + 1):
                if sl[j]["sp"] or sl[j]["o"] <= 0 or sl[j - 1]["c"] <= 0 or sl[j]["c"] <= 0:
                    continue
                on_sum += math.log(sl[j]["o"] / sl[j - 1]["c"])
                id_sum += math.log(sl[j]["c"] / sl[j]["o"])
                if sl[j]["c"] > sl[j - 1]["c"]:
                    up_t += sl[j]["turn"]
                elif sl[j]["c"] < sl[j - 1]["c"]:
                    dn_t += sl[j]["turn"]
                am_terms.append(abs(sl[j]["c"] / sl[j - 1]["c"] - 1.0) / max(1.0, sl[j]["turn"] / 1e7))
            pos60 = sum(1 for r1 in d60 if r1 > 0.0)
            neg60 = sum(1 for r1 in d60 if r1 < 0.0)
            f20_pct = (sl[k + 21]["o"] - sl[k + 1]["o"]) / sl[k + 1]["o"] * 100.0
            feat_by_di[r["di"]].append({
                "sector": sec, "m12_1": m12_1, "m6m_raw": m6m_raw, "sh12_1": m12_1 / max(5.0, vol60),
                "on_id": (on_sum - id_sum) * 100.0, "fip60": (pos60 - neg60) / max(1, len(d60)),
                "ud_vol": math.log((up_t + 1e7) / (dn_t + 1e7)), "n52": r["c"] / max(1e-6, hi252),
                "pb20": -r20, "low_am": -(sum(am_terms) / len(am_terms)) if am_terms else 0.0, "f20_pct": f20_pct,
            })
    by_di_rows: Dict[int, List[Tuple[List[float], float]]] = {}
    for di in sorted(feat_by_di.keys()):
        grp = feat_by_di[di]
        if len(grp) < 40:
            continue
        mf = sum(x["f20_pct"] for x in grp) / len(grp)
        sec_m: Dict[str, List[float]] = defaultdict(list)
        for x in grp:
            sec_m[x["sector"]].append(x["m6m_raw"])
        sec_avg = {s: (sum(vs) / len(vs) if len(vs) >= 2 else 0.0) for s, vs in sec_m.items()}
        zs = [
            cs_zscore([x["m12_1"] for x in grp]),
            cs_zscore([x["m6m_raw"] - sec_avg.get(x["sector"], 0.0) for x in grp]),
            cs_zscore([x["sh12_1"] for x in grp]),
            cs_zscore([x["on_id"] for x in grp]),
            cs_zscore([x["fip60"] for x in grp]),
            cs_zscore([x["ud_vol"] for x in grp]),
            cs_zscore([x["n52"] for x in grp]),
            cs_zscore([x["pb20"] for x in grp]),
            cs_zscore([x["low_am"] for x in grp]),
        ]
        by_di_rows[di] = [([1.0] + [zs[f][i] for f in range(9)], grp[i]["f20_pct"] - mf) for i in range(len(grp))]
    sdis = sorted(by_di_rows.keys())
    sp = int(0.80 * len(sdis))
    tr_dis = sdis[:sp]
    val_dis = [d for d in sdis[sp:] if d >= sdis[sp - 1] + 22] if sp > 0 else []
    X_tr = [r[0] for d in tr_dis for r in by_di_rows[d]]
    y_tr = [r[1] for d in tr_dis for r in by_di_rows[d]]
    X_val = [r[0] for d in val_dis for r in by_di_rows[d]]
    y_val = [r[1] for d in val_dis for r in by_di_rows[d]]
    w_tr = solve_ridge(X_tr, y_tr, l2=l2_penalty) if X_tr else [0.0] * 10
    vp = [sum(wi * vi for wi, vi in zip(w_tr, r)) for r in X_val]
    _, ob_v = fit_ols_1d(vp, y_val) if len(X_val) >= 50 else (0.0, 1.0)
    ic_v = _spearman_rank_ic(vp, y_val) if len(X_val) >= 50 else 0.0
    ols_b = max(0.35, min(1.50, 0.5 * max(0.0, ob_v) + 0.5 * 1.0))
    return {"weights": w_tr, "ols_intercept_pct": 0.0, "ols_slope": ols_b, "val_rank_ic": ic_v, "train_ew_20d_drift_bps": 45.0}


def run_full_empirical_audit(db_path: Optional[str] = None) -> Dict[str, Any]:
    import sys
    target_db = db_path or resolve_v3_db_path()
    ro_conn = _ro_sqlite(target_db)
    print("[AuditRunner] Copying clean F&O-181 1d+15m into indexed in-memory SQLite...", file=sys.stderr, flush=True)
    mem_conn = _build_indexed_fno_memory_conn(ro_conn)
    ro_conn.close()
    conn = mem_conn
    try:
        vdays, raw_1d = _load_daily_panel(conn)
        precomputed_b1 = _precompute_book1_daily_snapshots(vdays, raw_1d)
        qf = QlibHorizonForecaster(model_dir=tempfile.gettempdir())
        print(f"[AuditRunner] Loaded {len(vdays)} daily days. Running Exact-Bridge Book 1 Lockbox + Forward...", file=sys.stderr, flush=True)

        v30_2024 = _fit_v3_0_5feat_baseline(conn, "2024-11-25")
        v30_2026 = _fit_v3_0_5feat_baseline(conn, "2026-08-21")
        v31_5f_2024 = qf.fit_book1_20d_causal(conn, max_train_date="2024-11-25", l2_penalty=3000.0)
        v31_5f_2026 = qf.fit_book1_20d_causal(conn, max_train_date="2026-08-21", l2_penalty=3000.0)

        b1_l2_trials = [3000.0, 4000.0, 6000.0]
        b1_lockbox_res = {
            "ew_benchmark": _simulate_book1_window(conn, vdays, raw_1d, "2025-01-01", "2026-11-27", "EW_BENCHMARK", precomputed_snaps=precomputed_b1),
            "published_12_1_mom": _simulate_book1_window(conn, vdays, raw_1d, "2025-01-01", "2026-11-27", "PUBLISHED_12_1_MOM", execution_mode=MODE_DUAL_FUNDED_ARENA, precomputed_snaps=precomputed_b1),
            "v3_0_5feat_l2_3000": _simulate_book1_window(conn, vdays, raw_1d, "2025-01-01", "2026-11-27", "QLIB_5F", qlib_artifact=v30_2024, execution_mode=MODE_DUAL_FUNDED_ARENA, precomputed_snaps=precomputed_b1),
            "v3_1_5f_shrunk_l2_3000": _simulate_book1_window(conn, vdays, raw_1d, "2025-01-01", "2026-11-27", "QLIB_5F_SHRUNK", qlib_artifact=v31_5f_2024, execution_mode=MODE_DUAL_FUNDED_ARENA, precomputed_snaps=precomputed_b1),
            "v3_1_5f_cnc_only_100pct": _simulate_book1_window(conn, vdays, raw_1d, "2025-01-01", "2026-11-27", "QLIB_5F_SHRUNK", qlib_artifact=v31_5f_2024, execution_mode=MODE_BOOK1_SWING_CNC, precomputed_snaps=precomputed_b1),
        }
        b1_fwd_res = {
            "ew_benchmark": _simulate_book1_window(conn, vdays, raw_1d, "2026-09-25", "2026-11-27", "EW_BENCHMARK", precomputed_snaps=precomputed_b1),
            "published_12_1_mom": _simulate_book1_window(conn, vdays, raw_1d, "2026-09-25", "2026-11-27", "PUBLISHED_12_1_MOM", execution_mode=MODE_DUAL_FUNDED_ARENA, precomputed_snaps=precomputed_b1),
            "v3_0_5feat_l2_3000": _simulate_book1_window(conn, vdays, raw_1d, "2026-09-25", "2026-11-27", "QLIB_5F", qlib_artifact=v30_2026, execution_mode=MODE_DUAL_FUNDED_ARENA, precomputed_snaps=precomputed_b1),
            "v3_1_5f_shrunk_l2_3000": _simulate_book1_window(conn, vdays, raw_1d, "2026-09-25", "2026-11-27", "QLIB_5F_SHRUNK", qlib_artifact=v31_5f_2026, execution_mode=MODE_DUAL_FUNDED_ARENA, precomputed_snaps=precomputed_b1),
            "v3_1_5f_cnc_only_100pct": _simulate_book1_window(conn, vdays, raw_1d, "2026-09-25", "2026-11-27", "QLIB_5F_SHRUNK", qlib_artifact=v31_5f_2026, execution_mode=MODE_BOOK1_SWING_CNC, precomputed_snaps=precomputed_b1),
        }

        val_ic_2024 = {"v3_1_5f_shrunk_l2_3000": v31_5f_2024.get("val_rank_ic")}
        val_ic_2026 = {"v3_1_5f_shrunk_l2_3000": v31_5f_2026.get("val_rank_ic")}
        for l2 in b1_l2_trials:
            a24_9f = _fit_rejected_9f_trial(conn, "2024-11-25", l2_penalty=l2)
            a26_9f = _fit_rejected_9f_trial(conn, "2026-08-21", l2_penalty=l2)
            key = f"v3_1_rejected_9f_l2_{int(l2)}"
            val_ic_2024[key] = a24_9f.get("val_rank_ic")
            val_ic_2026[key] = a26_9f.get("val_rank_ic")
            b1_lockbox_res[key] = _simulate_book1_window(conn, vdays, raw_1d, "2025-01-01", "2026-11-27", "QLIB_9F", qlib_artifact=a24_9f, execution_mode=MODE_DUAL_FUNDED_ARENA, precomputed_snaps=precomputed_b1)
            b1_fwd_res[key] = _simulate_book1_window(conn, vdays, raw_1d, "2026-09-25", "2026-11-27", "QLIB_9F", qlib_artifact=a26_9f, execution_mode=MODE_DUAL_FUNDED_ARENA, precomputed_snaps=precomputed_b1)

        print("[AuditRunner] Running Exact-Bridge Book 2 Expanding Walk-Forward + Uncensored Decomposition...", file=sys.stderr, flush=True)
        b2_wf = _simulate_book2_walkforward(conn, target_db)

        return {
            "generated_at": datetime.now().isoformat(),
            "sim_vs_prod_execution_engine": "ConsensusArenaExecutionBridge_EXACT",
            "book1_audit": {
                "n_trials_logged": 2 + len(b1_l2_trials),
                "selected_champion": "v3_1_5f_shrunk_l2_3000",
                "execution_engine": "ConsensusArenaExecutionBridge_EXACT",
                "primary_execution_mode": MODE_DUAL_FUNDED_ARENA,
                "lockbox_2025_2026": b1_lockbox_res,
                "post_sept_forward_2026": b1_fwd_res,
                "sample_val_rank_ic_2024": val_ic_2024,
                "sample_val_rank_ic_2026": val_ic_2026,
            },
            "book2_audit": b2_wf,
        }
    finally:
        conn.close()


if __name__ == "__main__":
    summary = run_full_empirical_audit()
    print(json.dumps(summary, indent=2))
