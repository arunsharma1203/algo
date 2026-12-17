"""Regression & invariant tests for Consensus V3 A+ upgrades (strictly isolated)."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.analytics.consensus_v3.arena_execution_bridge import (  # noqa: E402
    MODE_BOOK1_SWING_CNC,
    MODE_DUAL_FUNDED_ARENA,
    ConsensusArenaExecutionBridge,
)
from app.analytics.consensus_v3.baseline_engine import (  # noqa: E402
    compute_pairwise_60d_return_corr,
    exceeds_portfolio_correlation_cap,
)
from app.analytics.consensus_v3.consensus_arbiter import ExitController  # noqa: E402
from app.analytics.consensus_v3.math_and_costs import round_nse_eq_tick  # noqa: E402


def _seed_corr_db(db_path: str) -> str:
    """Seeds 35 daily bars with correlated (STOCKA, STOCKB) and negatively correlated (STOCKC)."""
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE ohlcv (ticker TEXT, date TEXT, timeframe TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL);")
    base = datetime(2026, 10, 1)
    p_a, p_b, p_c = 1000.0, 500.0, 800.0
    rows = []
    last_d = ""
    for i in range(35):
        d = (base + timedelta(days=i)).strftime("%Y-%m-%d")
        last_d = d
        r = 0.015 if (i % 2 == 0) else -0.008
        r_c = -0.012 if (i % 2 == 0) else 0.014
        p_a *= (1.0 + r)
        p_b *= (1.0 + r * 0.95)
        p_c *= (1.0 + r_c)
        for sym, px in (("STOCKA.NS", p_a), ("STOCKB.NS", p_b), ("STOCKC.NS", p_c)):
            rows.append((sym, d, "1d", px, px * 1.01, px * 0.99, px, 1000000.0))
    conn.executemany("INSERT INTO ohlcv VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return last_d


class TestConsensusV3APlusUpgrades(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "cv3_aplus.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_pairwise_60d_corr_cap_blocks_correlated_and_allows_uncorrelated_book1_leader(self):
        last_d = _seed_corr_db(self.db_path)
        conn = sqlite3.connect(self.db_path)
        c_ab = compute_pairwise_60d_return_corr(conn, "STOCKA.NS", "STOCKB.NS", as_of_date=last_d)
        c_ac = compute_pairwise_60d_return_corr(conn, "STOCKA.NS", "STOCKC.NS", as_of_date=last_d)
        self.assertIsNotNone(c_ab)
        self.assertGreater(c_ab, 0.95)
        self.assertIsNotNone(c_ac)
        self.assertLess(c_ac, 0.0)

        hit_b, val_b, _ = exceeds_portfolio_correlation_cap(conn, "STOCKB.NS", ["STOCKA.NS"], last_d, max_corr=0.55)
        hit_c, _, _ = exceeds_portfolio_correlation_cap(conn, "STOCKC.NS", ["STOCKA.NS"], last_d, max_corr=0.55)
        self.assertTrue(hit_b)
        self.assertGreater(val_b, 0.55)
        self.assertFalse(hit_c)
        # Missing / insufficient bars degrade gracefully (never block)
        hit_small, _, _ = exceeds_portfolio_correlation_cap(conn, "UNKNOWN.NS", ["STOCKA.NS"], last_d, max_corr=0.55)
        self.assertFalse(hit_small)
        conn.close()

        bridge = ConsensusArenaExecutionBridge(db_path=self.db_path, session_id="t_corr")
        bridge.configure_arena_capital(100000.0, execution_mode=MODE_BOOK1_SWING_CNC, book1_max_slots=2)

        now_dt = datetime.strptime(f"{last_d} 16:00:00", "%Y-%m-%d %H:%M:%S")
        snap = {"as_of_date": last_d, "candidates": []}
        arb_b1 = {
            "as_of_date": last_d,
            "macro_shield": {"target_slots": 8},
            "approved_rebalance_leaders": [
                {"ticker": "STOCKA.NS", "symbol": "STOCKA", "sector": "BANKING", "instrument_key": "NSE_EQ|A", "close_px": 1000.0, "vol60_ann_pct": 25.0, "qlib_pct_rank": 0.99},
                {"ticker": "STOCKB.NS", "symbol": "STOCKB", "sector": "IT_TECH", "instrument_key": "NSE_EQ|B", "close_px": 500.0, "vol60_ann_pct": 25.0, "qlib_pct_rank": 0.95},
                {"ticker": "STOCKC.NS", "symbol": "STOCKC", "sector": "PHARMA_HEALTH", "instrument_key": "NSE_EQ|C", "close_px": 800.0, "vol60_ann_pct": 25.0, "qlib_pct_rank": 0.90},
            ],
        }
        quotes = {
            "STOCKA.NS": {"price": 1000.0, "is_realtime": True, "source": "test"},
            "STOCKB.NS": {"price": 500.0, "is_realtime": True, "source": "test"},
            "STOCKC.NS": {"price": 800.0, "is_realtime": True, "source": "test"},
        }
        res = bridge.execute_book1_scheduled_rebalance(snap, arb_b1, force=True, now_dt=now_dt, live_quotes=quotes)
        opened = [p["ticker"] for p in res["opened_positions"]]
        # Even though STOCKB is in a DIFFERENT sector (IT_TECH vs BANKING), corr > 0.55 skips it and picks STOCKC!
        self.assertEqual(opened, ["STOCKA.NS", "STOCKC.NS"])

    def test_book1_wide_breakeven_ratchet_activates_at_20pct_not_15pct(self):
        _seed_corr_db(self.db_path)
        bridge = ConsensusArenaExecutionBridge(db_path=self.db_path, session_id="t_b1_ratchet")
        with bridge._conn() as conn:
            conn.execute(
                """
                INSERT INTO consensus_v3_positions (
                    position_id, session_id, book, product_type, ticker, symbol, instrument_key,
                    direction, shares, entry_price, invested_notional_inr, margin_used_inr,
                    stop_loss_px, initial_stop_loss_px, peak_price, scheduled_exit, status,
                    execution_env, current_price, unrealized_pnl_inr, entry_time, details_json
                ) VALUES ('p1', 't_b1_ratchet', 'BOOK1_SWING_CNC_CORE', 'CNC', 'RELIANCE.NS', 'RELIANCE', 'NSE_EQ|REL',
                          'BUY', 10, 1000.0, 10000.0, 10000.0, 860.0, 860.0, 1000.0,
                          '20D_SCHEDULED_REBALANCE', 'OPEN', 'PAPER_SHADOW', 1000.0, 0.0, '2026-12-01 09:15:00', '{}')
                """
            )
            conn.commit()

        # +15% gain -> must keep static -14% disaster SL (860.0)
        bridge.reconcile_orders_and_positions(
            live_quotes={"RELIANCE.NS": {"price": 1150.0, "is_realtime": True, "source": "test"}},
            now_dt=datetime(2026, 12, 5, 11, 0, 0),
            check_intracycle_breakdown=False,
        )
        with bridge._conn() as conn:
            r1 = conn.execute("SELECT stop_loss_px, peak_price FROM consensus_v3_positions WHERE position_id='p1'").fetchone()
        self.assertEqual(r1["stop_loss_px"], 860.0)
        self.assertEqual(r1["peak_price"], 1150.0)

        # +20% gain -> must lift stop_loss_px to entry * 1.005 (1005.0)
        bridge.reconcile_orders_and_positions(
            live_quotes={"RELIANCE.NS": {"price": 1200.0, "is_realtime": True, "source": "test"}},
            now_dt=datetime(2026, 12, 6, 11, 0, 0),
            check_intracycle_breakdown=False,
        )
        with bridge._conn() as conn:
            r2 = conn.execute("SELECT stop_loss_px, peak_price, status FROM consensus_v3_positions WHERE position_id='p1'").fetchone()
        self.assertEqual(r2["status"], "OPEN")
        self.assertEqual(r2["stop_loss_px"], 1005.0)
        self.assertEqual(r2["peak_price"], 1200.0)

        # Pullback to 1004.0 now triggers STRUCTURAL_STOP_HIT near breakeven instead of -14%
        bridge.reconcile_orders_and_positions(
            live_quotes={"RELIANCE.NS": {"price": 1004.0, "is_realtime": True, "source": "test"}},
            now_dt=datetime(2026, 12, 7, 11, 0, 0),
            check_intracycle_breakdown=False,
        )
        with bridge._conn() as conn:
            r3 = conn.execute("SELECT status, exit_reason, exit_price FROM consensus_v3_positions WHERE position_id='p1'").fetchone()
        self.assertEqual(r3["status"], "CLOSED")
        self.assertEqual(r3["exit_reason"], "STRUCTURAL_STOP_HIT")
        self.assertEqual(r3["exit_price"], 1004.0)

    def test_book1_live_gtt_place_modify_cancel_and_paper_firewall(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE ohlcv (ticker TEXT, date TEXT, timeframe TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL);")
        conn.commit()
        conn.close()

        bridge = ConsensusArenaExecutionBridge(db_path=self.db_path, session_id="t_gtt")
        # 1. PAPER_SHADOW firewall: _place_or_modify_book1_protective_gtt makes ZERO HTTP calls when disarmed
        with patch("requests.post") as mock_post:
            with bridge._conn() as c:
                res_id = bridge._place_or_modify_book1_protective_gtt(c, "pos_paper", "NSE_EQ|REL", 10, 860.0)
            self.assertIsNone(res_id)
            mock_post.assert_not_called()

        # 2. Armed LIVE_UPSTOX Book 1 entry places V3 GTT, +20% ratchet modifies it, live exit cancels BEFORE selling
        bridge._is_live_armed = True
        bridge._armed_for_date = "2026-12-17"
        with bridge._conn() as c:
            c.execute(
                """
                INSERT INTO consensus_v3_positions (
                    position_id, session_id, book, product_type, ticker, symbol, instrument_key,
                    direction, shares, entry_price, invested_notional_inr, margin_used_inr,
                    stop_loss_px, initial_stop_loss_px, peak_price, scheduled_exit, status,
                    execution_env, current_price, unrealized_pnl_inr, entry_time, details_json
                ) VALUES ('pos_live_1', ?, 'BOOK1_SWING_CNC_CORE', 'CNC', 'RELIANCE.NS', 'RELIANCE', 'NSE_EQ|INE002A01018',
                          'BUY', 10, 1000.0, 10000.0, 10000.0, 860.0, 860.0, 1000.0,
                          '20D_SCHEDULED_REBALANCE', 'OPEN', 'LIVE_UPSTOX', 1000.0, 0.0, '2026-12-17 09:30:00', '{}')
                """,
                (bridge.live_session_id,),
            )
            c.commit()

        events = []

        def fake_post(url, headers=None, json=None, proxies=None, timeout=5.0):
            events.append(("POST", url, json))
            m = MagicMock()
            m.status_code = 200
            m.content = b'{"status":"success"}'
            m.json.return_value = {"status": "success", "data": {"gtt_order_ids": ["GTT_LIVE_123"]}}
            return m

        def fake_put(url, headers=None, json=None, proxies=None, timeout=5.0):
            events.append(("PUT", url, json))
            m = MagicMock()
            m.status_code = 200
            m.content = b'{"status":"success"}'
            m.json.return_value = {"status": "success", "data": {"gtt_order_ids": ["GTT_LIVE_123"]}}
            return m

        def fake_delete(url, headers=None, json=None, proxies=None, timeout=5.0):
            events.append(("DELETE", url, json))
            m = MagicMock()
            m.status_code = 200
            m.content = b'{"status":"success"}'
            m.json.return_value = {"status": "success", "data": {"gtt_order_ids": ["GTT_LIVE_123"]}}
            return m

        with patch("app.data.upstox_provider.get_upstox_config", return_value={"algo_token": "tok_test_12345678901234567890"}), \
             patch("app.data.upstox_provider.get_upstox_token", return_value="tok_test_12345678901234567890"), \
             patch("app.data.market_provider.get_live_quote_with_meta", return_value={"price": 1000.0, "is_realtime": True, "source": "test"}), \
             patch("requests.post", side_effect=fake_post), \
             patch("requests.put", side_effect=fake_put), \
             patch("requests.delete", side_effect=fake_delete):
            with bridge._conn() as c:
                gid = bridge._place_or_modify_book1_protective_gtt(c, "pos_live_1", "NSE_EQ|INE002A01018", 10, 860.0)
                c.commit()
            self.assertEqual(gid, "GTT_LIVE_123")
            self.assertEqual(events[0][0], "POST")
            self.assertEqual(events[0][2]["product"], "D")
            self.assertEqual(events[0][2]["rules"][0]["trigger_price"], 860.0)

            # +20% gain modifies GTT stop up to 1005.0
            bridge.reconcile_orders_and_positions(
                live_quotes={"RELIANCE.NS": {"price": 1200.0, "is_realtime": True, "source": "test"}},
                now_dt=datetime(2026, 12, 17, 10, 0, 0),
                check_intracycle_breakdown=False,
            )
            self.assertEqual(events[1][0], "PUT")
            self.assertEqual(events[1][2]["gtt_order_id"], "GTT_LIVE_123")
            self.assertEqual(events[1][2]["rules"][0]["trigger_price"], 1005.0)

            # Even if bridge is DISARMED on Day 2, protective exit cancels GTT BEFORE probing/selling!
            bridge._is_live_armed = False
            with bridge._conn() as c:
                pos = c.execute("SELECT * FROM consensus_v3_positions WHERE position_id='pos_live_1'").fetchone()
                bridge._reconcile_live_exit(
                    c, pos, 1000.0, "STRUCTURAL_STOP_HIT", "2026-12-17 11:00:00",
                    is_emergency=True, allow_broker_inventory_probe=False,
                )
                after = c.execute("SELECT broker_gtt_id FROM consensus_v3_positions WHERE position_id='pos_live_1'").fetchone()
            self.assertEqual(events[2][0], "DELETE")
            self.assertEqual(events[2][2], {"gtt_order_id": "GTT_LIVE_123"})
            self.assertIsNone(after["broker_gtt_id"])

    def test_book2_sweep_stop_cap_1p8pct_and_1r_breakeven_lock(self):
        # 1. ExitController caps wide SWEEP_REVERSAL session_high stops at 1.8%
        plan = ExitController.build_book2_sniffer_exit_plan(
            {"atr_px": 15.0, "session_high": 1060.0, "session_low": 980.0},
            direction="SELL",
            limit_px=1000.0,
            playbook_family="SWEEP_REVERSAL",
        )
        self.assertEqual(plan["stop_loss_px"], round_nse_eq_tick(1018.0))
        self.assertEqual(plan["max_sweep_stop_pct"], 1.8)
        self.assertEqual(plan["breakeven_lock_r_multiple"], 1.0)

        # 2. +1.0R close-only breakeven lock protects winning Book 2 short on subsequent bars
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE ohlcv (ticker TEXT, date TEXT, timeframe TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL);")
        conn.commit()
        conn.close()

        bridge = ConsensusArenaExecutionBridge(db_path=self.db_path, session_id="t_b2_be")
        bridge.configure_arena_capital(100000.0, execution_mode=MODE_DUAL_FUNDED_ARENA)
        with bridge._conn() as c:
            c.execute(
                """
                INSERT INTO consensus_v3_positions (
                    position_id, session_id, book, product_type, ticker, symbol, instrument_key,
                    direction, shares, entry_price, invested_notional_inr, margin_used_inr,
                    stop_loss_px, initial_stop_loss_px, peak_price, scheduled_exit, status,
                    execution_env, current_price, unrealized_pnl_inr, entry_time, details_json
                ) VALUES ('p_b2', 't_b2_be', 'BOOK2_INTRADAY_MIS_SNIFFER', 'MIS', 'CUB.NS', 'CUB', 'NSE_EQ|CUB',
                          'SELL', 50, 1000.0, 50000.0, 10000.0, 1015.0, 1015.0, 1000.0,
                          '15:10', 'OPEN', 'PAPER_SHADOW', 1000.0, 0.0, '2026-12-17 10:00:00', '{}')
                """
            )
            c.commit()

        # +0.8R gain (988.0) -> SL must remain 1015.0
        bridge.reconcile_orders_and_positions(
            live_quotes={"CUB.NS": {"price": 988.0, "is_realtime": True, "source": "test"}},
            now_dt=datetime(2026, 12, 17, 10, 30, 0),
        )
        with bridge._conn() as c:
            s1 = c.execute("SELECT stop_loss_px FROM consensus_v3_positions WHERE position_id='p_b2'").fetchone()
        self.assertEqual(s1["stop_loss_px"], 1015.0)

        # +1.0R gain (985.0, profit = 15.0 == init_risk 15.0) -> tightens SL to 999.0 (entry * 0.999)
        bridge.reconcile_orders_and_positions(
            live_quotes={"CUB.NS": {"price": 985.0, "is_realtime": True, "source": "test"}},
            now_dt=datetime(2026, 12, 17, 11, 0, 0),
        )
        with bridge._conn() as c:
            s2 = c.execute("SELECT stop_loss_px, status FROM consensus_v3_positions WHERE position_id='p_b2'").fetchone()
        self.assertEqual(s2["status"], "OPEN")
        self.assertEqual(s2["stop_loss_px"], 999.0)


if __name__ == "__main__":
    unittest.main()
