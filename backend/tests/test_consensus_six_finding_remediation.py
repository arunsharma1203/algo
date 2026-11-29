import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.analytics.calibration import ProbabilityCalibrator
from app.analytics.consensus_learning_engine import ConsensusLearningEngine
from app.analytics.consensus_meta_feature_extractor import ConsensusMetaFeatureExtractor
from app.analytics.consensus_scanner import ConsensusScanner
from app.analytics.consensus_tracker import ConsensusTracker
from app.analytics.consensus_v3.arena_execution_bridge import (
    MODE_DUAL_FUNDED_ARENA,
    ConsensusArenaExecutionBridge,
)
from app.analytics.consensus_v3.baseline_engine import BaselineEngine
from app.analytics.consensus_v3.empirical_audit_runner import (
    _evaluate_uncensored_sniffer_opportunity,
    _simulate_book1_window,
    _load_daily_panel,
)
from app.analytics.consensus_v3.legacy_payoff_estimator import LegacyPayoffEstimator
from app.analytics.consensus_v3.math_and_costs import (
    compute_nse_mis_charges,
    is_complete_nse_15m_session,
)
from app.analytics.consensus_v3.qlib_horizon_forecaster import QlibHorizonForecaster
from app.analytics.fno_engine import (
    fetch_nse_option_chain,
    is_fno_cache_row_fresh,
    normalize_ist_ts,
)
from app.data.historical_data_layer import HistoricalDataLayer
from app.qlib_engine.model_registry import QlibModelIntegrityError, QlibModelRegistry


