import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.analytics.consensus_v3.arena_execution_bridge import (  # noqa: E402
    MODE_DUAL_FUNDED_ARENA,
    ConsensusArenaExecutionBridge,
)
from app.analytics.consensus_v3.orchestrator import ConsensusV3Orchestrator  # noqa: E402
from app.analytics.nlp_engine import FinBERTAnalyzer  # noqa: E402


class _SilentHangingProc:
    """Fake subprocess.Popen backed by real OS pipes that never writes to stdout."""

    def __init__(self, initial_lines=()):
        r_out, w_out = os.pipe()
        r_in, w_in = os.pipe()
        self._w_out = os.fdopen(w_out, "w", buffering=1)
        self._r_in = os.fdopen(r_in, "r")
        self.stdout = os.fdopen(r_out, "r")
        self.stdin = os.fdopen(w_in, "w", buffering=1)
        for line in initial_lines:
            self._w_out.write(line)
            self._w_out.flush()
        self.killed = False
        self.waited = False

    def poll(self):
        return -9 if self.killed else None

    def kill(self):
        self.killed = True
        for fh in (self._w_out, self._r_in, self.stdout, self.stdin):
            try:
                fh.close()
            except Exception:
                pass

    def wait(self, timeout=None):
        self.waited = True
        return -9


