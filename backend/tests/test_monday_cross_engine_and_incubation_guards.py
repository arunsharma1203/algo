"""Isolated Monday live-safety guard tests (0 bytes modified in V1 or V2 Paper).

Verifies:
  1. Bidirectional V1 <-> V2 Live cross-engine interlock:
       - V2 Live refuses arming (409 / RuntimeError) when V1 is armed or holds open live positions.
       - If V2 Live was armed first and V1 arms/opens second, V2 Live auto-disarms new entries
         (`BLOCKED_V1_LIVE_ARMED_PRIORITY`) while keeping protective exits active for open packages.
  2. Cold-start non-creation: V2 Live GET /status and Consensus V3 firewall never create cold SQLite DBs.
  3. Consensus V3 `_is_option_sniffer_armed()` detects V2 Live (memory & read-only DB fallback)
     and enforces the reserved Upstox margin fence.
  4. Consensus V3 locks live Book-2 MIS routing behind `PAPER_INCUBATION_LOSS_SHIELD` until
     >= 60 shadow sessions AND positive empirical OOS net P&L, while allowing `BOOK1_SWING_CNC_ONLY`
     and continuing parallel `PAPER_SHADOW` Book-2 tracking.
"""

import os
import sqlite3
import sys
import tempfile
import types
import unittest
from datetime import datetime
from unittest.mock import patch

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.analytics.consensus_v3.arena_execution_bridge import (  # noqa: E402
    MODE_BOOK1_SWING_CNC,
    MODE_BOOK2_INTRADAY_MIS,
    MODE_DUAL_FUNDED_ARENA,
    ConsensusArenaExecutionBridge,
)
from app.analytics.option_sniffer_v2_live import (  # noqa: E402
    MockV2BrokerClient,
    V2LiveExecutionEngine,
    get_option_sniffer_v2_live_engine,
    reset_option_sniffer_v2_live_engine,
    set_v2_live_test_db_override,
)
from app.analytics.option_sniffer_v2_live.v2_live_ledger import now_ist_date  # noqa: E402
from app.api import option_sniffer_v2_live_api  # noqa: E402


def _sample_v2_single_signal(sig_id: str = "sig_guard_001") -> dict:
    return {
        "signal_id": sig_id,
        "session_date": now_ist_date(),
        "book_id": "V2_BOOK_B_PAID_FLOW",
        "protocol_profile_id": "V2_BOOK_B_FROZEN_PAPER",
        "structure": "SINGLE_LONG",
        "quote_fresh_ok": True,
        "buy_leg": {
            "instrument_key": "NSE_FO|47836",
            "trading_symbol": "NIFTY 25700 PE 01 DEC 26",
            "option_type": "PE",
            "strike": 25700.0,
            "qty": 65,
            "lot_size": 65,
            "limit_price": 180.0,
            "order_type": "LIMIT",
            "stop_trigger_price": 152.0,
            "stop_limit_price": 150.5,
        },
    }


