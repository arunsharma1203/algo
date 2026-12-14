"""
Isolated Regression & Anti-Leakage Suite for Main Option Sniffer:
  - Position Manager Upgrades: KER Momentum Decay Exit + Futures-VWAP 2-Bar Flip Exit
  - Real-L5 Causal Shadow ML Scorer & Double-Embargoed Chronological Trainer
"""

import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.analytics.option_sniffer.option_constants import (
    FUTURES_VWAP_MAX_QUOTE_AGE_MS,
    to_ist_naive,
)
from app.analytics.option_sniffer.option_db import OptionDB, init_option_sniffer_tables
from app.analytics.option_sniffer.option_paper_execution import OptionPaperExecution
from app.analytics.option_sniffer.option_real_l5_ml import (
    REAL_L5_FEATURE_NAMES,
    REAL_L5_MODEL_ROLE,
    RealL5ShadowPredictor,
    build_causal_shadow_features,
    compute_adx_series_causal,
    compute_atrr_series_causal,
    compute_ker20_from_closes,
    reset_real_l5_shadow_predictor,
    split_chronological_expiry_embargo,
    train_real_l5_shadow_model,
)
from app.analytics.option_sniffer.option_sniffer_orchestrator import OptionSnifferOrchestrator


def _base_trade(**overrides):
    entry_dt = datetime(2026, 12, 14, 10, 0, 0)
    tr = {
        "trade_id": "opt_paper_test_pm_01",
        "instrument_key": "NSE_FO|52796",
        "trading_symbol": "NIFTY 25700 CE 15 DEC 26",
        "underlying": "NIFTY",
        "strike": 25700.0,
        "option_type": "CE",
        "expiry": "2026-12-15",
        "lot_size": 65,
        "quantity": 65,
        "entry_time": entry_dt.isoformat(),
        "entry_ask": 100.0,
        "initial_entry_ask": 100.0,
        "entry_bid": 99.5,
        "entry_spot_price": 25700.0,
        "peak_price": 103.0,
        "trough_price": 94.0,
        "scale_in_count": 0,
        "dynamic_sl_pct": 25.0,
        "dynamic_target_pct": 35.0,
        "engine_version": "DYNAMIC_V2",
    }
    tr.update(overrides)
    return tr


class _FakeDF:
    """Minimal pure-Python DataFrame stub supporting .iterrows() and len()."""

    def __init__(self, rows):
        self._rows = list(rows)

    def __len__(self):
        return len(self._rows)

    def iterrows(self):
        for idx, row in enumerate(self._rows):
            yield idx, row