def _seed_minimal_v3_db(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("CREATE TABLE fno_universe_cache (symbol TEXT PRIMARY KEY);")
    cur.execute(
        "CREATE TABLE ohlcv (ticker TEXT, date TEXT, timeframe TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL);"
    )
    tickers = [f"TEST{i:02d}.NS" for i in range(1, 25)]
    for t in tickers:
        cur.execute("INSERT INTO fno_universe_cache (symbol) VALUES (?)", (t.replace(".NS", ""),))
    base_dt = datetime(2026, 11, 1)
    rows = []
    for idx, sym in enumerate(tickers):
        px = 200.0 + idx * 10.0
        for d in range(15):
            d_s = (base_dt + timedelta(days=d)).strftime("%Y-%m-%d")
            rows.append((sym, d_s, "1d", px, px * 1.01, px * 0.99, px * 1.005, 500000.0))
            for hm in ("09:15", "09:30", "09:45", "10:00", "10:15", "10:30"):
                rows.append((sym, f"{d_s} {hm}:00", "15m", px, px * 1.01, px * 0.99, px * 1.002, 100000.0))
    cur.executemany("INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


class TestConsensusV3NonblockingAndFinbertTimeout(unittest.TestCase):
    def test_finbert_startup_timeout_kills_worker_and_falls_back_to_vader(self):
        analyzer = FinBERTAnalyzer()
        analyzer.WORKER_STARTUP_TIMEOUT_SEC = 0.2
        fake_proc = _SilentHangingProc()
        try:
            with patch("importlib.util.find_spec", return_value=object()), patch(
                "subprocess.Popen", return_value=fake_proc
            ):
                t0 = time.monotonic()
                ok = analyzer._ensure_worker()
                elapsed = time.monotonic() - t0
                self.assertFalse(ok)
                self.assertLess(elapsed, 1.5)
                self.assertTrue(fake_proc.killed)
                self.assertTrue(analyzer._load_failed)
                scores = analyzer.polarity_scores("Strong quarterly profit beats estimates.")
                self.assertIn("compound", scores)
                self.assertGreater(scores["compound"], 0.0)
        finally:
            fake_proc.kill()

    def test_finbert_inference_timeout_kills_worker_and_falls_back_to_vader(self):
        analyzer = FinBERTAnalyzer()
        analyzer.WORKER_STARTUP_TIMEOUT_SEC = 1.0
        analyzer.WORKER_INFER_TIMEOUT_SEC = 0.2
        ready_msg = json.dumps({"ready": True, "device": "cpu"}) + "\n"
        fake_proc = _SilentHangingProc(initial_lines=[ready_msg])
        try:
            with patch("importlib.util.find_spec", return_value=object()), patch(
                "subprocess.Popen", return_value=fake_proc
            ):
                t0 = time.monotonic()
                scores = analyzer.polarity_scores("Company defaults on debt payment.")
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 1.5)
                self.assertTrue(fake_proc.killed)
                self.assertIsNone(analyzer._proc)
                self.assertIn("compound", scores)
                self.assertLess(scores["compound"], 0.0)
        finally:
            fake_proc.kill()

    def test_orchestrator_http_cold_start_single_flight_and_skips_sync_finbert(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_p = os.path.join(tmp, "orch_test.db")
            _seed_minimal_v3_db(db_p)
            orch = ConsensusV3Orchestrator(db_path=db_p, model_dir=os.path.join(tmp, "models"))

            calls = []
            gate = threading.Event()

            def _fake_arb_b1(snap, slot_cap_inr=50000.0, check_live_finbert=False):
                calls.append(bool(check_live_finbert))
                return {
                    "as_of_date": snap.get("as_of_date"),
                    "macro_shield": {"target_slots": 4},
                    "universe_evaluated": 0,
                    "approved_rebalance_leaders": [],
                    "abstained_count": 0,
                    "top_abstained_sample": [],
                }

            def _slow_b2_snap(*args, **kwargs):
                gate.wait(timeout=1.0)
                return {"as_of_ts": "2026-11-15 10:30:00", "bar_hm": "10:30", "items": [], "market_context": {}}

            RealThread = threading.Thread
            # Avoid spawning background FinBERT thread during this unit test of synchronous cold-start path
            with patch.object(orch.qlib_forecaster, "ensure_models_ready", return_value={"book1": {"artifact_sha256": "a"}, "book2": {"artifact_sha256": "b"}}), \
                 patch.object(orch.legacy_estimator, "ensure_ready", return_value={"artifact_sha256": "c", "qlib_inputs_used": 0}), \
                 patch.object(orch.qlib_forecaster, "score_book1_snapshot"), \
                 patch.object(orch.qlib_forecaster, "score_book2_snapshot"), \
                 patch("app.analytics.consensus_v3.orchestrator.BaselineEngine.build_book2_15m_snapshot", side_effect=_slow_b2_snap), \
                 patch("app.analytics.consensus_v3.orchestrator.BaselineEngine.build_book1_20d_snapshot", return_value={"as_of_date": "2026-11-15", "candidates": [], "macro_shield": {"target_slots": 4}}), \
                 patch("app.analytics.consensus_v3.orchestrator.ConsensusArbiter.arbitrate_book1_20d_rebalance", side_effect=_fake_arb_b1), \
                 patch("app.analytics.consensus_v3.orchestrator.ConsensusArbiter.arbitrate_book2_15m_sniffer", return_value={"approved_signals": [], "abstained_signals": [], "market_context": {}}), \
                 patch.object(orch.bridge, "get_live_status", return_value={"simulation_mode": True, "is_armed": False, "accounting": {"book1_slots": {"slot_cap_inr": 20000.0}, "book2_slots": {"slot_cap_inr": 20000.0}, "cash_conservation_invariant_ok": True}}), \
                 patch("app.analytics.consensus_v3.orchestrator.threading.Thread") as mock_thread:
                mock_thread.return_value = MagicMock()

                results = []
                errors = []
                def _worker(fn):
                    try:
                        results.append(fn())
                    except Exception as exc:
                        errors.append(repr(exc))

                t0 = time.monotonic()
                t1 = RealThread(target=_worker, args=(orch.get_workspace_status,))
                t2 = RealThread(target=_worker, args=(orch.get_signals_feed,))
                t1.start()
                t2.start()
                t1.join(timeout=2.0)
                t2.join(timeout=2.0)
                elapsed_http = time.monotonic() - t0

                self.assertEqual(errors, [])
                self.assertEqual(len(results), 2)
                # Cold-start HTTP reads returned non-blocking without waiting on snapshot/FinBERT
                self.assertLess(elapsed_http, 0.5)
                self.assertEqual(calls, [])
                # Exactly one background warm thread was scheduled
                self.assertEqual(mock_thread.call_count, 1)

                # Now invoke the background warm target directly and verify SQLite-first -> FinBERT-second
                gate.set()
                bg_target = mock_thread.call_args.kwargs["target"]
                bg_target()
                self.assertEqual(calls, [False, True])
                self.assertTrue(bool(orch._last_sweep_summary))
                self.assertFalse(orch._bg_warm_inflight)

    def test_disarmed_book2_reservations_stay_in_shadow_even_with_open_live_pos_and_reconciler_expires_stale_live_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_p = os.path.join(tmp, "bridge_iso.db")
            _seed_minimal_v3_db(db_p)
            bridge = ConsensusArenaExecutionBridge(db_path=db_p)
            bridge.configure_arena_capital(80000.0, MODE_DUAL_FUNDED_ARENA, reset_ledger=True)
            self.assertTrue(bridge.simulation_mode)

            # Seed an open LIVE_UPSTOX CNC position (causes bridge.session_id -> live_v3_upstox while disarmed)
            with bridge._conn() as conn:
                conn.execute(
                    """
                    INSERT INTO consensus_v3_positions (
                        position_id, session_id, book, product_type, ticker, symbol, instrument_key,
                        direction, shares, entry_price, invested_notional_inr, margin_used_inr,
                        stop_loss_px, status, execution_env, current_price, unrealized_pnl_inr, entry_time
                    ) VALUES ('live_pos_1', ?, 'BOOK1_SWING_CNC_CORE', 'CNC', 'MCX.NS', 'MCX', 'NSE_EQ|INE745G01043',
                              'BUY', 4, 4000.0, 16000.0, 16000.0, 3440.0, 'OPEN', 'LIVE_UPSTOX', 4000.0, 0.0, '2026-12-09 09:15:00')
                    """,
                    (bridge.live_session_id,),
                )
                # Seed a stale expired PAPER_SHADOW pending order that leaked into live_v3_upstox
                conn.execute(
                    """
                    INSERT INTO consensus_v3_pending_orders (
                        order_id, session_id, book, product_type, ticker, symbol, instrument_key,
                        direction, shares, signal_close_px, limit_price, reserved_cash_inr,
                        exposure_notional_inr, effective_leverage, margin_source, stop_loss_px,
                        scheduled_exit_hm, status, execution_env, created_at, expires_at
                    ) VALUES ('stale_live_pend_1', ?, 'BOOK2_INTRADAY_MIS_SNIFFER', 'MIS', 'LTIM.NS', 'LTIM',
                              'NSE_EQ|INE214T01019', 'SELL', 8, 4527.4, 4541.2, 7265.92, 36329.6, 5.0,
                              'UPSTOX_API_VAR_ELM', 4617.25, '15:10', 'PENDING_RESERVED', 'PAPER_SHADOW',
                              '2026-12-09 10:30:09', '2026-12-09 10:45:09')
                    """,
                    (bridge.live_session_id,),
                )
                conn.commit()

            # 1. Confirm new disarmed Book-2 reservation goes strictly to shadow_session_id
            sig = {
                "book": "BOOK2_INTRADAY_MIS_SNIFFER",
                "ticker": "TITAN.NS",
                "symbol": "TITAN",
                "instrument_key": "NSE_EQ|INE280A01028",
                "direction": "SELL",
                "signal_close_px": 4800.0,
                "limit_entry_px": 4810.0,
                "stop_loss_px": 4900.0,
                "liq_1pct_bar_inr": 100000.0,
                "telemetry": {"atr_pct": 1.8},
            }
            created = bridge.reserve_book2_pending_limit_orders(
                [sig],
                now_dt=datetime(2026, 12, 9, 10, 46, 0),
                allow_broker_probe=False,
            )
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0]["session_id"], bridge.shadow_session_id)

            # 2. Confirm reconciler expires the stale PAPER_SHADOW order in live_v3_upstox even after MCX closes
            with bridge._conn() as conn:
                conn.execute("UPDATE consensus_v3_positions SET status = 'CLOSED' WHERE position_id = 'live_pos_1'")
                conn.commit()
            bridge.reconcile_orders_and_positions(
                live_quotes={"LTIM.NS": {"price": 4529.0}},
                now_dt=datetime(2026, 12, 9, 10, 55, 0),
            )
            with bridge._conn() as conn:
                st_row = conn.execute(
                    "SELECT status FROM consensus_v3_pending_orders WHERE order_id = 'stale_live_pend_1'"
                ).fetchone()
                self.assertEqual(st_row["status"], "EXPIRED_UNFILLED")


if __name__ == "__main__":
    unittest.main()