def _seed_remediation_fno_db(db_path: str, num_tickers: int = 85) -> None:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("CREATE TABLE fno_universe_cache (symbol TEXT PRIMARY KEY);")
    cur.execute("CREATE TABLE ohlcv (ticker TEXT, date TEXT, timeframe TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL);")
    tickers = [f"FNO{i:02d}.NS" for i in range(1, num_tickers + 1)]
    cur.executemany("INSERT INTO fno_universe_cache (symbol) VALUES (?)", [(t.replace(".NS", ""),) for t in tickers])

    base_dt = datetime(2026, 10, 1)
    day_list = [(base_dt + timedelta(days=k)).strftime("%Y-%m-%d") for k in range(22)]
    hms = [(datetime(2026, 1, 1, 9, 15) + timedelta(minutes=15 * i)).strftime("%H:%M") for i in range(25)]
    rows = []
    for idx_t, sym in enumerate(tickers):
        px = 500.0 + idx_t * 5.0
        for di, d_s in enumerate(day_list):
            for bi, hm in enumerate(hms):
                bo = px + bi * 0.25 + (di % 3) * 1.2
                bh = bo * 1.012
                bl = bo * 0.992
                bc = bo * 1.001
                bv = 250000.0
                if di == 18 and hm == "10:15" and idx_t < 6:
                    bh = bo * 1.032
                    bl = bo * 0.994
                    bc = bo * 0.995
                    bv = 950000.0
                rows.append((sym, f"{d_s} {hm}:00", "15m", bo, bh, bl, bc, bv))
    cur.executemany("INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


class TestConsensusSixFindingRemediation(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp_dir, "remediation.db")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    @staticmethod
    def _all_25_hms():
        out = []
        t = datetime(2026, 1, 1, 9, 15)
        for _ in range(25):
            out.append(t.strftime("%H:%M"))
            t += timedelta(minutes=15)
        return out

    # ── Finding #1: Incomplete intraday sessions converted into daily candles ───────────────
    def test_01_incomplete_sessions_rejected_and_corrupt_rollups_purged(self):
        self.assertTrue(is_complete_nse_15m_session(self._all_25_hms()))
        self.assertTrue(is_complete_nse_15m_session([f"2026-11-26T{hm}:00+05:30" for hm in self._all_25_hms()]))
        self.assertTrue(is_complete_nse_15m_session([h for h in self._all_25_hms() if h != "12:30"]))  # 24 bars w/ open & close
        self.assertFalse(is_complete_nse_15m_session(self._all_25_hms()[:20]))  # missing close 15:15
        self.assertFalse(is_complete_nse_15m_session(self._all_25_hms()[1:]))   # missing open 09:15
        self.assertFalse(is_complete_nse_15m_session(["14:15", "14:30", "14:45", "15:00", "15:15"]))  # Muhurat 5-bar

        with patch("app.data.historical_data_layer.get_db_path", return_value=self.db_path):
            HistoricalDataLayer.init_schema()
            conn = sqlite3.connect(self.db_path)
            conn.execute("CREATE TABLE IF NOT EXISTS fno_universe_cache (symbol TEXT PRIMARY KEY);")
            conn.execute("INSERT OR REPLACE INTO fno_universe_cache VALUES ('RELIANCE');")

            # Seed 1 authoritative yfinance row + 3 corrupt upstox_15m_eod_rollup rows + 1 complete 25-bar session + partial sessions
            conn.execute(
                "INSERT INTO ohlcv (ticker, date, open, high, low, close, volume, timeframe, source) "
                "VALUES ('RELIANCE.NS', '2026-09-24', 1000.0, 1015.0, 995.0, 1010.0, 500000, '1d', 'yfinance')"
            )
            for bad_d in ("2026-10-06", "2026-10-07", "2026-11-08"):
                conn.execute(
                    "INSERT INTO ohlcv (ticker, date, open, high, low, close, volume, timeframe, source) "
                    "VALUES ('RELIANCE.NS', ?, 1020.0, 1025.0, 1015.0, 1022.0, 10000, '1d', 'upstox_15m_eod_rollup')",
                    (bad_d,),
                )

            # 2026-10-06: only 15 bars (incomplete)
            for hm in self._all_25_hms()[:15]:
                conn.execute(
                    "INSERT INTO ohlcv (ticker, date, open, high, low, close, volume, timeframe, source) "
                    "VALUES ('RELIANCE.NS', ?, 1020.0, 1025.0, 1015.0, 1022.0, 1000, '15m', 'upstox')",
                    (f"2026-10-06 {hm}:00",),
                )
            # 2026-11-08: Diwali Muhurat 5 bars (incomplete)
            for hm in ("14:15", "14:30", "14:45", "15:00", "15:15"):
                conn.execute(
                    "INSERT INTO ohlcv (ticker, date, open, high, low, close, volume, timeframe, source) "
                    "VALUES ('RELIANCE.NS', ?, 1030.0, 1035.0, 1028.0, 1034.0, 500, '15m', 'upstox')",
                    (f"2026-11-08 {hm}:00",),
                )
            # 2026-11-26: complete 25-bar regular session (must survive & roll up)
            for idx_h, hm in enumerate(self._all_25_hms()):
                conn.execute(
                    "INSERT INTO ohlcv (ticker, date, open, high, low, close, volume, timeframe, source) "
                    "VALUES ('RELIANCE.NS', ?, ?, ?, ?, ?, 20000, '15m', 'upstox')",
                    (f"2026-11-26 {hm}:00", 1100.0 + idx_h, 1105.0 + idx_h, 1098.0 + idx_h, 1102.0 + idx_h),
                )
            conn.commit()
            conn.close()

            res = HistoricalDataLayer.rollup_completed_sessions_from_15m(
                db_path=self.db_path,
                min_bars_per_session=20,  # even if caller passes 20, >= 24 + open/close is strictly enforced!
                now_dt=datetime(2026, 11, 27, 10, 0, 0),
            )
            self.assertEqual(res["incomplete_rollup_rows_purged"], 3)
            self.assertEqual(res["rows_inserted"], 1)

            c2 = sqlite3.connect(self.db_path)
            rem = c2.execute("SELECT date, source FROM ohlcv WHERE timeframe='1d' ORDER BY date ASC").fetchall()
            c2.close()
            self.assertEqual(rem, [("2026-09-24", "yfinance"), ("2026-11-26", "upstox_15m_eod_rollup")])

        # Regression: valid complete pre-2026-09-24 rollup row (`2026-09-22`) must be preserved in Book 1 snapshot
        b1_roll_db = os.path.join(self.tmp_dir, "b1_roll.db")
        cr = sqlite3.connect(b1_roll_db)
        cr.execute("CREATE TABLE fno_universe_cache (symbol TEXT PRIMARY KEY);")
        cr.execute("CREATE TABLE ohlcv (ticker TEXT, date TEXT, timeframe TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, source TEXT);")
        tks = [f"FNO{i:02d}.NS" for i in range(1, 86)]
        cr.executemany("INSERT INTO fno_universe_cache VALUES (?)", [(t.replace(".NS", ""),) for t in tks])
        b1_seed = []
        d0 = datetime(2025, 11, 1)
        for k in range(326):
            ds = (d0 + timedelta(days=k)).strftime("%Y-%m-%d")
            if ds > "2026-09-22":
                break
            src = "upstox_15m_eod_rollup" if ds == "2026-09-22" else "yfinance"
            for ti in range(1, 86):
                px = 500.0 + k * 0.4 + ti * 0.5
                b1_seed.append((f"FNO{ti:02d}.NS", ds, "1d", px, px + 4.0, px - 2.0, px + 1.0, 250000.0, src))
        # Seed complete 25-bar 15m session for 2026-09-22
        for hm in self._all_25_hms():
            for ti in range(1, 86):
                px = 630.0 + ti * 0.5
                b1_seed.append((f"FNO{ti:02d}.NS", f"2026-09-22 {hm}:00", "15m", px, px + 2.0, px - 1.0, px + 0.5, 10000.0, "upstox"))
        cr.executemany("INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", b1_seed)
        cr.commit()
        snap_roll = BaselineEngine.build_book1_20d_snapshot(cr, as_of_date="2026-09-23")
        cr.close()
        self.assertEqual(snap_roll["as_of_date"], "2026-09-22")
        self.assertGreater(len(snap_roll["candidates"]), 0)

    # ── Finding #2: Candle completion & historical model cutoffs ───────────────────────────
    def test_02_candle_completion_and_historical_model_cutoff_gates(self):
        _seed_remediation_fno_db(self.db_path, num_tickers=85)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row

        # Corrupt forming bar 10:15:00 with absurd spike; at decision_ts=10:15:00 completed cutoff is 10:00:00!
        conn.execute(
            "UPDATE ohlcv SET open = 9999.0, high = 9999.0, close = 9999.0 "
            "WHERE ticker = 'FNO01.NS' AND timeframe = '15m' AND date = '2026-10-19 10:15:00'"
        )
        conn.commit()

        snap_1015 = BaselineEngine.build_book2_15m_snapshot(conn, as_of_ts="2026-10-19 10:15:00")
        self.assertEqual(snap_1015["bar_hm"], "10:00")
        self.assertEqual(snap_1015["completed_bar_ts"], "2026-10-19 10:00:00")

        snap_1030 = BaselineEngine.build_book2_15m_snapshot(conn, as_of_ts="2026-10-19 10:30:00")
        self.assertEqual(snap_1030["bar_hm"], "10:15")

        # Daily pre-close cutoff in Book 1 historical replay (`10:15:00` must exclude `2026-10-19` EOD!)
        # Seed 270+ 1d bars across 85 F&O symbols up through 2026-10-19
        b1_rows = []
        base_d = datetime(2025, 10, 1)
        for k in range(390):
            ds = (base_d + timedelta(days=k)).strftime("%Y-%m-%d")
            if ds > "2026-10-19":
                break
            for ti in range(1, 86):
                b1_rows.append((f"FNO{ti:02d}.NS", ds, "1d", 500.0 + k, 505.0 + k, 495.0 + k, 501.0 + k, 300000.0))
        conn.executemany("INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?, ?, ?)", b1_rows)
        conn.commit()

        snap_b1_am = BaselineEngine.build_book1_20d_snapshot(conn, as_of_date="2026-10-19 10:15:00")
        self.assertLess(snap_b1_am["as_of_date"], "2026-10-19")

        # ConsensusScanner timed anchor filter excludes forming 10:15 bar at 10:20
        with patch("app.analytics.consensus_scanner.get_db_path", return_value=self.db_path):
            anchor = ConsensusScanner.evaluate_timed_anchor_filter(
                ticker="FNO01.NS",
                direction="BUY",
                current_price=501.0,
                eval_time=datetime(2026, 10, 19, 10, 20, 0),
            )
            self.assertNotIn("9999", str(anchor))

        # Historical model cutoff gate: future-trained production manifest must trigger causal refit WITHOUT mutating disk JSON
        m_dir = os.path.join(self.tmp_dir, "models_v3")
        qf = QlibHorizonForecaster(model_dir=m_dir)
        lf = LegacyPayoffEstimator(model_dir=m_dir)
        # Write manifest claiming max_train_date = 2026-10-20 onto disk
        prod_q = qf.ensure_models_ready(conn, max_train_date="2026-10-20")
        with open(qf._book1_path(), "w", encoding="utf-8") as f:
            json.dump(prod_q["book1"], f)
        with open(qf._book2_path(), "w", encoding="utf-8") as f:
            json.dump(prod_q["book2"], f)
        prod_l = lf.fit_book2_independent_causal(conn, max_train_date="2026-10-20")
        with open(lf._book2_path(), "w", encoding="utf-8") as f:
            json.dump(prod_l, f)

        # Replay at 2026-10-18 (< 2026-10-20): must return causal artifact <= 2026-10-17 and preserve disk 2026-10-20 manifest!
        q_replay = qf.ensure_models_ready(conn, as_of_date="2026-10-18")
        l_replay = lf.ensure_ready(conn, as_of_date="2026-10-18")
        self.assertLess(q_replay["book1"]["max_train_date"], "2026-10-18")
        self.assertLess(q_replay["book2"]["max_train_date"], "2026-10-18")
        self.assertLess(l_replay["max_train_date"], "2026-10-18")
        with open(qf._book2_path(), "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["max_train_date"], "2026-10-20")

        # QlibModelRegistry cutoff violation test against real active SWING manifest
        with self.assertRaises(QlibModelIntegrityError) as ctx:
            QlibModelRegistry.load_active_model("SWING", as_of_date="2026-09-01")
        self.assertIn("HISTORICAL_MODEL_CUTOFF_VIOLATION", str(ctx.exception))
        conn.close()

    # ── Finding #3: Exact Research-to-Prod Parity + Zero Same-Bar Slot Reuse ───────────────
    def test_03_exact_sim_vs_prod_parity_and_zero_same_bar_slot_reuse(self):
        _seed_remediation_fno_db(self.db_path, num_tickers=85)
        # Seed 280+ daily bars for Book 1 across FNO01..FNO85
        conn = sqlite3.connect(self.db_path)
        b1_rows = []
        base_d = datetime(2025, 10, 1)
        for k in range(385):
            ds = (base_d + timedelta(days=k)).strftime("%Y-%m-%d")
            if ds > "2026-10-22":
                break
            for ti in range(1, 86):
                px = 500.0 + k * (0.3 + 0.02 * (ti % 5))
                b1_rows.append((f"FNO{ti:02d}.NS", ds, "1d", px, px + 4.0, px - 3.0, px + 1.0, 250000.0))
        conn.executemany("INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?, ?, ?)", b1_rows)
        conn.commit()

        # 1. Book-1 exact bridge vs _simulate_book1_window parity check
        vdays, raw_1d = _load_daily_panel(conn)
        qf = QlibHorizonForecaster(model_dir=self.tmp_dir)
        art = qf.fit_book1_20d_causal(conn, max_train_date=vdays[262])
        res_sim = _simulate_book1_window(
            conn, vdays, raw_1d, vdays[265], vdays[290],
            "QLIB_5F_SHRUNK", qlib_artifact=art, capital_inr=400000.0, execution_mode=MODE_DUAL_FUNDED_ARENA
        )
        self.assertEqual(res_sim["execution_engine"], "ConsensusArenaExecutionBridge_EXACT")
        self.assertEqual(res_sim["execution_mode"], MODE_DUAL_FUNDED_ARENA)
        self.assertGreater(res_sim["days"], 20)

        # Direct production bridge shadow run must match `_simulate_book1_window` to ₹0.00 drift
        from app.analytics.consensus_v3.empirical_audit_runner import _precompute_book1_daily_snapshots
        from app.analytics.consensus_v3.consensus_arbiter import ConsensusArbiter
        from app.analytics.consensus_v3.math_and_costs import compute_nse_cnc_charges

        snap_by_di, _ = _precompute_book1_daily_snapshots(vdays, raw_1d)
        prod_bridge = ConsensusArenaExecutionBridge(
            session_id="prod_shadow_verify_b1", persistent_conn=conn, isolate_risk_ledger=True
        )
        prod_bridge.configure_arena_capital(400000.0, MODE_DUAL_FUNDED_ARENA, reset_ledger=True)
        b1_slot = float(prod_bridge.get_arena_accounting()["book1_slots"]["slot_cap_inr"])
        eval_indices = [i for i, d in enumerate(vdays) if vdays[265] <= d <= vdays[290] and i >= 260 and i + 1 < len(vdays)]
        for di in eval_indices:
            next_d = vdays[di + 1]
            bsnap = snap_by_di[di]
            snap_copy = {
                "as_of_date": bsnap["as_of_date"],
                "universe_count": bsnap["universe_count"],
                "macro_shield": dict(bsnap["macro_shield"]),
                "candidates": [dict(c) for c in bsnap["candidates"]],
            }
            qf.score_book1_snapshot(snap_copy, artifact=art)
            arb_b1 = ConsensusArbiter.arbitrate_book1_20d_rebalance(snap_copy, slot_cap_inr=b1_slot, check_live_finbert=False)
            dt_open = datetime.strptime(f"{next_d} 09:20:00", "%Y-%m-%d %H:%M:%S")
            dt_eod = datetime.strptime(f"{next_d} 15:35:00", "%Y-%m-%d %H:%M:%S")
            prod_bridge.execute_book1_scheduled_rebalance(snap_copy, arb_b1, force=False, now_dt=dt_open, live_quotes={})
            prod_bridge.reconcile_orders_and_positions(live_quotes={}, now_dt=dt_eod)
        fin_d = vdays[eval_indices[-1] + 1]
        acct_fin = prod_bridge.get_arena_accounting(now_dt=datetime.strptime(f"{fin_d} 15:35:00", "%Y-%m-%d %H:%M:%S"))
        pos_b = prod_bridge.get_positions_and_reservations(limit=None)
        exit_drag = sum(
            compute_nse_cnc_charges(float(op["entry_price"]), float(op["current_price"] or op["entry_price"]), int(op["shares"]), True, 1.0)["total_cost_inr"]
            for op in pos_b["open_positions"]
        )
        prod_net_pnl = round(float(acct_fin["current_equity_inr"]) - 400000.0 - exit_drag, 2)
        self.assertEqual(res_sim["net_pnl_inr"], prod_net_pnl)
        self.assertEqual(res_sim["closed_trades"], len(pos_b["closed_positions"]))

        # Verify `_session_cache` Book-2 snapshot optimization has exact bit-for-bit parity
        sc_p: Dict[str, Any] = {}
        snap_1030_c = BaselineEngine.build_book2_15m_snapshot(conn, as_of_ts="2026-10-19 10:30:00", _session_cache=sc_p)
        snap_1030_u = BaselineEngine.build_book2_15m_snapshot(conn, as_of_ts="2026-10-19 10:30:00", _session_cache=None)
        snap_1045_c = BaselineEngine.build_book2_15m_snapshot(conn, as_of_ts="2026-10-19 10:45:00", _session_cache=sc_p)
        snap_1045_u = BaselineEngine.build_book2_15m_snapshot(conn, as_of_ts="2026-10-19 10:45:00", _session_cache=None)
        self.assertGreater(len(snap_1030_c["items"]), 0)
        self.assertEqual(snap_1030_c, snap_1030_u)
        self.assertEqual(snap_1045_c, snap_1045_u)

        # 2. Zero Same-Bar Slot Reuse on ₹1,00,000 DUAL_FUNDED_CASH_ARENA (max 2 Book-2 slots):
        # Fill 2 slots at 10:00 bar; FNO01 hits SL on 10:15 completed bar closed at 10:30:00 ->
        # reserve_book2_pending_limit_orders at 10:30:00 must NOT reuse that closed slot yet (`0` orders)!
        # At 10:45:00 (next sweep), that slot opens cleanly (`1` order)!
        conn.execute(
            "UPDATE ohlcv SET open = 995.0, high = 1005.0, low = 994.0, close = 999.0 "
            "WHERE ticker IN ('FNO01.NS', 'FNO02.NS') AND timeframe = '15m' AND date = '2026-10-19 10:15:00'"
        )
        # Make FNO01 hit SL = 1004.0 during 10:15 bar, while FNO02 stays OPEN below 1004.0!
        conn.execute(
            "UPDATE ohlcv SET high = 1006.0 WHERE ticker = 'FNO01.NS' AND timeframe = '15m' AND date = '2026-10-19 10:15:00'"
        )
        conn.execute(
            "UPDATE ohlcv SET high = 1001.5 WHERE ticker = 'FNO02.NS' AND timeframe = '15m' AND date = '2026-10-19 10:15:00'"
        )
        conn.commit()
        conn.close()

        bridge = ConsensusArenaExecutionBridge(db_path=self.db_path, session_id="slot_reuse_test")
        bridge.configure_arena_capital(100000.0, MODE_DUAL_FUNDED_ARENA, reset_ledger=True)
        sigs_t0 = [
            {
                "book": "BOOK2_INTRADAY_MIS_SNIFFER", "ticker": f"FNO0{i}.NS", "symbol": f"FNO0{i}",
                "instrument_key": f"NSE_EQ|INE00{i}", "bar_dt": "2026-10-19 10:00:00",
                "direction": "SELL", "signal_close_px": 996.0, "limit_entry_px": 1000.0,
                "stop_loss_px": 1004.0, "scheduled_exit_hm": "15:10", "liq_1pct_bar_inr": 500000.0,
            }
            for i in (1, 2)
        ]
        c0 = bridge.reserve_book2_pending_limit_orders(sigs_t0, now_dt=datetime(2026, 10, 19, 10, 15, 0), allow_broker_probe=False)
        self.assertEqual(len(c0), 2)

        # At 10:30:00: both filled in 10:15 bar and FNO01 immediately closed via STRUCTURAL_STOP_HIT at 10:30:00
        rec = bridge.reconcile_orders_and_positions(live_quotes={}, now_dt=datetime(2026, 10, 19, 10, 30, 0))
        self.assertEqual(rec["filled"], 2)
        self.assertEqual(rec["closed"], 1)

        sig_rep = [{
            "book": "BOOK2_INTRADAY_MIS_SNIFFER", "ticker": "FNO03.NS", "symbol": "FNO03",
            "instrument_key": "NSE_EQ|INE003", "bar_dt": "2026-10-19 10:15:00",
            "direction": "SELL", "signal_close_px": 996.0, "limit_entry_px": 1000.0,
            "stop_loss_px": 1004.0, "scheduled_exit_hm": "15:10", "liq_1pct_bar_inr": 500000.0,
        }]
        # At EXACT same timestamp 10:30:00 AND within same 15m sweep slot 10:30:02: must be BLOCKED (0 orders)!
        same_bar = bridge.reserve_book2_pending_limit_orders(sig_rep, now_dt=datetime(2026, 10, 19, 10, 30, 0), allow_broker_probe=False)
        self.assertEqual(len(same_bar), 0)
        same_slot_skew = bridge.reserve_book2_pending_limit_orders(sig_rep, now_dt=datetime(2026, 10, 19, 10, 30, 2), allow_broker_probe=False)
        self.assertEqual(len(same_slot_skew), 0)
        # On NEXT bar 10:45:00: freed slot becomes available!
        next_bar = bridge.reserve_book2_pending_limit_orders(sig_rep, now_dt=datetime(2026, 10, 19, 10, 45, 0), allow_broker_probe=False)
        self.assertEqual(len(next_bar), 1)

    # ── Finding #4: F&O Timestamp Normalization & Freshness Gate ───────────────────────────
    def test_04_fno_timestamp_normalization_dual_bounds_and_per_symbol_cache(self):
        self.assertEqual(normalize_ist_ts("2026-11-27T10:05:00+05:30"), "2026-11-27 10:05:00")
        self.assertTrue(is_fno_cache_row_fresh("2026-11-27T10:05:00", "2026-11-27 10:30:00", max_age_seconds=1800, freshness_state="FRESH"))
        self.assertFalse(is_fno_cache_row_fresh("2026-11-27T08:00:00", "2026-11-27 10:30:00", max_age_seconds=1800, freshness_state="FRESH"))
        self.assertFalse(is_fno_cache_row_fresh("2026-11-27T10:25:00", "2026-11-27 10:30:00", max_age_seconds=1800, freshness_state="UNAVAILABLE"))

        _seed_remediation_fno_db(self.db_path, num_tickers=85)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS fno_option_chain_cache "
            "(symbol TEXT PRIMARY KEY, pcr REAL, bias TEXT, buildup TEXT, spot_price REAL, max_pain REAL, call_walls TEXT, put_walls TEXT, fetched_at TEXT, freshness_state TEXT);"
        )
        # Insert 3 rows: FNO01 has ISO-'T' fresh at 10:20, FNO02 has stale yesterday, FNO03 has UNAVAILABLE fresh
        conn.execute("INSERT INTO fno_option_chain_cache VALUES ('FNO01', 1.42, 'BULLISH', 'LONG BUILDUP', 500, 500, '[]', '[]', '2026-10-19T10:20:00+05:30', 'FRESH')")
        conn.execute("INSERT INTO fno_option_chain_cache VALUES ('FNO02', 0.55, 'BEARISH', 'SHORT BUILDUP', 515, 515, '[]', '[]', '2026-10-18T14:00:00', 'FRESH')")
        conn.execute("INSERT INTO fno_option_chain_cache VALUES ('FNO03', 0.88, 'NEUTRAL', 'UNAVAILABLE', 530, 530, '[]', '[]', '2026-10-19 10:20:00', 'UNAVAILABLE')")
        conn.commit()

        # Previously '2026-10-19T10:20:00' <= '2026-10-19 10:30:00' evaluated FALSE in ASCII! Now it MUST match!
        snap = BaselineEngine.build_book2_15m_snapshot(conn, as_of_ts="2026-10-19 10:30:00")
        by_s = {it["symbol"]: it for it in snap["items"]}
        self.assertEqual(by_s["FNO01"].get("fno_pcr"), 1.42)
        self.assertNotIn("fno_pcr", by_s["FNO02"])  # stale rejected by lower bound!
        self.assertNotIn("fno_pcr", by_s["FNO03"])  # UNAVAILABLE rejected!

        # Check ConsensusMetaFeatureExtractor Group E as well
        fv1 = ConsensusMetaFeatureExtractor.extract_point_in_time_features(
            candidate={"ticker": "FNO01.NS", "symbol": "FNO01", "direction": "BUY", "timestamp": "2026-10-19 10:30:00"},
            db_conn=conn,
        )
        fv2 = ConsensusMetaFeatureExtractor.extract_point_in_time_features(
            candidate={"ticker": "FNO02.NS", "symbol": "FNO02", "direction": "SELL", "timestamp": "2026-10-19 10:30:00"},
            db_conn=conn,
        )
        self.assertEqual(fv1["fno_available"], 1.0)
        self.assertAlmostEqual(fv1["fno_pcr"], 1.42, places=2)
        self.assertEqual(fv2["fno_available"], 0.0)

        # Book 1 must also enforce normalized ISO-'T', freshness_state, and <=5d lower-bound recency
        conn.execute("INSERT INTO fno_option_chain_cache VALUES ('FNO04', 0.65, 'BEARISH', 'SHORT COVERING', 535, 535, '[]', '[]', '2026-09-01 10:00:00', 'FRESH')")
        b1_fno_rows = []
        d0_f = datetime(2025, 11, 1)
        for k in range(360):
            ds = (d0_f + timedelta(days=k)).strftime("%Y-%m-%d")
            if ds > "2026-10-20":
                break
            for ti in range(1, 86):
                px = 500.0 + k * 0.4 + ti * 0.5
                b1_fno_rows.append((f"FNO{ti:02d}.NS", ds, "1d", px, px + 4.0, px - 2.0, px + 1.0, 250000.0))
        conn.executemany("INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?, ?, ?)", b1_fno_rows)
        conn.commit()
        snap_b1_fno = BaselineEngine.build_book1_20d_snapshot(conn, as_of_date="2026-10-20")
        b1_by_s = {c["symbol"]: c for c in snap_b1_fno["candidates"]}
        self.assertEqual(b1_by_s["FNO01"].get("fno_pcr"), 1.42)
        self.assertNotIn("fno_pcr", b1_by_s["FNO03"])
        self.assertNotIn("fno_pcr", b1_by_s["FNO04"])
        conn.close()

        # Check per-symbol _FNO_CACHE TTL + DELAYED/UNAVAILABLE behavior
        import app.analytics.fno_engine as fe
        fe._FNO_CACHE["data"] = {
            "INFY_nearest": {"symbol": "INFY", "status": "live", "pcr": 1.1, "is_live_nse": True},
            "TCS_nearest": {"symbol": "TCS", "status": "live", "pcr": 0.9, "is_live_nse": True},
        }
        now_ep = fe.time.time()
        fe._FNO_CACHE["timestamps"] = {"INFY_nearest": now_ep - 400.0, "TCS_nearest": now_ep - 2000.0}
        fe._FNO_CACHE["timestamp"] = now_ep
        with patch("app.analytics.fno_engine._fetch_upstox_option_chain", return_value=None), \
             patch("app.analytics.fno_engine._create_nse_session", side_effect=RuntimeError("offline")):
            r_infy = fetch_nse_option_chain("INFY")
            r_tcs = fetch_nse_option_chain("TCS")
        self.assertEqual(r_infy["status"], "delayed")
        self.assertFalse(r_infy["is_live_nse"])
        self.assertEqual(r_tcs["status"], "unavailable")
        self.assertIsNone(r_tcs["pcr"])

    # ── Finding #5: Uncensored Matched-Opportunity Decomposition ───────────────────────────
    def test_05_uncensored_matched_cohort_decomposition_algebraic_identity(self):
        day_bars = [
            ("09:45", 100.0, 100.5, 99.5, 100.0, 10000.0),
            ("10:00", 100.0, 101.2, 99.8, 100.2, 20000.0),  # fills limit=101.0 SELL
            ("10:15", 100.2, 100.3, 98.5, 98.8, 15000.0),
            ("14:45", 98.8, 99.0, 98.2, 98.5, 15000.0),
            ("15:00", 98.5, 98.7, 98.0, 98.4, 15000.0),
        ]
        sig = {
            "ticker": "TEST01.NS", "direction": "SELL", "bar_dt": "2026-10-19 09:45:00",
            "limit_entry_px": 101.0, "stop_loss_px": 103.0, "liq_1pct_bar_inr": 500000.0,
        }
        ev = _evaluate_uncensored_sniffer_opportunity(
            sig=sig, day_bars=day_bars, decision_hm="10:00", slot_cap_inr=100000.0,
            capital_inr=400000.0, margin_per_sh=21.0, rem_equity_budget=400000.0,
        )
        self.assertTrue(ev["filled"])
        self.assertGreater(ev["net_pnl_inr"], 0.0)

        # Exact decomposition identity check across sample cohort
        all_vals = [150.0, -300.0, 220.0, -180.0, 110.0]
        app_idx = {0, 2, 4}
        app_vals = [all_vals[i] for i in app_idx]
        n, k = len(all_vals), len(app_vals)
        mean_all = sum(all_vals) / n
        mean_app = sum(app_vals) / k
        pure_skill = k * (mean_app - mean_all)
        vol_saving = (n - k) * (-mean_all)
        self.assertAlmostEqual(pure_skill + vol_saving, sum(app_vals) - sum(all_vals), places=6)

    # ── Finding #6: Cost-Aware ConsensusTracker, LearningEngine & Calibrator ───────────────
    def test_06_cost_aware_net_pnl_tracker_learning_and_calibrator(self):
        with patch("app.analytics.consensus_tracker.get_db_path", return_value=self.db_path), \
             patch("app.analytics.consensus_learning_engine.get_db_path", return_value=self.db_path), \
             patch("app.analytics.calibration.get_db_path", return_value=self.db_path), \
             patch("app.data.market_provider.get_bulk_live_quotes_with_meta", return_value={}):
            from app.api.ml_history import ensure_ml_table
            with patch("app.api.ml_history.get_db_path", return_value=self.db_path):
                ensure_ml_table()
            ConsensusTracker.init_consensus_tracking_schema()
            ConsensusLearningEngine.init_learning_schema()

            # 1. Seed 12 trades where gross=+0.08% ('TARGET MET' at +0.08% -> net LOSS after ~0.18% MIS charges!)
            #    and Qlib was overly bullish (90%) while Legacy was cautious (45%):
            #    Under old gross logic, y was 1.0 (rewarding Qlib); under net logic, y MUST be 0.0!
            today = datetime.now().strftime("%Y-%m-%d")
            conn = sqlite3.connect(self.db_path)
            for i in range(12):
                conn.execute(
                    """
                    INSERT INTO consensus_trade_history (
                        timestamp, ticker, symbol, strategy, direction,
                        entry_price, stop_loss, target_price, composite_score,
                        qlib_score, legacy_score, status, outcome, profit_pct, exit_price, exit_time
                    ) VALUES (?, ?, ?, 'INTRADAY', 'BUY', 1000.0, 980.0, 1000.8, 70.0, 90.0, 45.0, 'CLOSED', 'TARGET MET', 0.08, 1000.8, ?)
                    """,
                    (f"{today} 10:{i:02d}:00", f"MICRO{i:02d}.NS", f"MICRO{i:02d}", f"{today} 10:{i+5:02d}:00"),
                )
            conn.commit()
            conn.close()

            # Backfill triggered on init_consensus_tracking_schema -> converts profit_pct to net (< 0)
            ConsensusTracker.init_consensus_tracking_schema()
            stats = ConsensusTracker.get_consensus_performance_stats(days=30)
            self.assertEqual(stats["total_trades"], 12)
            self.assertGreater(stats["total_gross_profit_pct"], 0.0)
            self.assertLess(stats["total_profit_pct"], 0.0)
            self.assertEqual(stats["win_rate"], 0.0)  # net win rate must be 0%, NOT 100%!

            # Learning Engine must penalize confident Qlib (90%) relative to cautious Legacy (45%) because net < 0 -> y=0!
            upd = ConsensusLearningEngine.execute_daily_weight_update(strategy="INTRADAY", trailing_n=12, min_samples=10)
            self.assertTrue(upd["updated"])
            self.assertLess(upd["weights"]["w_qlib"], 0.50)
            self.assertGreater(upd["weights"]["w_legacy"], 0.50)

            # Calibrator fit_from_history must label net-negative BREAKEVEN / +0.08% rows as 0 (so all 0 -> insufficient 2 classes -> False!)
            c2 = sqlite3.connect(self.db_path)
            for i in range(16):
                c2.execute(
                    """
                    INSERT INTO ml_trade_history (
                        timestamp, ticker, direction, entry, sl, tp1, tp2, confidence,
                        trade_type, status, outcome, profit_pct, exit_price, engine
                    ) VALUES (?, ?, 'BUY', 1000.0, 980.0, 1000.8, 1005.0, 0.72, 'INTRADAY', 'CLOSED', 'BREAKEVEN HIT', 0.08, 1000.8, 'LEGACY')
                    """,
                    (f"{today} 11:{i:02d}:00", f"CAL{i:02d}.NS"),
                )
            c2.commit()
            c2.close()
            cal = ProbabilityCalibrator(weights_path=os.path.join(self.tmp_dir, "cal.json"))
            fitted = cal.fit_from_history(max_trades=50)
            self.assertFalse(fitted)  # All 16 micro-gains are net losers -> single class (0) -> refuses bogus positive fit!


if __name__ == "__main__":
    unittest.main()
