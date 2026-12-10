import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.analytics.consensus_v3.arena_execution_bridge import (  # noqa: E402
    MODE_BOOK1_SWING_CNC,
    MODE_DUAL_FUNDED_ARENA,
    ConsensusArenaExecutionBridge,
)


def _create_base_tables(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE fno_universe_cache (symbol TEXT PRIMARY KEY);")
    conn.execute(
        "CREATE TABLE ohlcv (ticker TEXT, date TEXT, timeframe TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL);"
    )
    return conn


def _make_leader(sym_root: str, sector: str, px: float, rank: float = 0.92) -> dict:
    return {
        "ticker": f"{sym_root}.NS",
        "symbol": sym_root,
        "sector": sector,
        "instrument_key": f"NSE_EQ|INE{sym_root[:6]:0<6}01",
        "close_px": px,
        "close": px,
        "vol60_ann_pct": 28.0,
        "qlib_pct_rank": rank,
        "sma_alignment_ok": True,
    }


class TestConsensusV3CircuitBreakerIsolationAndGapStops(unittest.TestCase):
    def test_book1_cnc_loss_does_not_trip_intraday_circuit_breaker_in_either_close_path(self):
        """
        Book-1 multi-week CNC losses exceeding 1.25% of funded capital (-₹1,000 on ₹80k)
        must update arena realized_pnl_inr cleanly WITHOUT tripping the intraday circuit
        breaker or blocking subsequent Book-1 rebalances / 4-gate refills.
        Tested for BOTH `_close_position_in_tx` and `_finalize_broker_confirmed_flat_in_tx`.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_p = os.path.join(tmp, "b1_cb_iso.db")
            conn = _create_base_tables(db_p)
            day0 = "2026-10-05"
            day1 = "2026-10-06"
            for root in ("ALPHA", "BETA", "GAMMA"):
                conn.execute("INSERT INTO fno_universe_cache VALUES (?)", (root,))
                conn.execute(
                    "INSERT INTO ohlcv VALUES (?, ?, '1d', 1000.0, 1005.0, 995.0, 1000.0, 200000.0)",
                    (f"{root}.NS", day0),
                )
                conn.execute(
                    "INSERT INTO ohlcv VALUES (?, ?, '1d', 1000.0, 1005.0, 995.0, 1000.0, 200000.0)",
                    (f"{root}.NS", day1),
                )
            conn.commit()
            conn.close()

            bridge = ConsensusArenaExecutionBridge(db_path=db_p, session_id="b1_iso")
            bridge.configure_arena_capital(80000.0, MODE_BOOK1_SWING_CNC, reset_ledger=True)
            l_alpha = _make_leader("ALPHA", "IT", 1000.0, rank=0.95)
            l_beta = _make_leader("BETA", "PHARMA", 1000.0, rank=0.93)
            l_gamma = _make_leader("GAMMA", "BANKING", 1000.0, rank=0.91)

            reb0 = bridge.execute_book1_scheduled_rebalance(
                {"as_of_date": day0, "candidates": []},
                {
                    "as_of_date": day0,
                    "macro_shield": {"regime": "BULL_FULL_DEPLOYMENT", "target_slots": 8},
                    "approved_rebalance_leaders": [l_alpha, l_beta],
                },
                force=True,
                now_dt=datetime.strptime(f"{day0} 09:20:00", "%Y-%m-%d %H:%M:%S"),
                live_quotes={"ALPHA.NS": {"price": 1000.0}, "BETA.NS": {"price": 1000.0}},
            )
            self.assertEqual(reb0["opened"], 2)

            # Close ALPHA via `_close_position_in_tx` for a ~ -₹1,500 loss (> 1.25% halt floor of -₹1,000)
            with bridge._conn() as c2:
                pos_alpha = c2.execute(
                    "SELECT * FROM consensus_v3_positions WHERE ticker = 'ALPHA.NS' AND status = 'OPEN'"
                ).fetchone()
                c_res = bridge._close_position_in_tx(
                    c2, pos_alpha, 925.0, "INTRACYCLE_SMA200_TREND_BREAKDOWN",
                    f"{day1} 09:20:00", day1, session_id=pos_alpha["session_id"],
                )
                c2.commit()
            self.assertTrue(c_res["closed"])
            self.assertLessEqual(c_res["net_pnl_inr"], -1400.0)

            acct_after_close = bridge.get_arena_accounting(
                now_dt=datetime.strptime(f"{day1} 09:20:00", "%Y-%m-%d %H:%M:%S")
            )
            self.assertFalse(acct_after_close["circuit_breaker"]["is_session_halted"])
            self.assertAlmostEqual(acct_after_close["realized_pnl_inr"], c_res["net_pnl_inr"], places=2)

            # Close BETA via `_reconcile_broker_confirmed_flat_position` for another ~ -₹1,500 loss
            with bridge._conn() as c2:
                pos_beta = c2.execute(
                    "SELECT * FROM consensus_v3_positions WHERE ticker = 'BETA.NS' AND status = 'OPEN'"
                ).fetchone()
                f_res = bridge._reconcile_broker_confirmed_flat_position(
                    c2, pos_beta, {}, {"day_sell_price": 925.0}, f"{day1} 09:20:00", day1,
                    "RECONCILED_BROKER_CONFIRMED_FLAT",
                )
                c2.commit()
            self.assertTrue(f_res["closed"])
            self.assertLessEqual(f_res["net_pnl_inr"], -1400.0)

            acct_after_flat = bridge.get_arena_accounting(
                now_dt=datetime.strptime(f"{day1} 09:20:00", "%Y-%m-%d %H:%M:%S")
            )
            self.assertFalse(acct_after_flat["circuit_breaker"]["is_session_halted"])
            self.assertAlmostEqual(
                acct_after_flat["realized_pnl_inr"],
                round(c_res["net_pnl_inr"] + f_res["net_pnl_inr"], 2),
                places=2,
            )

            # Verify risk ledger was NOT latched for Book-1 CNC exits
            with bridge._conn() as c2:
                led = c2.execute("SELECT * FROM consensus_v3_risk_ledger").fetchall()
                self.assertEqual(len(led), 0)

            # Subsequent midcycle refill AND scheduled rebalance must NOT return SKIPPED_CIRCUIT_BREAKER
            topup = bridge.deploy_midcycle_inflow_4gate(
                {"as_of_date": day1, "candidates": []},
                {
                    "as_of_date": day1,
                    "macro_shield": {"regime": "BULL_FULL_DEPLOYMENT", "target_slots": 8},
                    "approved_rebalance_leaders": [l_gamma],
                },
                now_dt=datetime.strptime(f"{day1} 09:20:00", "%Y-%m-%d %H:%M:%S"),
                live_quotes={"GAMMA.NS": {"price": 1000.0}},
            )
            self.assertNotEqual(topup["status"], "SKIPPED_CIRCUIT_BREAKER")

            reb1 = bridge.execute_book1_scheduled_rebalance(
                {"as_of_date": day1, "candidates": []},
                {
                    "as_of_date": day1,
                    "macro_shield": {"regime": "BULL_FULL_DEPLOYMENT", "target_slots": 8},
                    "approved_rebalance_leaders": [l_gamma],
                },
                force=False,
                now_dt=datetime.strptime(f"{day1} 09:20:00", "%Y-%m-%d %H:%M:%S"),
                live_quotes={"GAMMA.NS": {"price": 1000.0}},
            )
            self.assertNotEqual(reb1["status"], "SKIPPED_CIRCUIT_BREAKER")

    def test_book2_mis_loss_still_trips_circuit_breaker_and_permits_only_defensive_shield_sells(self):
        """
        Book-2 MIS intraday losses <= -1.25% (-₹1,000 on ₹80k) MUST trip the circuit breaker,
        blocking new Book-2 entries / normal Book-1 buys, while STILL permitting protective
        MACRO_SHIELD_SLOT_STEPDOWN and MACRO_BEAR_SHIELD_CASH_EXIT sells with ZERO new buys.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_p = os.path.join(tmp, "b2_cb_shield.db")
            conn = _create_base_tables(db_p)
            day0 = "2026-10-05"
            day1 = "2026-10-06"
            stocks = [
                ("ALPHA", "IT", 1000.0, 0.96),
                ("BETA", "PHARMA", 1000.0, 0.94),
                ("GAMMA", "AUTO", 1000.0, 0.92),
                ("DELTA", "METALS", 1000.0, 0.90),
                ("EPSLN", "BANKING", 1000.0, 0.99),
            ]
            for sym_root, _, px, _ in stocks:
                conn.execute("INSERT INTO fno_universe_cache VALUES (?)", (sym_root,))
                for d_s in (day0, day1):
                    conn.execute(
                        "INSERT INTO ohlcv VALUES (?, ?, '1d', ?, ?, ?, ?, 200000.0)",
                        (f"{sym_root}.NS", d_s, px, px + 5.0, px - 5.0, px),
                    )
            # 15m bars for day1 Book-2 MIS entry at 500 -> SL stop-out causing >₹1,000 loss
            conn.execute("INSERT INTO fno_universe_cache VALUES ('SNIFF')")
            conn.execute(
                "INSERT INTO ohlcv VALUES ('SNIFF.NS', ?, '15m', 500.0, 502.0, 498.0, 500.0, 500000.0)",
                (f"{day1} 10:15:00",),
            )
            conn.execute(
                "INSERT INTO ohlcv VALUES ('SNIFF.NS', ?, '15m', 500.0, 520.0, 499.0, 518.0, 500000.0)",
                (f"{day1} 10:30:00",),
            )
            conn.commit()
            conn.close()

            bridge = ConsensusArenaExecutionBridge(db_path=db_p, session_id="b2_halt_test")
            bridge.configure_arena_capital(100000.0, MODE_DUAL_FUNDED_ARENA, reset_ledger=True)
            leaders = [_make_leader(s, sec, px, r) for s, sec, px, r in stocks[:4]]
            live_q = {f"{s}.NS": {"price": px} for s, _, px, _ in stocks}

            # Open 4 Book-1 positions (dual-funded 100k -> 80k B1 budget -> 4 slots max)
            reb0 = bridge.execute_book1_scheduled_rebalance(
                {"as_of_date": day0, "candidates": []},
                {
                    "as_of_date": day0,
                    "macro_shield": {"regime": "BULL_FULL_DEPLOYMENT", "target_slots": 8},
                    "approved_rebalance_leaders": leaders,
                },
                force=True,
                now_dt=datetime.strptime(f"{day0} 09:20:00", "%Y-%m-%d %H:%M:%S"),
                live_quotes=live_q,
            )
            self.assertEqual(reb0["opened"], 4)

            # Insert & stop-out a Book-2 MIS position for -₹1,200+ loss
            with bridge._conn() as c2:
                c2.execute(
                    """
                    INSERT INTO consensus_v3_positions (
                        position_id, session_id, order_id, book, product_type, ticker, symbol,
                        instrument_key, direction, shares, entry_price, invested_notional_inr,
                        margin_used_inr, effective_leverage, margin_source, stop_loss_px,
                        scheduled_exit, status, execution_env, current_price, unrealized_pnl_inr,
                        entry_time, details_json
                    ) VALUES (
                        'pos_mis_loss', ?, NULL, 'BOOK2_INTRADAY_MIS_SNIFFER', 'MIS', 'SNIFF.NS', 'SNIFF',
                        'NSE_EQ|INESNIFF01', 'SELL', 65, 500.0, 32500.0, 6500.0, 5.0, 'MIS_5X',
                        520.0, '15:10', 'OPEN', 'PAPER_SHADOW', 500.0, 0.0, ?, '{}'
                    )
                    """,
                    (bridge.shadow_session_id, f"{day1} 10:15:05"),
                )
                c2.commit()

            rec_mis = bridge.reconcile_orders_and_positions(
                live_quotes={},
                now_dt=datetime.strptime(f"{day1} 10:45:05", "%Y-%m-%d %H:%M:%S"),
            )
            self.assertEqual(rec_mis["closed"], 1)

            acct_halted = bridge.get_arena_accounting(
                now_dt=datetime.strptime(f"{day1} 10:46:00", "%Y-%m-%d %H:%M:%S")
            )
            self.assertTrue(acct_halted["circuit_breaker"]["is_session_halted"])

            # Normal rebalance WITHOUT shield stepdown MUST still be skipped when halted
            cands_bull = [
                {"ticker": f"{s}.NS", "symbol": s, "close": px, "sma_alignment_ok": True, "qlib_pct_rank": r}
                for s, _, px, r in stocks
            ]
            reb_skip = bridge.execute_book1_scheduled_rebalance(
                {"as_of_date": day1, "candidates": cands_bull},
                {
                    "as_of_date": day1,
                    "macro_shield": {"regime": "BULL_FULL_DEPLOYMENT", "target_slots": 8},
                    "approved_rebalance_leaders": [_make_leader("EPSLN", "BANKING", 1000.0, 0.99)],
                },
                force=False,
                now_dt=datetime.strptime(f"{day1} 11:00:00", "%Y-%m-%d %H:%M:%S"),
                live_quotes=live_q,
            )
            self.assertEqual(reb_skip["status"], "SKIPPED_CIRCUIT_BREAKER")

            # New Book-2 entries & 4-gate midcycle refills MUST remain blocked
            self.assertEqual(
                bridge.deploy_midcycle_inflow_4gate(
                    {"as_of_date": day1, "candidates": cands_bull},
                    {
                        "as_of_date": day1,
                        "macro_shield": {"regime": "BULL_FULL_DEPLOYMENT", "target_slots": 8},
                        "approved_rebalance_leaders": [_make_leader("EPSLN", "BANKING", 1000.0, 0.99)],
                    },
                    now_dt=datetime.strptime(f"{day1} 11:01:00", "%Y-%m-%d %H:%M:%S"),
                    live_quotes=live_q,
                )["status"],
                "SKIPPED_CIRCUIT_BREAKER",
            )

            # Case A: CAUTIOUS_HALF_SHIELD (target_slots=4/8 -> 2 slots) MUST close 2 excess positions,
            # open 0 new ones (even though EPSLN ranks higher), and tag risk-reduction-only!
            reb_stepdown = bridge.execute_book1_scheduled_rebalance(
                {"as_of_date": day1, "candidates": cands_bull},
                {
                    "as_of_date": day1,
                    "macro_shield": {"regime": "CAUTIOUS_HALF_SHIELD", "target_slots": 4},
                    "approved_rebalance_leaders": [_make_leader("EPSLN", "BANKING", 1000.0, 0.99)],
                },
                force=False,
                now_dt=datetime.strptime(f"{day1} 11:05:00", "%Y-%m-%d %H:%M:%S"),
                live_quotes=live_q,
            )
            self.assertEqual(reb_stepdown["status"], "REBALANCED")
            self.assertTrue(reb_stepdown.get("circuit_breaker_risk_reduction_only"))
            self.assertEqual(reb_stepdown["closed"], 2)
            self.assertEqual(reb_stepdown["retained"], 2)
            self.assertEqual(reb_stepdown["opened"], 0)
            stepdown_ids = {c["position_id"] for c in reb_stepdown["closed_positions"]}
            closed_after_step = [
                p for p in bridge.get_positions_and_reservations()["closed_positions"]
                if p["position_id"] in stepdown_ids
            ]
            self.assertEqual(
                {c["exit_reason"] for c in closed_after_step},
                {"MACRO_SHIELD_SLOT_STEPDOWN"},
            )

            # Also verify if hysteresis drops retained < target_slots while halted, last_book1_rebalance_date is NOT stamped
            cands_drop_one = [
                {"ticker": "ALPHA.NS", "symbol": "ALPHA", "close": 1000.0, "sma_alignment_ok": False, "qlib_pct_rank": 0.50},
                {"ticker": "BETA.NS", "symbol": "BETA", "close": 1000.0, "sma_alignment_ok": True, "qlib_pct_rank": 0.94},
                {"ticker": "EPSLN.NS", "symbol": "EPSLN", "close": 1000.0, "sma_alignment_ok": True, "qlib_pct_rank": 0.99},
            ]
            # Wait 0 days with target_slots=1 from 2 open positions so shield_stepdown_needed is True,
            # while hysteresis closes ALPHA and target_slots=1 -> Wait: use a fresh check where target_slots=1 and both fail -> 0 retained < 1 target!
            reb_bear = bridge.execute_book1_scheduled_rebalance(
                {"as_of_date": day1, "candidates": cands_drop_one},
                {
                    "as_of_date": day1,
                    "macro_shield": {"regime": "CAUTIOUS_HALF_SHIELD", "target_slots": 2},
                    "approved_rebalance_leaders": [_make_leader("EPSLN", "BANKING", 1000.0, 0.99)],
                },
                force=False,
                now_dt=datetime.strptime(f"{day1} 11:10:00", "%Y-%m-%d %H:%M:%S"),
                live_quotes=live_q,
            )
            self.assertEqual(reb_bear["opened"], 0)

            # Case B: MACRO_BEAR_SHIELD (target_slots=0) closes all remaining positions with 0 buys
            reb_cash = bridge.execute_book1_scheduled_rebalance(
                {"as_of_date": day1, "candidates": cands_bull},
                {
                    "as_of_date": day1,
                    "macro_shield": {"regime": "MACRO_BEAR_SHIELD", "target_slots": 0},
                    "approved_rebalance_leaders": [],
                },
                force=False,
                now_dt=datetime.strptime(f"{day1} 11:15:00", "%Y-%m-%d %H:%M:%S"),
                live_quotes=live_q,
            )
            self.assertEqual(reb_cash["status"], "REBALANCED")
            self.assertEqual(reb_cash["opened"], 0)
            self.assertEqual(len(bridge.get_positions_and_reservations()["open_positions"]), 0)

    def test_circuit_breaker_does_not_stamp_rebalance_date_if_buys_blocked(self):
        """When halted shield-stepdown leaves rem_b1_open_cnt < target_slots, rebalance date must stay unstamped."""
        with tempfile.TemporaryDirectory() as tmp:
            db_p = os.path.join(tmp, "cb_stamp.db")
            conn = _create_base_tables(db_p)
            day0, day1 = "2026-10-05", "2026-10-06"
            for s in ("S1", "S2", "S3", "S4"):
                conn.execute("INSERT INTO fno_universe_cache VALUES (?)", (s,))
                for d_s in (day0, day1):
                    conn.execute(
                        "INSERT INTO ohlcv VALUES (?, ?, '1d', 1000.0, 1005.0, 995.0, 1000.0, 200000.0)",
                        (f"{s}.NS", d_s),
                    )
            conn.commit()
            conn.close()

            bridge = ConsensusArenaExecutionBridge(db_path=db_p, session_id="cb_stamp")
            bridge.configure_arena_capital(80000.0, MODE_BOOK1_SWING_CNC, reset_ledger=True)
            reb0 = bridge.execute_book1_scheduled_rebalance(
                {"as_of_date": day0, "candidates": []},
                {
                    "as_of_date": day0,
                    "macro_shield": {"regime": "BULL_FULL_DEPLOYMENT", "target_slots": 8},
                    "approved_rebalance_leaders": [_make_leader(s, sec, 1000.0) for s, sec in [("S1", "IT"), ("S2", "PHARMA"), ("S3", "AUTO")]],
                },
                force=True,
                now_dt=datetime.strptime(f"{day0} 09:20:00", "%Y-%m-%d %H:%M:%S"),
                live_quotes={f"{s}.NS": {"price": 1000.0} for s in ("S1", "S2", "S3", "S4")},
            )
            self.assertEqual(reb0["opened"], 3)

            # Trip circuit breaker directly on day1 via a Book-2 MIS loss
            with bridge._conn() as c2:
                bridge._record_intraday_circuit_breaker_loss_in_tx(c2, bridge.shadow_session_id, day1, f"{day1} 10:00:00", -1500.0)
                c2.commit()

            # Shield stepdown to 2 slots, where ALL 3 existing holdings fail SMA alignment -> 0 retained < 2 target_slots!
            reb1 = bridge.execute_book1_scheduled_rebalance(
                {
                    "as_of_date": day1,
                    "candidates": [
                        {"ticker": s + ".NS", "symbol": s, "close": 1000.0, "sma_alignment_ok": (s == "S4"), "qlib_pct_rank": 0.95 if s == "S4" else 0.4}
                        for s in ("S1", "S2", "S3", "S4")
                    ],
                },
                {
                    "as_of_date": day1,
                    "macro_shield": {"regime": "CAUTIOUS_HALF_SHIELD", "target_slots": 4},
                    "approved_rebalance_leaders": [_make_leader("S4", "BANKING", 1000.0, 0.95)],
                },
                force=False,
                now_dt=datetime.strptime(f"{day1} 10:15:00", "%Y-%m-%d %H:%M:%S"),
                live_quotes={f"{s}.NS": {"price": 1000.0} for s in ("S1", "S2", "S3", "S4")},
            )
            self.assertEqual(reb1["closed"], 3)
            self.assertEqual(reb1["opened"], 0)
            acct1 = bridge.get_arena_accounting(now_dt=datetime.strptime(f"{day1} 10:16:00", "%Y-%m-%d %H:%M:%S"))
            # last_book1_rebalance_date MUST still be day0 (NOT stamped to day1 while buys were blocked!)
            self.assertEqual(acct1["last_book1_rebalance_date"], day0)

    def test_gap_aware_structural_stop_pricing_buy_and_sell(self):
        """
        In backtest/paper mode (`live_quotes={}`), `STRUCTURAL_STOP_HIT` must price gap-through
        bars conservatively at bar open (`min(sl, open)` for BUY, `max(sl, open)` for SELL),
        while normal intraday stop breaches continue filling at `sl`.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_p = os.path.join(tmp, "gap_sl.db")
            conn = _create_base_tables(db_p)
            day_open = "2026-10-05"
            day_test = "2026-10-06"
            for s in ("GAPLONG", "INTRACELONG", "GAPSHORT"):
                conn.execute("INSERT INTO fno_universe_cache VALUES (?)", (s,))
            # Day test bars for CNC (1d):
            conn.execute(
                "INSERT INTO ohlcv VALUES ('GAPLONG.NS', ?, '1d', 810.0, 830.0, 800.0, 820.0, 100000.0)",
                (day_test,),
            )
            conn.execute(
                "INSERT INTO ohlcv VALUES ('INTRACELONG.NS', ?, '1d', 950.0, 960.0, 850.0, 870.0, 100000.0)",
                (day_test,),
            )
            # Day test 15m bars for MIS short:
            conn.execute(
                "INSERT INTO ohlcv VALUES ('GAPSHORT.NS', ?, '15m', 1000.0, 1005.0, 995.0, 1000.0, 100000.0)",
                (f"{day_test} 09:45:00",),
            )
            conn.execute(
                "INSERT INTO ohlcv VALUES ('GAPSHORT.NS', ?, '15m', 1050.0, 1060.0, 1040.0, 1055.0, 100000.0)",
                (f"{day_test} 10:00:00",),
            )
            conn.commit()
            conn.close()

            bridge = ConsensusArenaExecutionBridge(db_path=db_p, session_id="gap_sl_test")
            bridge.configure_arena_capital(400000.0, MODE_DUAL_FUNDED_ARENA, reset_ledger=True)
            with bridge._conn() as c2:
                c2.executemany(
                    """
                    INSERT INTO consensus_v3_positions (
                        position_id, session_id, order_id, book, product_type, ticker, symbol,
                        instrument_key, direction, shares, entry_price, invested_notional_inr,
                        margin_used_inr, effective_leverage, margin_source, stop_loss_px,
                        scheduled_exit, status, execution_env, current_price, unrealized_pnl_inr,
                        entry_time, details_json
                    ) VALUES (?, ?, NULL, ?, ?, ?, ?, '', ?, 10, 1000.0, 10000.0, 10000.0, 1.0, 'TEST', ?, ?, 'OPEN', 'PAPER_SHADOW', 1000.0, 0.0, ?, '{}')
                    """,
                    [
                        ("pos_gap_long", bridge.shadow_session_id, "BOOK1_SWING_CNC_CORE", "CNC", "GAPLONG.NS", "GAPLONG", "BUY", 860.0, "20D_SCHEDULED_REBALANCE", f"{day_open} 09:20:00"),
                        ("pos_intra_long", bridge.shadow_session_id, "BOOK1_SWING_CNC_CORE", "CNC", "INTRACELONG.NS", "INTRACELONG", "BUY", 860.0, "20D_SCHEDULED_REBALANCE", f"{day_open} 09:20:00"),
                        ("pos_gap_short", bridge.shadow_session_id, "BOOK2_INTRADAY_MIS_SNIFFER", "MIS", "GAPSHORT.NS", "GAPSHORT", "SELL", 1020.0, "15:10", f"{day_test} 09:45:05"),
                    ],
                )
                c2.commit()

            # Reconcile MIS intraday at 10:15:05 (before 15:10 MIS squareoff) and CNC at 15:35:00
            rec_mis = bridge.reconcile_orders_and_positions(
                live_quotes={},
                now_dt=datetime.strptime(f"{day_test} 10:15:05", "%Y-%m-%d %H:%M:%S"),
                check_intracycle_breakdown=False,
            )
            self.assertEqual(rec_mis["closed"], 1)
            rec_cnc = bridge.reconcile_orders_and_positions(
                live_quotes={},
                now_dt=datetime.strptime(f"{day_test} 15:35:00", "%Y-%m-%d %H:%M:%S"),
                check_intracycle_breakdown=False,
            )
            self.assertEqual(rec_cnc["closed"], 2)
            by_pid = {p["position_id"]: p for p in bridge.get_positions_and_reservations()["closed_positions"]}
            self.assertEqual(by_pid["pos_gap_long"]["exit_reason"], "STRUCTURAL_STOP_HIT")
            self.assertEqual(by_pid["pos_gap_long"]["exit_price"], 810.0)
            self.assertEqual(by_pid["pos_intra_long"]["exit_price"], 860.0)
            self.assertEqual(by_pid["pos_gap_short"]["exit_reason"], "STRUCTURAL_STOP_HIT")
            self.assertEqual(by_pid["pos_gap_short"]["exit_price"], 1050.0)

    def test_next_open_breakdown_timing_with_check_intracycle_breakdown_flag(self):
        """
        `check_intracycle_breakdown=False` at day T 15:35 must suppress same-bar close breakdown
        exit on day T, while `check_intracycle_breakdown=True` at day T+1 09:20 exits strictly
        at day T+1's opening price (eliminating same-close lookahead).
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_p = os.path.join(tmp, "nxo_bd.db")
            conn = _create_base_tables(db_p)
            conn.execute("INSERT INTO fno_universe_cache VALUES ('BRKDN')")
            base_d = datetime(2026, 1, 1)
            rows = []
            for i in range(205):
                d_s = (base_d + timedelta(days=i)).strftime("%Y-%m-%d")
                px = 900.0 + i * 0.5
                rows.append(("BRKDN.NS", d_s, "1d", px, px + 5.0, px - 5.0, px, 100000.0))
            entry_d = (base_d + timedelta(days=204)).strftime("%Y-%m-%d")
            day_t = (base_d + timedelta(days=205)).strftime("%Y-%m-%d")
            day_t1 = (base_d + timedelta(days=206)).strftime("%Y-%m-%d")
            # Day T closes at 920 (< SMA200 ~ 951 -> triggers SMA200 trend breakdown on Day T close), still above -14% SL (861.72)
            rows.append(("BRKDN.NS", day_t, "1d", 995.0, 996.0, 918.0, 920.0, 150000.0))
            # Day T+1 opens -9.5% lower at 880.0 (still above -14% SL of 861.72 so SMA200 breakdown executes at 880.0!)
            rows.append(("BRKDN.NS", day_t1, "1d", 880.0, 885.0, 875.0, 882.0, 150000.0))
            conn.executemany("INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
            conn.commit()
            conn.close()

            bridge = ConsensusArenaExecutionBridge(db_path=db_p, session_id="nxo_bd_test")
            bridge.configure_arena_capital(80000.0, MODE_BOOK1_SWING_CNC, reset_ledger=True)
            bridge.execute_book1_scheduled_rebalance(
                {"as_of_date": entry_d, "candidates": []},
                {
                    "as_of_date": entry_d,
                    "macro_shield": {"regime": "BULL_FULL_DEPLOYMENT", "target_slots": 8},
                    "approved_rebalance_leaders": [_make_leader("BRKDN", "PHARMA", 1002.0, 0.95)],
                },
                force=True,
                now_dt=datetime.strptime(f"{entry_d} 15:00:00", "%Y-%m-%d %H:%M:%S"),
                live_quotes={"BRKDN.NS": {"price": 1002.0}},
            )

            # Day T EOD with check_intracycle_breakdown=False MUST NOT fill on Day T's 920 close
            r_eod = bridge.reconcile_orders_and_positions(
                live_quotes={},
                now_dt=datetime.strptime(f"{day_t} 15:35:00", "%Y-%m-%d %H:%M:%S"),
                check_intracycle_breakdown=False,
            )
            self.assertEqual(r_eod["closed"], 0)

            # Day T+1 09:20 open with check_intracycle_breakdown=True MUST exit at 880.0 open
            r_nxo = bridge.reconcile_orders_and_positions(
                live_quotes={"BRKDN.NS": {"price": 880.0}},
                now_dt=datetime.strptime(f"{day_t1} 09:20:00", "%Y-%m-%d %H:%M:%S"),
                check_intracycle_breakdown=True,
            )
            self.assertEqual(r_nxo["closed"], 1)
            closed_p = bridge.get_positions_and_reservations()["closed_positions"][0]
            self.assertEqual(closed_p["exit_reason"], "INTRACYCLE_SMA200_TREND_BREAKDOWN")
            self.assertEqual(closed_p["exit_price"], 880.0)

    def test_paper_shadow_corp_action_guard_vs_genuine_gap_crash(self):
        """
        In `PAPER_SHADOW` Book-1 CNC reconciliation, an unadjusted >40% corporate demerger/split
        jump must exit cleanly at `prev_mark_px` via `CORP_ACTION_GUARD_EXIT`, while a genuine
        -19% crash still executes at gap-aware `STRUCTURAL_STOP_HIT`.
        """
        with tempfile.TemporaryDirectory() as tmp:
            db_p = os.path.join(tmp, "corp_guard.db")
            conn = _create_base_tables(db_p)
            day_open = "2026-04-16"
            day_test = "2026-04-30"
            for s in ("DEMERGER", "REALCRASH"):
                conn.execute("INSERT INTO fno_universe_cache VALUES (?)", (s,))
            conn.execute(
                "INSERT INTO ohlcv VALUES ('DEMERGER.NS', ?, '1d', 380.0, 385.0, 370.0, 375.0, 5000000.0)",
                (day_test,),
            )
            conn.execute(
                "INSERT INTO ohlcv VALUES ('REALCRASH.NS', ?, '1d', 810.0, 825.0, 805.0, 815.0, 2000000.0)",
                (day_test,),
            )
            conn.commit()
            conn.close()

            bridge = ConsensusArenaExecutionBridge(db_path=db_p, session_id="corp_guard_test")
            bridge.configure_arena_capital(80000.0, MODE_BOOK1_SWING_CNC, reset_ledger=True)
            with bridge._conn() as c2:
                c2.executemany(
                    """
                    INSERT INTO consensus_v3_positions (
                        position_id, session_id, order_id, book, product_type, ticker, symbol,
                        instrument_key, direction, shares, entry_price, invested_notional_inr,
                        margin_used_inr, effective_leverage, margin_source, stop_loss_px,
                        scheduled_exit, status, execution_env, current_price, unrealized_pnl_inr,
                        entry_time, details_json
                    ) VALUES (?, ?, NULL, 'BOOK1_SWING_CNC_CORE', 'CNC', ?, ?, '', 'BUY', 10, 1000.0, 10000.0, 10000.0, 1.0, 'TEST', 860.0, '20D_SCHEDULED_REBALANCE', 'OPEN', 'PAPER_SHADOW', 1000.0, 0.0, ?, '{}')
                    """,
                    [
                        ("pos_demerger", bridge.shadow_session_id, "DEMERGER.NS", "DEMERGER", f"{day_open} 09:20:00"),
                        ("pos_crash", bridge.shadow_session_id, "REALCRASH.NS", "REALCRASH", f"{day_open} 09:20:00"),
                    ],
                )
                c2.commit()

            rec = bridge.reconcile_orders_and_positions(
                live_quotes={},
                now_dt=datetime.strptime(f"{day_test} 15:35:00", "%Y-%m-%d %H:%M:%S"),
                check_intracycle_breakdown=False,
            )
            self.assertEqual(rec["closed"], 2)
            by_pid = {p["position_id"]: p for p in bridge.get_positions_and_reservations()["closed_positions"]}
            self.assertEqual(by_pid["pos_demerger"]["exit_reason"], "CORP_ACTION_GUARD_EXIT")
            self.assertEqual(by_pid["pos_demerger"]["exit_price"], 1000.0)
            self.assertEqual(by_pid["pos_crash"]["exit_reason"], "STRUCTURAL_STOP_HIT")
            self.assertEqual(by_pid["pos_crash"]["exit_price"], 810.0)


if __name__ == "__main__":
    unittest.main()