def _seed_minimal_arena_db(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("CREATE TABLE IF NOT EXISTS fno_universe_cache (symbol TEXT PRIMARY KEY);")
    cur.execute(
        "CREATE TABLE IF NOT EXISTS ohlcv (ticker TEXT, date TEXT, timeframe TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL);"
    )
    cur.execute("INSERT OR IGNORE INTO fno_universe_cache (symbol) VALUES ('FNO01'), ('LAURUSLABS');")
    cur.execute(
        "INSERT INTO ohlcv VALUES ('LAURUSLABS.NS', '2026-10-19 09:15:00', '15m', 900.0, 905.0, 895.0, 902.0, 250000.0);"
    )
    conn.commit()
    conn.close()


class TestMondayCrossEngineAndIncubationGuards(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.v2_live_db = os.path.join(self._td.name, "v2_live.db")
        self.arena_db = os.path.join(self._td.name, "arena.db")
        reset_option_sniffer_v2_live_engine()
        set_v2_live_test_db_override(self.v2_live_db)

    def tearDown(self) -> None:
        reset_option_sniffer_v2_live_engine()
        set_v2_live_test_db_override(None)
        self._td.cleanup()

    def test_01_v2_live_blocks_arm_when_v1_armed_or_holding_live_positions(self) -> None:
        broker = MockV2BrokerClient(available_margin_inr=200000.0)
        eng = V2LiveExecutionEngine(
            db_path=self.v2_live_db,
            broker_client=broker,
            initial_pin="1234",
            log_pin_on_boot=False,
            order_poll_interval_sec=0.0,
            enforce_v1_live_interlock=True,
        )

        # Subcase A: V1 Bridge singleton loaded & armed in sys.modules (zero V1 files imported or mutated)
        v1_mod_name = "app.analytics.option_sniffer_advance_live.advance_live_bridge"
        prev_v1_mod = sys.modules.get(v1_mod_name)
        fake_v1_mod = types.ModuleType(v1_mod_name)
        fake_bridge = types.SimpleNamespace(
            is_live_armed=True,
            get_active_live_positions=lambda: [],
        )
        fake_v1_mod._BRIDGE_INSTANCE = fake_bridge  # type: ignore[attr-defined]
        sys.modules[v1_mod_name] = fake_v1_mod
        try:
            st = eng.get_status(include_paper_baseline=False)
            self.assertTrue(st["v1_live_conflict"]["active"])
            self.assertTrue(st["v1_live_conflict"]["v1_armed"])
            self.assertEqual(st["v1_live_conflict"]["source"], "V1_BRIDGE_MEMORY")

            with self.assertRaises(RuntimeError):
                eng.arm_live(pin="1234", human_confirmed=True, selected_books=["V2_BOOK_B_PAID_FLOW"])

            # Verify HTTP route translates RuntimeError -> 409 Conflict cleanly
            with patch.object(option_sniffer_v2_live_api, "get_option_sniffer_v2_live_engine", return_value=eng):
                with self.assertRaises(option_sniffer_v2_live_api.HTTPException) as ctx:
                    option_sniffer_v2_live_api.post_v2_live_arm(
                        payload={
                            "pin": "1234",
                            "human_confirmed": True,
                            "selected_books": ["V2_BOOK_B_PAID_FLOW"],
                            "live_book_scope": "BOOK_B_ONLY",
                        },
                        _operator={"authorized": True},
                    )
                self.assertEqual(ctx.exception.status_code, 409)
        finally:
            if prev_v1_mod is not None:
                sys.modules[v1_mod_name] = prev_v1_mod
            else:
                sys.modules.pop(v1_mod_name, None)

        # Subcase B: V1 bridge unloaded, read-only SQLite fallback detects open V1 live shadow package
        fake_v1_db = os.path.join(self._td.name, "fake_market_data.db")
        c = sqlite3.connect(fake_v1_db)
        c.execute(
            "CREATE TABLE option_advance_live_shadow_packages (id INTEGER PRIMARY KEY, execution_tier TEXT, state TEXT);"
        )
        c.execute(
            "CREATE TABLE option_advance_live_order_intents (id INTEGER PRIMARY KEY, state TEXT, exit_state TEXT);"
        )
        c.execute(
            "INSERT INTO option_advance_live_shadow_packages (execution_tier, state) VALUES ('LIVE_ARMED', 'OPEN_HEDGED');"
        )
        c.commit()
        c.close()

        db_mod_name = "app.data.database"
        prev_db_mod = sys.modules.get(db_mod_name)
        fake_db_mod = types.ModuleType(db_mod_name)
        fake_db_mod._TEST_DB_PATH = fake_v1_db  # type: ignore[attr-defined]
        sys.modules.pop(v1_mod_name, None)
        sys.modules[db_mod_name] = fake_db_mod
        try:
            st_sql = eng.get_status(include_paper_baseline=False)
            self.assertTrue(st_sql["v1_live_conflict"]["active"])
            self.assertEqual(st_sql["v1_live_conflict"]["v1_active_live_positions"], 1)
            self.assertEqual(st_sql["v1_live_conflict"]["source"], "V1_SQLITE_READONLY")
            with self.assertRaises(RuntimeError):
                eng.arm_live(pin="1234", human_confirmed=True, selected_books=["V2_BOOK_B_PAID_FLOW"])
        finally:
            if prev_v1_mod is not None:
                sys.modules[v1_mod_name] = prev_v1_mod
            if prev_db_mod is not None:
                sys.modules[db_mod_name] = prev_db_mod
            else:
                sys.modules.pop(db_mod_name, None)

    def test_02_v2_live_auto_disarms_new_entries_when_v1_armed_second_preserving_open_exits(self) -> None:
        v1_state = {"active": False, "v1_armed": False, "v1_active_live_positions": 0}
        broker = MockV2BrokerClient(available_margin_inr=200000.0)
        eng = V2LiveExecutionEngine(
            db_path=self.v2_live_db,
            broker_client=broker,
            initial_pin="4321",
            log_pin_on_boot=False,
            order_poll_interval_sec=0.0,
            enforce_v1_live_interlock=True,
            v1_conflict_checker=lambda: dict(v1_state),
        )

        # V2 arms first and opens a SINGLE_LONG package while V1 is disarmed
        eng.arm_live(
            pin="4321",
            human_confirmed=True,
            selected_books=["V2_BOOK_B_PAID_FLOW"],
            max_open_packages=2,
        )
        open_res = eng.submit_entry_signal(_sample_v2_single_signal("sig_open_before_v1"))
        self.assertTrue(open_res["ok"])
        pkg_id = open_res["package"]["live_package_id"]

        # Operator later arms V1 -> next V2 entry auto-disarms V2 new entries!
        v1_state.update({"active": True, "v1_armed": True})
        blocked_res = eng.submit_entry_signal(_sample_v2_single_signal("sig_blocked_after_v1"))
        self.assertFalse(blocked_res["ok"])
        self.assertEqual(blocked_res["status"], "BLOCKED_V1_LIVE_ARMED_PRIORITY")
        self.assertFalse(eng.get_status(include_paper_baseline=False)["armed"])

        # Crucially, the already-open V2 live package can still be exited / protected cleanly!
        ex_res = eng.exit_live_package(live_package_id=pkg_id, reason="PROTECTIVE_EXIT_AFTER_V1_SUPERSEDE", exit_price=200.0)
        self.assertTrue(ex_res["ok"])
        self.assertEqual(ex_res["package"]["state"], "CLOSED")

    def test_03_cold_start_v2_status_and_consensus_firewall_create_zero_cold_dbs(self) -> None:
        cold_v2_db = os.path.join(self._td.name, "never_created_v2_live.db")
        set_v2_live_test_db_override(cold_v2_db)
        reset_option_sniffer_v2_live_engine()
        _seed_minimal_arena_db(self.arena_db)
        bridge = ConsensusArenaExecutionBridge(db_path=self.arena_db, session_id="fw_test")

        with patch("app.analytics.option_sniffer_advance_live.get_advance_live_bridge", return_value=types.SimpleNamespace(is_live_armed=False)), \
             patch("app.analytics.option_sniffer.option_live_adapter.get_option_live_adapter", return_value=types.SimpleNamespace(_is_live_armed=False)):
            st_v2 = option_sniffer_v2_live_api.get_v2_live_status(include_paper_baseline=False)
            self.assertFalse(st_v2["armed"])
            self.assertFalse(os.path.exists(cold_v2_db), "Cold V2 GET /status must not create DB!")

            armed, src = bridge._is_option_sniffer_armed()
            self.assertFalse(armed)
            self.assertEqual(src, "DISARMED")
            self.assertFalse(os.path.exists(cold_v2_db), "Cold Consensus firewall probe must not create V2 DB!")

            # Arm V2 Live -> Consensus firewall detects V2 Live BOTH in memory and via DB read-only fallback
            reset_option_sniffer_v2_live_engine()
            eng = get_option_sniffer_v2_live_engine(
                db_path=cold_v2_db,
                broker_client=MockV2BrokerClient(available_margin_inr=150000.0),
                initial_pin="7777",
            )
            eng.arm_live(pin="7777", human_confirmed=True, selected_books=["V2_BOOK_B_PAID_FLOW"])

            armed_mem, src_mem = bridge._is_option_sniffer_armed()
            self.assertTrue(armed_mem)
            self.assertEqual(src_mem, "OPTION_SNIFFER_V2_LIVE_ARMED")

            with patch.object(bridge, "_fetch_upstox_readiness", return_value={"token_valid": True, "available_margin": 110000.0}):
                fw_blk = bridge._check_option_sniffer_margin_firewall(25000.0)
                self.assertFalse(fw_blk["allowed"])
                self.assertEqual(fw_blk["reserve_floor_inr"], 90000.0)
                self.assertEqual(fw_blk["sniffer_source"], "OPTION_SNIFFER_V2_LIVE_ARMED")

            # Clear in-memory singleton (simulating separate lookup before V2 singleton loaded) -> SQLite RO still detects armed state!
            reset_option_sniffer_v2_live_engine()
            armed_sql, src_sql = bridge._is_option_sniffer_armed()
            self.assertTrue(armed_sql)
            self.assertEqual(src_sql, "OPTION_SNIFFER_V2_LIVE_ARMED")

    def test_04_consensus_v3_blocks_live_book2_mis_during_incubation_while_allowing_book1_cnc_and_parallel_shadow(self) -> None:
        _seed_minimal_arena_db(self.arena_db)
        bridge = ConsensusArenaExecutionBridge(
            db_path=self.arena_db,
            session_id="inc_guard",
            enforce_book2_incubation_gate=True,
        )

        with patch.object(
            bridge,
            "_fetch_upstox_readiness",
            return_value={"token_valid": True, "available_margin": 500000.0, "is_read_only_token": False, "static_ip_matched": True},
        ), patch.object(bridge, "_is_option_sniffer_armed", return_value=(False, "DISARMED")):
            # Default DUAL_FUNDED_CASH_ARENA and BOOK2_INTRADAY_MIS_SNIFFER MUST be blocked during Book-2 incubation
            for bad_mode in (MODE_DUAL_FUNDED_ARENA, MODE_BOOK2_INTRADAY_MIS):
                bridge.set_execution_mode(bad_mode)
                st_bad = bridge.get_live_status()
                self.assertFalse(st_bad["readiness"]["live_trading_eligible"])
                self.assertFalse(st_bad["book2_incubation_gate"]["eligible_for_live_mis"])
                self.assertTrue(
                    any("BOOK2_MIS_LOCKED_BY_INCUBATION_LOSS_SHIELD" in b for b in st_bad["readiness"]["blockers"]),
                    f"Missing incubation blocker for {bad_mode}: {st_bad['readiness']['blockers']}",
                )
                arm_bad = bridge.arm_live_trading(pin=bridge.current_pin)
                self.assertEqual(arm_bad["status"], "BLOCKED")

            # BOOK1_SWING_CNC_ONLY MUST remain eligible and arm cleanly
            bridge.set_execution_mode(MODE_BOOK1_SWING_CNC)
            st_b1 = bridge.get_live_status()
            self.assertTrue(st_b1["readiness"]["live_trading_eligible"], f"Unexpected blockers: {st_b1['readiness']['blockers']}")
            arm_b1 = bridge.arm_live_trading(pin=bridge.current_pin)
            self.assertEqual(arm_b1["status"], "ARMED")

            # Defense-in-depth: even if execution_mode were toggled back to DUAL_FUNDED_CASH_ARENA after arming,
            # live Book-2 MIS reservation MUST return [] (`0` live MIS orders!), while parallel PAPER_SHADOW still records!
            bridge.set_execution_mode(MODE_DUAL_FUNDED_ARENA)
            sigs = [
                {
                    "book": "BOOK2_INTRADAY_MIS_SNIFFER",
                    "ticker": "FNO01.NS",
                    "symbol": "FNO01",
                    "instrument_key": "NSE_EQ|INE000001001",
                    "direction": "SELL",
                    "signal_close_px": 498.0,
                    "limit_entry_px": 500.0,
                    "stop_loss_px": 510.0,
                    "scheduled_exit_hm": "15:10",
                    "liq_1pct_bar_inr": 500000.0,
                }
            ]
            with patch.object(bridge, "_route_upstox_equity_order") as m_route:
                live_blocked = bridge.reserve_book2_pending_limit_orders(
                    sigs,
                    now_dt=datetime(2026, 10, 19, 10, 0, 0),
                    allow_broker_probe=False,
                    force_shadow_session=False,
                )
                self.assertEqual(live_blocked, [])
                m_route.assert_not_called()

            shadow_ords = bridge.reserve_book2_pending_limit_orders(
                sigs,
                now_dt=datetime(2026, 10, 19, 10, 0, 0),
                allow_broker_probe=False,
                force_shadow_session=True,
            )
            self.assertEqual(len(shadow_ords), 1)
            self.assertEqual(shadow_ords[0]["execution_env"], "PAPER_SHADOW")
            bridge.disarm_live_trading()


if __name__ == "__main__":
    unittest.main()