class TestMainOptionSnifferPositionManagerAndRealL5ML(unittest.TestCase):
    def setUp(self) -> None:
        OptionPaperExecution.reset_exit_confirm_state()
        reset_real_l5_shadow_predictor()
        self._td = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._td.name, "test_main_sniffer.db")
        self.model_path = os.path.join(self._td.name, "shadow_l5_model.json")

    def tearDown(self) -> None:
        OptionPaperExecution.reset_exit_confirm_state()
        reset_real_l5_shadow_predictor()
        self._td.cleanup()

    def test_01_ker_momentum_decay_bar_dedup_and_2bar_confirm(self) -> None:
        tr = _base_trade(trade_id="tr_ker_dedup", peak_price=105.0)
        now_dt = datetime(2026, 12, 14, 10, 7, 15)  # 7.25m held (>= 6.0m)
        ctx = {"NIFTY": {"bar_ts": "2026-12-14 10:06:00", "ker20": 0.14}}
        # Multiple 5s polls within the SAME completed bar MUST count as only 1 bar (no exit!)
        for _ in range(5):
            r = OptionPaperExecution.evaluate_exit_conditions(
                trade=tr, current_bid=94.0, quote={"bid": 94.0}, now_dt=now_dt, position_context_map=ctx
            )
            self.assertIsNone(r)

        # Second distinct completed bar with ker20 < 0.20 triggers exit
        ctx2 = {"NIFTY": {"bar_ts": "2026-12-14 10:07:00", "ker20": 0.16}}
        r2 = OptionPaperExecution.evaluate_exit_conditions(
            trade=tr, current_bid=94.0, quote={"bid": 94.0}, now_dt=now_dt + timedelta(seconds=5), position_context_map=ctx2
        )
        self.assertEqual(r2, "KER_MOMENTUM_DECAY_EXIT")

    def test_02_ker_decay_protects_winners_and_resets_on_recovery(self) -> None:
        # Case A: Winner with MFE >= 10% must NEVER exit on KER decay
        tr_win = _base_trade(trade_id="tr_ker_win", peak_price=112.0)  # +12% MFE
        now_dt = datetime(2026, 12, 14, 10, 10, 0)
        for bt in ("2026-12-14 10:08:00", "2026-12-14 10:09:00"):
            res = OptionPaperExecution.evaluate_exit_conditions(
                trade=tr_win,
                current_bid=95.0,
                quote={"bid": 95.0},
                now_dt=now_dt,
                position_context_map={"NIFTY": {"bar_ts": bt, "ker20": 0.12}},
            )
            self.assertIsNone(res)

        # Case B: Trade still above -4% P&L threshold does not exit
        tr_mild = _base_trade(trade_id="tr_ker_mild", peak_price=102.0)
        for bt in ("2026-12-14 10:08:00", "2026-12-14 10:09:00"):
            res = OptionPaperExecution.evaluate_exit_conditions(
                trade=tr_mild,
                current_bid=97.0,  # -3% > -4%
                quote={"bid": 97.0},
                now_dt=now_dt,
                position_context_map={"NIFTY": {"bar_ts": bt, "ker20": 0.10}},
            )
            self.assertIsNone(res)

        # Case C: Too early (< 6m) -> does not trigger yet, and if KER recovers on bar 2 counter resets
        tr_rst = _base_trade(trade_id="tr_ker_reset", peak_price=101.0)
        self.assertIsNone(
            OptionPaperExecution.evaluate_exit_conditions(
                trade=tr_rst, current_bid=94.0, quote={"bid": 94.0},
                now_dt=datetime(2026, 12, 14, 10, 7, 0),
                position_context_map={"NIFTY": {"bar_ts": "2026-12-14 10:06:00", "ker20": 0.11}},
            )
        )
        # Bar 2 recovers to 0.25 -> resets count to 0
        self.assertIsNone(
            OptionPaperExecution.evaluate_exit_conditions(
                trade=tr_rst, current_bid=94.0, quote={"bid": 94.0},
                now_dt=datetime(2026, 12, 14, 10, 8, 0),
                position_context_map={"NIFTY": {"bar_ts": "2026-12-14 10:07:00", "ker20": 0.25}},
            )
        )
        # Bar 3 dips back below 0.20 -> count is back at 1 (must NOT exit yet)
        self.assertIsNone(
            OptionPaperExecution.evaluate_exit_conditions(
                trade=tr_rst, current_bid=94.0, quote={"bid": 94.0},
                now_dt=datetime(2026, 12, 14, 10, 9, 0),
                position_context_map={"NIFTY": {"bar_ts": "2026-12-14 10:08:00", "ker20": 0.15}},
            )
        )

    def test_03_futures_vwap_2bar_flip_ce_pe_and_fail_closed_stale_guards(self) -> None:
        now_dt = datetime(2026, 12, 14, 10, 5, 0)  # 5m held (>= 180s)
        # Stale futures quote (> 15000ms) must fail closed even over 2 bars
        tr_stale = _base_trade(trade_id="tr_fv_stale")
        for bt in ("2026-12-14 10:03:00", "2026-12-14 10:04:00"):
            res = OptionPaperExecution.evaluate_exit_conditions(
                trade=tr_stale, current_bid=92.0, quote={"bid": 92.0}, now_dt=now_dt,
                position_context_map={"NIFTY": {
                    "bar_ts": bt, "fut_ltp": 25600.0, "fut_atp_vwap": 25650.0,
                    "fut_quote_age_ms": FUTURES_VWAP_MAX_QUOTE_AGE_MS + 1,
                }},
            )
            self.assertIsNone(res)

        # Identical fut_atp_vwap == fut_ltp fails closed
        for bt in ("2026-12-14 10:03:00", "2026-12-14 10:04:00"):
            res = OptionPaperExecution.evaluate_exit_conditions(
                trade=tr_stale, current_bid=92.0, quote={"bid": 92.0}, now_dt=now_dt,
                position_context_map={"NIFTY": {
                    "bar_ts": bt, "fut_ltp": 25600.0, "fut_atp_vwap": 25600.0, "fut_quote_age_ms": 200,
                }},
            )
            self.assertIsNone(res)

        # Valid fresh CE flip (fut_ltp < fut_atp_vwap - 10) over 2 distinct bars triggers FUTURES_VWAP_FLIP_EXIT
        tr_ce = _base_trade(trade_id="tr_fv_ce", option_type="CE")
        self.assertIsNone(
            OptionPaperExecution.evaluate_exit_conditions(
                trade=tr_ce, current_bid=95.0, quote={"bid": 95.0}, now_dt=now_dt,
                position_context_map={"NIFTY": {"bar_ts": "2026-12-14 10:03:00", "fut_ltp": 25620.0, "fut_atp_vwap": 25635.0, "fut_quote_age_ms": 500}},
            )
        )
        # Same bar repeat must NOT double count
        self.assertIsNone(
            OptionPaperExecution.evaluate_exit_conditions(
                trade=tr_ce, current_bid=95.0, quote={"bid": 95.0}, now_dt=now_dt,
                position_context_map={"NIFTY": {"bar_ts": "2026-12-14 10:03:00", "fut_ltp": 25620.0, "fut_atp_vwap": 25635.0, "fut_quote_age_ms": 500}},
            )
        )
        # Bar 2 triggers
        self.assertEqual(
            OptionPaperExecution.evaluate_exit_conditions(
                trade=tr_ce, current_bid=95.0, quote={"bid": 95.0}, now_dt=now_dt + timedelta(minutes=1),
                position_context_map={"NIFTY": {"bar_ts": "2026-12-14 10:04:00", "fut_ltp": 25618.0, "fut_atp_vwap": 25635.0, "fut_quote_age_ms": 500}},
            ),
            "FUTURES_VWAP_FLIP_EXIT",
        )

        # Valid fresh PE flip (fut_ltp > fut_atp_vwap + 10) over 2 bars triggers FUTURES_VWAP_FLIP_EXIT
        tr_pe = _base_trade(trade_id="tr_fv_pe", option_type="PE")
        self.assertIsNone(
            OptionPaperExecution.evaluate_exit_conditions(
                trade=tr_pe, current_bid=95.0, quote={"bid": 95.0}, now_dt=now_dt,
                position_context_map={"NIFTY": {"bar_ts": "2026-12-14 10:03:00", "fut_ltp": 25660.0, "fut_atp_vwap": 25645.0, "fut_quote_age_ms": 400}},
            )
        )
        self.assertEqual(
            OptionPaperExecution.evaluate_exit_conditions(
                trade=tr_pe, current_bid=95.0, quote={"bid": 95.0}, now_dt=now_dt + timedelta(minutes=1),
                position_context_map={"NIFTY": {"bar_ts": "2026-12-14 10:04:00", "fut_ltp": 25662.0, "fut_atp_vwap": 25645.0, "fut_quote_age_ms": 400}},
            ),
            "FUTURES_VWAP_FLIP_EXIT",
        )

    def test_04_orchestrator_context_excludes_forming_bar_and_backwards_compat(self) -> None:
        # Verify position_context_map=None keeps legacy behavior untouched
        tr = _base_trade(trade_id="tr_compat")
        res = OptionPaperExecution.evaluate_exit_conditions(
            trade=tr,
            current_bid=94.0,
            quote={"bid": 94.0},
            now_dt=datetime(2026, 12, 14, 10, 4, 0),
            underlying_quotes_map={"NIFTY": {"spot_ltp": 25650.0, "raw_broker_vwap": 25650.0}},
            position_context_map=None,
        )
        self.assertIsNone(res)

        # Verify _build_position_context_map excludes currently forming 1m bar (bar_open + 1m > now_dt)
        base_t = datetime(2026, 12, 14, 9, 15, 0)
        bars_30 = []
        for i in range(30):
            bt = (base_t + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
            px = 25500.0 + i * 2.0
            bars_30.append({"timestamp": bt, "open": px - 1, "high": px + 2, "low": px - 2, "close": px})
        # Append forming bar opening at 09:45:00 evaluated at 09:45:30 with huge artificial drop!
        bars_plus_forming = bars_30 + [
            {"timestamp": "2026-12-14 09:45:00", "open": 25560.0, "high": 25560.0, "low": 25000.0, "close": 25000.0}
        ]

        orch = OptionSnifferOrchestrator.__new__(OptionSnifferOrchestrator)

        class _FakeStream:
            def __init__(self, rows):
                self._rows = rows

            def get_underlying_history_df(self, u):
                return _FakeDF(self._rows) if u == "NIFTY" else None

            def get_futures_quote(self, u):
                ist_tz = timezone(timedelta(hours=5, minutes=30))
                return {
                    "fut_ltp": 25620.0,
                    "fut_atp_vwap": 25600.0,
                    "timestamp_ms": int(datetime(2026, 12, 14, 9, 45, 29, tzinfo=ist_tz).timestamp() * 1000),
                } if u == "NIFTY" else None

        now_eval = datetime(2026, 12, 14, 9, 45, 30)
        orch.stream_manager = _FakeStream(bars_30)
        ctx_clean = orch._build_position_context_map(now_eval)
        orch.stream_manager = _FakeStream(bars_plus_forming)
        ctx_with_forming = orch._build_position_context_map(now_eval)

        self.assertEqual(ctx_clean["NIFTY"]["bar_ts"], "2026-12-14 09:44:00")
        self.assertEqual(ctx_clean["NIFTY"]["fut_quote_age_ms"], 1000.0)
        self.assertEqual(ctx_clean["NIFTY"], ctx_with_forming["NIFTY"])

    def test_05_real_l5_causal_indicators_and_future_corruption_invariance(self) -> None:
        # Parity against s205_meta_model.py
        spec = importlib.util.spec_from_file_location(
            "_s205_mm_parity",
            os.path.abspath(os.path.join(os.path.dirname(__file__), "../app/analytics/option_sniffer_advance_s205/s205_meta_model.py")),
        )
        mm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mm)

        closes = [25500.0 + ((i * 7) % 19) - 4.0 + i * 1.5 for i in range(45)]
        highs = [c + 8.0 for c in closes]
        lows = [c - 7.0 for c in closes]

        self.assertIsNone(compute_ker20_from_closes(closes[:20]))
        ker_ours = compute_ker20_from_closes(closes)
        ker_ref = mm.compute_er_series_causal(closes)[-1]
        self.assertAlmostEqual(ker_ours, ker_ref, places=3)

        # Appending future bars must NEVER alter earlier index indicators
        adx_a = compute_adx_series_causal(highs[:35], lows[:35], closes[:35])[-1]
        adx_b = compute_adx_series_causal(highs, lows, closes)[34]
        self.assertEqual(adx_a, adx_b)
        self.assertEqual(adx_b, mm.compute_adx_series_causal(highs, lows, closes)[0][34])

        atrr_a = compute_atrr_series_causal(highs[:35], lows[:35], closes[:35])[-1]
        atrr_b = compute_atrr_series_causal(highs, lows, closes)[34]
        self.assertEqual(atrr_a, atrr_b)

    def test_06_real_l5_trainer_chronological_expiry_embargo_and_shadow_log(self) -> None:
        with patch("app.analytics.option_sniffer.option_db.get_db_path", return_value=self.db_path):
            init_option_sniffer_tables()
            conn = sqlite3.connect(self.db_path)
            conn.execute(
                """CREATE TABLE option_sniffer_advance_s205_l5_snapshots (
                    bar_ts TEXT, fut_ltp REAL, fut_atp_vwap REAL, real_basis_pts REAL
                )"""
            )
            conn.execute(
                """CREATE TABLE option_sniffer_advance_s205_l5_chain_1m (
                    session_date TEXT, bar_ts TEXT, instrument_key TEXT, expiry TEXT, strike REAL,
                    option_type TEXT, raw_bid REAL, raw_ask REAL, l5_bid_qty INTEGER, l5_ask_qty INTEGER,
                    book_obi_l5 REAL, iv REAL, delta REAL, spot_ltp REAL, fut_ltp REAL,
                    is_observed_l1_book INTEGER, l1_book_age_ms INTEGER
                )"""
            )
            # Create 4 completely distinct (session_date, expiry) cohorts to test expiry-embargo split
            cohorts = [
                ("2026-11-17", "2026-11-17"),
                ("2026-11-24", "2026-11-24"),
                ("2026-12-01", "2026-12-01"),
                ("2026-12-08", "2026-12-08"),
            ]
            for s_idx, (sd, exp) in enumerate(cohorts):
                t0 = datetime.strptime(f"{sd} 09:15:00", "%Y-%m-%d %H:%M:00")
                for m in range(70):
                    bt = (t0 + timedelta(minutes=m)).strftime("%Y-%m-%d %H:%M:00")
                    spot = 25500.0 + m * 2.0 + s_idx * 50.0
                    conn.execute(
                        """INSERT INTO continuous_index_ohlcv
                           (ticker, timestamp, open, high, low, close, volume, is_complete, is_synthetic, is_gap, received_at, available_at, is_point_in_time)
                           VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, 0, ?, ?, 1)""",
                        ("NIFTY", bt, spot - 1, spot + 5, spot - 5, spot, 0, bt, bt),
                    )
                    fut = spot + 60.0
                    fvwap = spot + 45.0
                    conn.execute(
                        "INSERT INTO option_sniffer_advance_s205_l5_snapshots VALUES (?, ?, ?, ?)",
                        (bt, fut, fvwap, 60.0),
                    )
                    # Alternate CE winning/losing trace smoothly so both y=1 and y=0 exist cleanly
                    prem = 120.0 + (m * 1.4 if (m // 10) % 2 == 0 else -m * 0.4)
                    conn.execute(
                        "INSERT INTO option_sniffer_advance_s205_l5_chain_1m VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1300, 1100, ?, 14.5, 0.48, ?, ?, 1, 150)",
                        (sd, bt, f"NSE_FO|{s_idx}100", exp, 25500.0, "CE", round(prem, 2), round(prem + 0.5, 2), 0.15 if m % 2 == 0 else -0.15, spot, fut),
                    )
            conn.commit()
            conn.close()

            art = train_real_l5_shadow_model(db_path=self.db_path, artifact_path=self.model_path, horizon_bars=15)
            self.assertEqual(art["role"], REAL_L5_MODEL_ROLE)
            self.assertEqual(art["feature_names"], list(REAL_L5_FEATURE_NAMES))
            self.assertEqual(art["split_summary"]["scheme"], "DOUBLE_EMBARGO_EXPIRY_AND_SESSION_DATE")
            self.assertGreater(art["split_summary"]["n_train"], 0)
            self.assertGreater(art["split_summary"]["n_val"], 0)
            self.assertGreater(art["split_summary"]["n_holdout"], 0)

            # Verify shadow predictor writes cleanly to isolated option_sniffer_predictions table
            pred_svc = RealL5ShadowPredictor(artifact_path=self.model_path)
            rec = pred_svc.log_shadow_prediction(
                contract={"instrument_key": "NSE_FO|999", "trading_symbol": "NIFTY 25700 CE 15 DEC 26", "underlying": "NIFTY", "strike": 25700.0, "option_type": "CE", "expiry": "2026-12-15"},
                quote={"instrument_key": "NSE_FO|999", "ltp": 120.0, "bid": 119.5, "ask": 120.0, "spread_pct": 0.42, "book_obi_l5": 0.12, "iv": 14.5, "delta": 0.48},
                underlying_quote={"spot_ltp": 25680.0},
                futures_quote={"fut_ltp": 25740.0, "fut_atp_vwap": 25720.0},
                ker20=0.32,
                adx14=24.5,
                atrr=1.05,
                direction="BUY_CE",
                now_dt=datetime(2026, 12, 14, 11, 0, 0),
            )
            self.assertIsNotNone(rec)
            self.assertGreaterEqual(rec["calibrated_prob"], 0.01)
            self.assertLessEqual(rec["calibrated_prob"], 0.99)
            rows = OptionDB.get_recent_predictions(limit=5)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["instrument_key"], "NSE_FO|999")


if __name__ == "__main__":
    unittest.main()
