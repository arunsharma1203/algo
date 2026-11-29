import math
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.analytics.consensus_meta_feature_extractor import ConsensusMetaFeatureExtractor  # noqa: E402
from app.analytics.consensus_v3.baseline_engine import BaselineEngine  # noqa: E402
from app.analytics.consensus_v3.consensus_arbiter import ConsensusArbiter  # noqa: E402
from app.analytics.consensus_v3.legacy_payoff_estimator import LegacyPayoffEstimator  # noqa: E402
from app.analytics.consensus_v3.math_and_costs import RegularizedBoostedStumpPAV  # noqa: E402
from app.analytics.consensus_v3.qlib_horizon_forecaster import QlibHorizonForecaster  # noqa: E402
from app.analytics.fno_engine import _parse_upstox_option_chain  # noqa: E402
from app.analytics.meta_learner import TradeMetaLearner  # noqa: E402
from app.data.database import set_test_db_override  # noqa: E402
from app.data.historical_data_layer import HistoricalDataLayer  # noqa: E402
from app.data.upstox_provider import _extract_l1_depth, fetch_upstox_candles  # noqa: E402


class TestConsensusAPlusCausalityAndCalibration(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmp_dir, "test_aplus.db")
        set_test_db_override(self.db_path)

    def tearDown(self):
        set_test_db_override(None)
        import shutil
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_01_historical_1970_bug_fix_and_15m_to_1d_equity_only_rollup(self):
        HistoricalDataLayer.init_schema()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO ohlcv (ticker, date, open, high, low, close, volume, timeframe, source) "
            "VALUES ('RELIANCE.NS', '1970-01-01', 100, 105, 99, 102, 1000, '1d', 'legacy')"
        )
        # Seed 25 completed 15m bars (09:15..15:15) for RELIANCE.NS on 2026-11-26 and an option contract NSE_FO|99999
        for k in range(25):
            m = 15 * k
            hh = 9 + (15 + m) // 60
            mm = (15 + m) % 60
            ts = f"2026-11-26 {hh:02d}:{mm:02d}:00"
            conn.execute(
                "INSERT INTO ohlcv (ticker, date, open, high, low, close, volume, timeframe, source) "
                "VALUES ('RELIANCE.NS', ?, ?, ?, ?, ?, ?, '15m', 'upstox')",
                (ts, 1280.0 + k, 1285.0 + k, 1278.0 + k, 1282.0 + k, 10000),
            )
            conn.execute(
                "INSERT INTO ohlcv (ticker, date, open, high, low, close, volume, timeframe, source) "
                "VALUES ('NSE_FO|99999', ?, 120.0, 125.0, 118.0, 122.0, 5000, '15m', 'upstox')",
                (ts,),
            )
        conn.commit()
        conn.close()

        res = HistoricalDataLayer.rollup_completed_sessions_from_15m(
            db_path=self.db_path,
            min_bars_per_session=20,
            now_dt=datetime(2026, 11, 27, 10, 0, 0),
        )
        self.assertEqual(res["corrupt_rows_deleted"], 1)
        self.assertEqual(res["rows_inserted"], 1)

        c2 = sqlite3.connect(self.db_path)
        rows = c2.execute("SELECT ticker, date, open, close FROM ohlcv WHERE timeframe='1d'").fetchall()
        c2.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "RELIANCE.NS")
        self.assertEqual(rows[0][1], "2026-11-26")
        self.assertEqual(rows[0][2], 1280.0)
        self.assertEqual(rows[0][3], 1306.0)

        # Verify sync_ticker_daily_10y with RangeIndex DataFrame containing 'datetime' does NOT produce 1970-01-01
        fake_df = pd.DataFrame({
            "datetime": ["2026-11-24", "2026-11-25"],
            "open": [1250.0, 1265.0],
            "high": [1270.0, 1280.0],
            "low": [1245.0, 1260.0],
            "close": [1262.0, 1278.0],
            "volume": [100000, 120000],
        })
        with patch("app.data.market_provider.fetch_candles", return_value=fake_df):
            s_res = HistoricalDataLayer.sync_ticker_daily_10y("RELIANCE.NS", force_refresh=True)
            self.assertEqual(s_res["status"], "SYNCED")
            c3 = sqlite3.connect(self.db_path)
            bad = c3.execute("SELECT COUNT(*) FROM ohlcv WHERE date < '1990-01-01'").fetchone()[0]
            c3.close()
            self.assertEqual(bad, 0)

    def test_02_incomplete_15m_candle_stripped_and_l5_depth_parsed(self):
        # Mock 1m candles up to 10:08 IST: 09:45-10:00 is complete; 10:00-10:15 is INCOMPLETE and MUST be stripped!
        tz_str = "+05:30"
        candles_1m = [
            [f"2026-11-27T09:45:00{tz_str}", 100.0, 101.0, 99.5, 100.5, 1000, 0],
            [f"2026-11-27T09:59:00{tz_str}", 100.5, 102.0, 100.0, 101.5, 1200, 0],
            [f"2026-11-27T10:00:00{tz_str}", 101.5, 103.0, 101.0, 102.5, 900, 0],
            [f"2026-11-27T10:07:00{tz_str}", 102.5, 104.0, 102.0, 103.0, 800, 0],
        ]
        hist_resp = MagicMock(status_code=200)
        hist_resp.json.return_value = {"data": {"candles": candles_1m}}
        intra_resp = MagicMock(status_code=200)
        intra_resp.json.return_value = {"data": {"candles": []}}

        fake_now = pd.Timestamp("2026-11-27 10:08:00+05:30")
        with patch("app.data.upstox_provider._GLOBAL_UPSTOX_LIMITER.is_circuit_open", return_value=False), \
             patch("app.data.upstox_provider.get_upstox_config", return_value={"access_token": "tok_" + "x" * 24, "data_fetch_mode": "upstox"}), \
             patch("app.data.upstox_provider.get_upstox_token", return_value="tok_" + "x" * 24), \
             patch("app.data.upstox_provider.get_instrument_key", return_value="NSE_EQ|INE002A01018"), \
             patch("app.data.upstox_provider.upstox_request", side_effect=[hist_resp, intra_resp]), \
             patch("app.data.upstox_provider.pd.Timestamp.now", return_value=fake_now):
            df_15 = fetch_upstox_candles("RELIANCE.NS", interval="15m", period="5d")
            self.assertEqual(len(df_15), 1)
            self.assertEqual(df_15.iloc[0]["datetime"].strftime("%H:%M"), "09:45")

        # Verify L5 OBI & microprice
        l5_info = _extract_l1_depth({
            "depth": {
                "buy": [{"price": 99.95, "quantity": 600}, {"price": 99.90, "quantity": 400}],
                "sell": [{"price": 100.05, "quantity": 200}, {"price": 100.10, "quantity": 300}],
            }
        })
        self.assertTrue(l5_info["has_l1_depth"])
        self.assertEqual(l5_info["l5_bid_qty"], 1000)
        self.assertEqual(l5_info["l5_ask_qty"], 500)
        self.assertAlmostEqual(l5_info["obi_l5"], round((1000 - 500) / 1500, 4), places=4)
        self.assertAlmostEqual(l5_info["microprice"], 100.025, places=3)

        # Verify Upstox option chain parser computes PCR, ATM IV & 4-way buildup
        parsed_oc = _parse_upstox_option_chain(
            [
                {
                    "strike_price": 2500.0,
                    "underlying_spot_price": 2502.0,
                    "call_options": {"market_data": {"ltp": 35.0, "oi": 100000, "prev_oi": 95000}, "option_greeks": {"iv": 18.4}},
                    "put_options": {"market_data": {"ltp": 32.0, "oi": 160000, "prev_oi": 110000}, "option_greeks": {"iv": 19.6}},
                }
            ],
            "RELIANCE",
            ["2026-12-24"],
            "2026-12-24",
        )
        self.assertEqual(parsed_oc["pcr"], 1.6)
        self.assertEqual(parsed_oc["buildup"], "LONG BUILDUP")
        self.assertEqual(parsed_oc["atm_iv"], 19.0)

    def test_03_causal_meta_features_and_bearish_meta_learner_fix(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE ohlcv (ticker TEXT, date TEXT, timeframe TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL);")
        conn.execute("CREATE TABLE fno_option_chain_cache (symbol TEXT, pcr REAL, bias TEXT, spot_price REAL, max_pain REAL, call_walls TEXT, put_walls TEXT, fetched_at TEXT);")

        # Day T-1 clean 1d bars across 25 symbols (+1.0%)
        for i in range(25):
            sym = f"SYM{i:02d}.NS"
            conn.execute("INSERT INTO ohlcv VALUES (?, '2026-11-26', '1d', 100.0, 102.0, 99.0, 101.0, 100000)", (sym,))
            # Same-day 2026-11-27 1d bar crashed -9% (simulating afternoon crash — must NOT leak at 10:00!)
            conn.execute("INSERT INTO ohlcv VALUES (?, '2026-11-27', '1d', 100.0, 100.0, 90.0, 91.0, 200000)", (sym,))
            conn.execute("INSERT INTO ohlcv VALUES (?, '2026-11-27 09:15:00', '15m', 100.0, 102.0, 100.0, 101.5, 50000)", (sym,))
            conn.execute("INSERT INTO ohlcv VALUES (?, '2026-11-27 09:30:00', '15m', 101.5, 102.5, 101.0, 102.0, 50000)", (sym,))
            # 10:00:00 bar is FORMING at decision time 10:00:00 and has a fake crash — MUST be excluded by Group G too!
            conn.execute("INSERT INTO ohlcv VALUES (?, '2026-11-27 10:00:00', '15m', 102.0, 102.0, 80.0, 81.0, 900000)", (sym,))
        conn.commit()

        fv_dict = ConsensusMetaFeatureExtractor.extract_point_in_time_features(
            candidate={"ticker": "SYM00.NS", "symbol": "SYM00", "direction": "BUY", "timestamp": "2026-11-27 10:00:00"},
            db_conn=conn,
        )
        conn.close()
        # Market breadth must reflect completed morning 15m (+1%..+2%), NEVER the afternoon 1d -9% crash!
        self.assertGreater(fv_dict["market_breadth_adv_dec"], 0.5)
        self.assertGreater(fv_dict["market_mean_return_1d"], 0.5)

        # Bearish MetaLearner sign check (aligned NIFTY bearish + 2x volume increases bearish conviction!)
        ml = TradeMetaLearner(runtime_mode="HEURISTIC")
        adj_p_up, _, _ = ml.evaluate_new_trade(
            ticker="INFY.NS",
            direction="BEARISH",
            trade_type="INTRADAY",
            base_confidence=25.0,  # P(UP)=0.25 => 75% BEARISH
            base_probs=(25.0, 25.0, 25.0),
            nlp_sentiment=-0.4,
            macro_state={"nifty_trend_intraday": "BEARISH", "nifty_trend_short": "BEARISH"},
            atr_pct=2.0,
            volume_ratio=2.2,
        )
        self.assertLess(adj_p_up, 25.0)

    def test_04_stump_feature_diversity_heldout_pav_and_v3_causality(self):
        # 1. Verify max_splits_per_feature + held-out validation PAV source
        rng = np.random.RandomState(42)
        n_tot = 400
        X = rng.randn(n_tot, 4)
        logits = 2.0 * X[:, 0] + 1.2 * X[:, 1] + 0.8 * X[:, 2]
        probs = 1.0 / (1.0 + np.exp(-logits))
        y = [1 if p > 0.5 else 0 for p in probs]

        clf = RegularizedBoostedStumpPAV(n_trees=8, lr=0.25, min_leaf=15, max_splits_per_feature=2)
        clf.fit(X[:260].tolist(), y[:260], X_val=X[260:].tolist(), y_val=y[260:])
        self.assertEqual(clf.pav_source, "HELD_OUT_VALIDATION")
        self.assertTrue(all(cnt <= 2 for cnt in clf.feature_split_counts.values()))
        self.assertGreaterEqual(len(clf.feature_split_counts), 2)

        # Round-trip JSON serialization preserves diversity & pav_source
        clf2 = RegularizedBoostedStumpPAV.from_dict(clf.to_dict())
        self.assertEqual(clf2.pav_source, "HELD_OUT_VALIDATION")
        self.assertAlmostEqual(clf2.predict_proba(X[265].tolist()), clf.predict_proba(X[265].tolist()), places=6)

        # 2. Verify consensus_v3 Book 2 L1 spread/crossed veto & trend steamroll veto
        snap = {
            "as_of_ts": "2026-10-19 10:15:00",
            "session_date": "2026-10-19",
            "bar_hm": "10:15",
            "is_sniffer_window": True,
            "market_context": {"fno_mkt_return_pct": 1.2, "fno_advance_ratio": 0.82},
            "items": [
                {
                    "ticker": "WIDE01.NS", "symbol": "WIDE01", "sector": "IT", "instrument_key": "NSE_EQ|1",
                    "session_date": "2026-10-19", "bar_dt": "2026-10-19 10:15:00", "bar_hm": "10:15",
                    "open": 502.0, "high": 506.0, "low": 499.0, "close": 500.0, "vwap": 501.0,
                    "pdh": 504.0, "pdl": 492.0, "session_high": 506.0, "session_low": 498.0,
                    "adr_pct": 2.0, "atr_px": 10.0, "rvol": 2.4, "clv": 0.2, "gap_pct": 0.4,
                    "ret_open_pct": -0.4, "vwap_atr": -0.1, "ret_3d_prior": 1.0, "ret_10d_prior": 2.0,
                    "rsi": 42.0, "adx": 22.0, "liq_1pct_bar_inr": 500000.0,
                    "qlib_stock_residual_pct": -0.6, "qlib_pct_rank": 0.10,
                    "sniffer_trigger": "PDH_FAILED_SWEEP_SELL", "playbook_family": "SWEEP_REVERSAL",
                    "l1_spread_bps": 22.0, "l1_is_crossed": False, "trend_steamroll_veto": False,
                },
                {
                    "ticker": "BULLVET01.NS", "symbol": "BULLVET01", "sector": "BANKING", "instrument_key": "NSE_EQ|2",
                    "session_date": "2026-10-19", "bar_dt": "2026-10-19 10:15:00", "bar_hm": "10:15",
                    "open": 502.0, "high": 506.0, "low": 499.0, "close": 500.0, "vwap": 501.0,
                    "pdh": 504.0, "pdl": 492.0, "session_high": 506.0, "session_low": 498.0,
                    "adr_pct": 2.0, "atr_px": 10.0, "rvol": 2.4, "clv": 0.2, "gap_pct": 0.4,
                    "ret_open_pct": -0.4, "vwap_atr": -0.1, "ret_3d_prior": 1.0, "ret_10d_prior": 2.0,
                    "rsi": 42.0, "adx": 22.0, "liq_1pct_bar_inr": 500000.0,
                    "qlib_stock_residual_pct": -0.6, "qlib_pct_rank": 0.10,
                    "sniffer_trigger": "PDH_FAILED_SWEEP_SELL", "playbook_family": "SWEEP_REVERSAL",
                    "l1_spread_bps": 4.0, "l1_is_crossed": False, "trend_steamroll_veto": True,
                },
            ],
        }
        lf_mock = LegacyPayoffEstimator(model_dir=self.tmp_dir)
        l_art_mock = {"qlib_inputs_used": 0, "mean_win_net_bps": 80.0, "mean_loss_net_bps": -70.0, "mean_mae_bps": 50.0, "classifier": {"n_trees": 2, "lr": 0.1, "min_leaf": 10, "base_log_odds": 0.3, "stumps": [], "pav": []}}
        arb = ConsensusArbiter.arbitrate_book2_15m_sniffer(snap, lf_mock, l_art_mock)
        reasons = {s["symbol"]: s["abstain_reason"] for s in arb["abstained_signals"]}
        self.assertEqual(reasons["WIDE01"], "MICROSTRUCTURE_SPREAD_OR_CROSSED_VETO")
        self.assertEqual(reasons["BULLVET01"], "EXTREME_INDEX_TREND_AGAINST_FADE")

    def test_05_same_session_intraday_label_masker_and_book1_9factor_prefix_immunity(self):
        from app.qlib_engine.trainer import SameSessionIntradayLabelMasker

        # Verify SameSessionIntradayLabelMasker masks closing 15:15 bar crossing overnight to next session!
        idx = pd.MultiIndex.from_tuples(
            [
                (pd.Timestamp("2026-11-26 15:00:00"), "INFY"),
                (pd.Timestamp("2026-11-26 15:15:00"), "INFY"),
                (pd.Timestamp("2026-11-27 09:15:00"), "INFY"),
                (pd.Timestamp("2026-11-27 09:30:00"), "INFY"),
            ],
            names=["datetime", "instrument"],
        )
        cols = pd.MultiIndex.from_tuples([("feature", "KBAR"), ("label", "LABEL0")])
        df = pd.DataFrame([[0.1, 0.012], [0.2, 0.045], [0.3, -0.004], [0.4, 0.008]], index=idx, columns=cols)
        masker = SameSessionIntradayLabelMasker(horizon_bars=1)
        out = masker(df.copy())
        self.assertAlmostEqual(float(out.iloc[0][("label", "LABEL0")]), 0.012)
        self.assertTrue(np.isnan(out.iloc[1][("label", "LABEL0")]))  # 15:15 -> 09:15 next day MUST be NaN!
        self.assertAlmostEqual(float(out.iloc[2][("label", "LABEL0")]), -0.004)
        self.assertTrue(np.isnan(out.iloc[3][("label", "LABEL0")]))  # last row has no future same-day bar!

        # Verify Book 1 22-day embargo split handles both small and 80+ day histories cleanly
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE fno_universe_cache (symbol TEXT PRIMARY KEY);")
        conn.execute("CREATE TABLE ohlcv (ticker TEXT, date TEXT, timeframe TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL);")
        tickers = [f"B1Q{i:02d}.NS" for i in range(45)]
        conn.executemany("INSERT INTO fno_universe_cache VALUES (?)", [(t.replace(".NS", ""),) for t in tickers])
        base_d = datetime(2025, 1, 1)
        rows = []
        for d_off in range(320):
            d_s = (base_d + timedelta(days=d_off)).strftime("%Y-%m-%d")
            for idx_t, t in enumerate(tickers):
                px = 200.0 + d_off * (0.2 + 0.01 * (idx_t % 5))
                rows.append((t, d_s, "1d", px, px * 1.01, px * 0.99, px, 200000.0))
        conn.executemany("INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        conn.commit()
        qf = QlibHorizonForecaster(model_dir=self.tmp_dir)
        art = qf.fit_book1_20d_causal(conn, max_train_date="2025-11-10")
        snap = BaselineEngine.build_book1_20d_snapshot(conn, as_of_date="2025-11-10")
        scored = qf.score_book1_snapshot(snap, artifact=art)
        conn.close()
        self.assertEqual(len(art["weights"]), 6)
        self.assertTrue(all("qlib_pct_rank" in c and "overnight_vs_intraday_20d_pct" in c for c in scored))

        # Mid-rank safety when ols_slope == 0.0: ties get 0.50 (never 1.0), distinct raw scores stay differentiated
        tied_art = {"weights": [0.0] * 6, "ols_intercept_pct": 0.0, "ols_slope": 0.0}
        tied_cands = [
            {"mom_12_1_pct": 1.0, "mom_6_1_pct": 1.0, "sharpe_12_1": 1.0, "near_52w_ratio": 0.9, "pullback_20d_pct": 0.0}
            for _ in range(4)
        ]
        qf.score_book1_snapshot({"candidates": tied_cands}, artifact=tied_art)
        self.assertTrue(all(abs(c["qlib_pct_rank"] - 0.5) < 1e-6 for c in tied_cands))
        distinct_cands = [
            {"mom_12_1_pct": float(i), "mom_6_1_pct": float(i), "sharpe_12_1": float(i), "near_52w_ratio": 0.9, "pullback_20d_pct": 0.0}
            for i in range(4)
        ]
        zero_slope_art = {"weights": [0.0, 1.0, 0.0, 0.0, 0.0, 0.0], "ols_intercept_pct": 0.0, "ols_slope": 0.0}
        qf.score_book1_snapshot({"candidates": distinct_cands}, artifact=zero_slope_art)
        self.assertLess(distinct_cands[0]["qlib_pct_rank"], distinct_cands[-1]["qlib_pct_rank"])

    def test_06_smart_scanner_prob_bounds_and_upstox_stream_l5(self):
        from app.data.upstox_stream_service import UpstoxStreamService
        svc = UpstoxStreamService()
        svc._key_to_symbol["NSE_EQ|TESTL5"] = "TESTL5.NS"
        svc._handle_feed_message({"feeds": {
            "NSE_EQ|TESTL5": {
                "fullFeed": {
                    "marketFF": {
                        "ltpc": {"ltp": 500.0, "ltt": int(datetime.now().timestamp() * 1000), "cp": 495.0},
                        "atp": 498.5,
                        "vtt": 125000,
                        "tbq": 4000,
                        "tsq": 2000,
                        "oi": 85000,
                        "marketLevel": {
                            "bidAskQuote": [
                                {"bidP": 499.90, "bidQ": 300, "askP": 500.10, "askQ": 100},
                                {"bidP": 499.85, "bidQ": 500, "askP": 500.15, "askQ": 150},
                            ]
                        },
                    }
                }
            }
        }})
        ms = svc.get_live_microstructure("TESTL5.NS")
        self.assertIsNotNone(ms)
        self.assertEqual(ms["l5_bid_qty"], 800)
        self.assertEqual(ms["l5_ask_qty"], 250)
        self.assertAlmostEqual(ms["obi_l5"], round((800 - 250) / 1050, 4), places=4)
        self.assertAlmostEqual(ms["tbq_tsq_imbalance"], round(2000 / 6000, 4), places=4)
        self.assertEqual(ms["oi"], 85000.0)

    def test_07_track1_classic_scanners_and_decision_engine_smoke(self):
        import asyncio
        from app.analytics.decision_engine import QualificationResult, evaluate_ticker
        from app.analytics.smart_scanner import SmartScannerPipeline
        from app.analytics.consensus_scanner import ConsensusScanner
        from app.qlib_engine.scanners import QlibScanners

        # 1. decision_engine.evaluate_ticker with causal ChartPatternEngine + base_probs
        n_bars = 65
        idx = pd.date_range("2026-11-26 09:15:00", periods=n_bars, freq="15min")
        close_arr = np.linspace(1200.0, 1260.0, n_bars)
        df_15 = pd.DataFrame({
            "open": close_arr - 2.0,
            "high": close_arr + 4.0,
            "low": close_arr - 4.0,
            "close": close_arr,
            "volume": np.full(n_bars, 50000.0),
        }, index=idx)

        class _DummyEst:
            def __init__(self, p1):
                self.p1 = p1
            def predict_proba(self, X):
                return np.array([[1.0 - self.p1, self.p1]])

        class _DummyChamp:
            def __init__(self):
                self.estimators_ = [_DummyEst(0.78), _DummyEst(0.76), _DummyEst(0.80)]
            def predict_proba(self, X):
                return np.array([[0.22, 0.78]])

        with patch("app.analytics.macro_engine.is_direction_permitted", return_value=(True, "Aligned")), \
             patch("app.data.market_provider.get_live_quote_with_meta", side_effect=RuntimeError("offline")), \
             patch("app.data.upstox_provider.get_cached_upstox_quote", return_value=None):
            qres = evaluate_ticker(
                ticker="RELIANCE.NS",
                df=df_15,
                champion_model=_DummyChamp(),
                champion_meta={"features": ["rsi"], "version": "test_v1"},
                trade_type="INTRADAY",
                macro_state={"regime_verdict": "BULL_EXPANSION", "nifty_trend_short": "BULLISH", "nifty_trend_intraday": "BULLISH"},
                qualification_threshold=50.0,
                skip_enrichment=True,
                allow_candle_close=True,
            )
        self.assertTrue(qres.qualified)
        self.assertEqual(qres.direction, "BULLISH")
        self.assertEqual(qres.base_probs, (78.0, 76.0, 80.0))
        self.assertIsInstance(qres.explanation.get("chart_patterns"), dict)

        # 2. smart_scanner.run_sweep_batch: 0..1 base_probs scaling + explanation/telemetry merge
        HistoricalDataLayer.init_schema()
        c_ss = sqlite3.connect(self.db_path)
        for j in range(35):
            d_str = (datetime(2026, 10, 1) + timedelta(days=j)).strftime("%Y-%m-%d")
            px = 1200.0 + j * 1.5
            c_ss.execute(
                "INSERT INTO ohlcv (ticker, date, open, high, low, close, volume, timeframe, source) VALUES (?, ?, ?, ?, ?, ?, ?, '1d', 'test')",
                ("RELIANCE.NS", d_str, px - 2.0, px + 4.0, px - 4.0, px, 100000.0),
            )
        c_ss.commit()
        c_ss.close()

        mock_q = QualificationResult(
            ticker="RELIANCE.NS",
            qualified=True,
            direction="BULLISH",
            is_bullish=True,
            confidence=74.0,
            raw_confidence=72.0,
            entry=1260.0,
            sl=1240.0,
            tp1=1290.0,
            tp2=1310.0,
            base_probs=(0.72, 0.68, 0.74),
            telemetry={"rsi": 58.0, "meta_note": "merged"},
            explanation={"source": "TEST_MOCK"},
            pipeline_components={"ensemble": True},
        )
        with patch("app.analytics.smart_scanner.resolve_universe_tickers", return_value=["RELIANCE.NS"]), \
             patch("app.analytics.smart_scanner.ModelRegistry.load_champion", return_value=(_DummyChamp(), {"features": ["rsi"], "version": "test_v1", "champion_f1": 0.7})), \
             patch("app.analytics.smart_scanner.get_macro_regime", return_value={"regime_verdict": "BULL_EXPANSION", "nifty_trend_short": "BULLISH", "nifty_trend_intraday": "BULLISH", "vix_close": 14.0, "vix_status": "NORMAL"}), \
             patch("app.analytics.smart_scanner.get_portfolio_heat_status", return_value={"current_heat_pct": 0.0}), \
             patch("app.analytics.smart_scanner.get_bulk_live_quotes_with_meta", return_value={}), \
             patch("app.analytics.smart_scanner.get_live_quote_with_meta", return_value=None), \
             patch("app.analytics.smart_scanner.save_ml_trade", return_value=None), \
             patch("app.analytics.smart_scanner.ProcessPoolExecutor") as mock_pool, \
             patch.object(asyncio.BaseEventLoop, "run_in_executor", new=lambda self_loop, ex, fn, *args: asyncio.sleep(0, result=[mock_q])):
            mock_pool.return_value.__enter__.return_value = MagicMock()
            ss_res = asyncio.run(SmartScannerPipeline.run_sweep_batch(timeframe="swing", custom_tickers=["RELIANCE.NS"], min_confidence=50.0))
        self.assertEqual(ss_res["status"], "SUCCESS")
        self.assertEqual(len(ss_res["candidates"]), 1)
        tc = ss_res["candidates"][0]
        self.assertEqual(tc["base_probs"], {"rf": 72.0, "gb": 68.0, "svc": 74.0})
        self.assertEqual(tc["explanation"]["meta_note"], "merged")

        # 3. qlib_engine.scanners.QlibScanners.run_swing_scan: rank-preserving probability in [42%, 82%]
        syms = [f"QST{i:02d}" for i in range(6)]
        cal = list(pd.date_range("2026-10-01", periods=45, freq="B"))
        latest_d = cal[-1]
        idx_f = pd.MultiIndex.from_product([[latest_d], syms], names=["datetime", "instrument"])
        df_feat = pd.DataFrame({"KBAR0": np.linspace(0.1, 0.6, 6)}, index=idx_f)
        idx_p = pd.MultiIndex.from_product([syms, cal[-2:]], names=["instrument", "datetime"])
        df_px = pd.DataFrame({
            "$close": np.repeat(np.array([500.0, 502.0]), 6),
            "$high": np.repeat(np.array([508.0, 510.0]), 6),
            "$low": np.repeat(np.array([492.0, 494.0]), 6),
        }, index=idx_p)

        class _QModel:
            def predict(self, vals):
                return np.array([0.01, 0.02, 0.03, 0.04, 0.06, 0.09])

        mock_adapter = MagicMock()
        mock_adapter.check_freshness.return_value = {"data_status": "FRESH", "authoritative_latest_timestamp": str(latest_d)[:10], "qlib_provider_latest_timestamp": str(latest_d)[:10], "data_lag_minutes": 0}
        mock_adapter.normalize_symbol.side_effect = lambda t: (t.replace(".NS", ""), t)
        mock_d = MagicMock()
        mock_d.calendar.return_value = cal
        mock_d.features.return_value = df_px
        mock_alpha_cls = MagicMock()
        mock_alpha_cls.return_value.fetch.return_value = df_feat
        with patch("app.qlib_engine.scanners._get_active_adapter", return_value=mock_adapter), \
             patch("app.qlib_engine.scanners.QlibModelRegistry.load_active_model", return_value=(_QModel(), {"model_id": "m1", "artifact_sha256": "a" * 64, "feature_handler": "Alpha158"})), \
             patch("app.qlib_engine.scanners.resolve_universe_tickers", return_value=[f"{s}.NS" for s in syms]), \
             patch("app.qlib_engine.scanners.D", mock_d), \
             patch("qlib.contrib.data.handler.Alpha158", mock_alpha_cls), \
             patch("app.analytics.macro_engine.get_macro_regime", return_value={"regime_verdict": "BULL_EXPANSION", "nifty_trend_short": "BULLISH", "nifty_trend_intraday": "BULLISH"}), \
             patch("app.analytics.macro_engine.is_direction_permitted", return_value=(True, "OK")), \
             patch("app.data.market_provider.get_bulk_live_quotes_with_meta", return_value={}), \
             patch("app.data.market_provider.get_live_quote_with_meta", return_value=None), \
             patch("app.qlib_engine.scanners.QlibVirtualTracker.record_recommendation", return_value=None), \
             patch("app.qlib_engine.scanners.MasterLogger.log_event", return_value=None):
            qs_res = QlibScanners.run_swing_scan(universe="NIFTY_500", top_k=6, min_score=0.0)
        recs = qs_res["recommendations"]
        self.assertGreaterEqual(len(recs), 4)
        self.assertGreater(recs[0]["confidence"], recs[-1]["confidence"])
        self.assertTrue(all(42.0 <= r["confidence"] <= 82.0 for r in recs))

        # 4. consensus_scanner.run_consensus_scan: qlib_solo score, INTRADAY SELL F&O block & L5/F&O telemetry
        c_db = sqlite3.connect(self.db_path)
        c_db.execute("CREATE TABLE IF NOT EXISTS fno_universe_cache (symbol TEXT PRIMARY KEY);")
        c_db.execute("CREATE TABLE IF NOT EXISTS fno_option_chain_cache (symbol TEXT PRIMARY KEY, pcr REAL, bias TEXT, buildup TEXT, max_pain REAL, fetched_at TEXT, freshness_state TEXT);")
        c_db.execute("INSERT OR REPLACE INTO fno_universe_cache VALUES ('RELIANCE');")
        now_fno_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        c_db.execute("INSERT OR REPLACE INTO fno_option_chain_cache VALUES ('RELIANCE', 1.35, 'BULLISH', 'LONG BUILDUP', 2500.0, ?, 'FRESH');", (now_fno_s,))
        c_db.commit()
        c_db.close()

        q_intra = {
            "status": "SUCCESS",
            "opportunities": [
                {"ticker": "RELIANCE.NS", "direction": "BUY", "confidence": 72.0, "entry_price": 2500.0, "stop_loss": 2475.0, "target_price": 2550.0, "atr_14": 20.0},
                {"ticker": "ILLIQSHORT.NS", "direction": "SELL", "confidence": 70.0, "entry_price": 500.0, "stop_loss": 510.0, "target_price": 485.0, "atr_14": 6.0},
                {"ticker": "QSOLO1.NS", "direction": "BUY", "score": 0.66, "entry_price": 800.0, "stop_loss": 790.0, "target_price": 820.0, "atr_14": 7.0},
            ],
            "rejected": [],
        }
        l_intra = {
            "status": "SUCCESS",
            "candidates": [
                {"ticker": "RELIANCE.NS", "direction": "BULLISH", "is_bullish": True, "confidence": 70.0, "entry": 2500.0, "sl": 2475.0, "tp1": 2550.0, "tp2": 2570.0, "base_probs": {"rf": 70.0, "gb": 70.0, "svc": 70.0}, "explanation": {}},
                {"ticker": "ILLIQSHORT.NS", "direction": "BEARISH", "is_bullish": False, "confidence": 70.0, "entry": 500.0, "sl": 510.0, "tp1": 485.0, "tp2": 480.0, "base_probs": {"rf": 30.0, "gb": 30.0, "svc": 30.0}, "explanation": {}},
            ],
            "summary": {},
        }
        stream_mock = MagicMock()
        stream_mock.get_live_microstructure.return_value = {"obi_l5": 0.42, "spread_bps": 4.5, "microprice": 2500.05, "is_crossed_book": False, "has_l1_depth": True}
        with patch("app.analytics.universe_config.resolve_universe_tickers", return_value=["RELIANCE.NS", "ILLIQSHORT.NS", "QSOLO1.NS"]), \
             patch("app.qlib_engine.scanners.QlibScanners.run_intraday_scan", return_value=q_intra), \
             patch("app.analytics.smart_scanner.SmartScannerPipeline.run_sweep_batch", new=AsyncMock(return_value=l_intra)), \
             patch("app.data.upstox_provider.fetch_upstox_bulk_quotes", return_value={"RELIANCE.NS": {"ltp": 2502.0, "vwap": 2500.0, "open": 2498.0}, "ILLIQSHORT.NS": {"ltp": 499.0, "vwap": 501.0, "open": 502.0}}), \
             patch("app.data.upstox_stream_service.get_stream_service", return_value=stream_mock), \
             patch("app.analytics.sector_engine.SectorEngine.get_sector_leaderboard", return_value={}), \
             patch("app.analytics.sector_engine.SectorEngine.is_sector_aligned", return_value=(True, "Aligned", {"sector": "ENERGY", "sector_pct_from_open": 0.8, "sector_trend": "UP"})), \
             patch("app.analytics.macro_engine.get_macro_regime", return_value={"regime_verdict": "BULL_EXPANSION"}), \
             patch("app.analytics.macro_engine.is_direction_permitted", return_value=(True, "Aligned")), \
             patch("app.analytics.consensus_learning_engine.ConsensusLearningEngine.get_current_weights", return_value={"w_qlib": 0.5, "w_legacy": 0.5}), \
             patch("app.analytics.consensus_learning_engine.ConsensusLearningEngine.get_cusum_status", return_value={"conviction_penalty_pct": 0.0, "status": "NORMAL"}), \
             patch.object(ConsensusScanner, "_save_latest_scan", return_value=None), \
             patch("app.analytics.consensus_tracker.ConsensusTracker.save_consensus_trade", return_value=None), \
             patch("app.analytics.consensus_tracker.ConsensusTracker.log_shadow_candidates", return_value=None), \
             patch("app.analytics.consensus_game_engine.ConsensusGameEngine.sync_and_dispatch_arena_alerts", return_value=None), \
             patch("app.analytics.consensus_scanner.MasterLogger.log_event", return_value=None):
            cs_res = asyncio.run(ConsensusScanner.run_consensus_scan(strategy="INTRADAY", top_k=5))
        by_sym = {u["symbol"]: u for u in cs_res["unanimous_trades"]}
        self.assertIn("RELIANCE", by_sym)
        self.assertTrue(by_sym["RELIANCE"]["is_actionable"])
        self.assertEqual(by_sym["RELIANCE"]["l5_obi"], 0.42)
        self.assertEqual(by_sym["RELIANCE"]["fno_pcr"], 1.35)
        self.assertEqual(by_sym["RELIANCE"]["fno_buildup"], "LONG BUILDUP")
        self.assertIn("ILLIQSHORT", by_sym)
        self.assertFalse(by_sym["ILLIQSHORT"]["is_actionable"])
        self.assertIn("NON_FNO_SHORT_BLOCKED", by_sym["ILLIQSHORT"]["precision_reasons"])
        self.assertEqual(len(cs_res["qlib_solo"]), 1)
        self.assertEqual(cs_res["qlib_solo"][0]["score"], 66.0)


if __name__ == "__main__":
    unittest.main()
