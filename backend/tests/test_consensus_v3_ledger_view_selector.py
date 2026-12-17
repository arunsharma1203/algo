"""Tests for the Consensus V3 read-only ledger view selector (LIVE_UPSTOX / PAPER_SHADOW / AUTO)."""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.analytics.consensus_v3.orchestrator import ConsensusV3Orchestrator  # noqa: E402
from app.api.consensus_v3_api import (  # noqa: E402
    get_v3_equity_curve,
    get_v3_performance,
    get_v3_positions,
)


def _seed_dual_ledger_positions(orch: ConsensusV3Orchestrator) -> None:
    """Seeds isolated OPEN and CLOSED trades in both PAPER_SHADOW and LIVE_UPSTOX ledgers."""
    bridge = orch.bridge
    with bridge._conn() as conn:
        # Paper shadow: 1 OPEN Book 1 + 1 CLOSED Book 2
        conn.execute(
            """
            INSERT INTO consensus_v3_positions (
                position_id, session_id, book, product_type, ticker, symbol, instrument_key,
                direction, shares, entry_price, invested_notional_inr, stop_loss_px,
                initial_stop_loss_px, peak_price, scheduled_exit, status, execution_env,
                current_price, unrealized_pnl_inr, entry_time, margin_used_inr, effective_leverage
            ) VALUES (
                'pos_paper_open_1', ?, 'BOOK1_SWING_CNC_CORE', 'CNC', 'LAURUSLABS.NS', 'LAURUSLABS',
                'NSE_EQ|INE947Q01028', 'BUY', 10, 500.0, 5000.0, 430.0, 430.0, 550.0,
                '20D_SCHEDULED_REBALANCE', 'OPEN', 'PAPER_SHADOW', 550.0, 500.0,
                '2026-12-01 09:15:12', 5000.0, 1.0
            )
            """,
            (bridge.shadow_session_id,),
        )
        conn.execute(
            """
            INSERT INTO consensus_v3_positions (
                position_id, session_id, book, product_type, ticker, symbol, instrument_key,
                direction, shares, entry_price, invested_notional_inr, stop_loss_px,
                scheduled_exit, status, execution_env, current_price, unrealized_pnl_inr,
                entry_time, exit_price, exit_time, exit_reason, gross_pnl_inr, fees_inr, net_pnl_inr,
                margin_used_inr, effective_leverage
            ) VALUES (
                'pos_paper_closed_1', ?, 'BOOK2_INTRADAY_MIS_SNIFFER', 'MIS', 'CUB.NS', 'CUB',
                'NSE_EQ|INE491A01021', 'SELL', 100, 200.0, 20000.0, 203.0,
                'INTRADAY_1510_MIS_SQUAREOFF', 'CLOSED', 'PAPER_SHADOW', 196.0, 0.0,
                '2026-12-15 10:00:00', 196.0, '2026-12-15 15:10:00', 'MANDATORY_1510_MIS_SQUAREOFF',
                400.0, 50.0, 350.0, 20000.0, 1.0
            )
            """,
            (bridge.shadow_session_id,),
        )
        conn.execute(
            "UPDATE consensus_v3_arena_state SET realized_pnl_inr = 350.0 WHERE session_id = ?",
            (bridge.shadow_session_id,),
        )

        # Live Upstox: 2 OPEN Book 1 + 1 CLOSED Book 1
        for idx, (pid, tkr, sym) in enumerate(
            [
                ("pos_live_open_1", "GRANULES.NS", "GRANULES"),
                ("pos_live_open_2", "PVRINOX.NS", "PVRINOX"),
            ],
            start=1,
        ):
            conn.execute(
                """
                INSERT INTO consensus_v3_positions (
                    position_id, session_id, book, product_type, ticker, symbol, instrument_key,
                    direction, shares, entry_price, invested_notional_inr, stop_loss_px,
                    initial_stop_loss_px, peak_price, scheduled_exit, status, execution_env,
                    current_price, unrealized_pnl_inr, entry_time, margin_used_inr, effective_leverage
                ) VALUES (
                    ?, ?, 'BOOK1_SWING_CNC_CORE', 'CNC', ?, ?, ?, 'BUY', 5, 1000.0, 5000.0, 860.0,
                    860.0, 1020.0, '20D_SCHEDULED_REBALANCE', 'OPEN', 'LIVE_UPSTOX', 1020.0, 100.0,
                    ?, 5000.0, 1.0
                )
                """,
                (pid, bridge.live_session_id, tkr, sym, f"NSE_EQ|LIVE{idx}", "2026-12-09 11:30:12"),
            )
        conn.execute(
            """
            INSERT INTO consensus_v3_positions (
                position_id, session_id, book, product_type, ticker, symbol, instrument_key,
                direction, shares, entry_price, invested_notional_inr, stop_loss_px,
                scheduled_exit, status, execution_env, current_price, unrealized_pnl_inr,
                entry_time, exit_price, exit_time, exit_reason, gross_pnl_inr, fees_inr, net_pnl_inr,
                margin_used_inr, effective_leverage
            ) VALUES (
                'pos_live_closed_1', ?, 'BOOK1_SWING_CNC_CORE', 'CNC', 'FEDERALBNK.NS', 'FEDERALBNK',
                'NSE_EQ|INE171A01029', 'BUY', 20, 350.0, 7000.0, 301.0,
                '20D_SCHEDULED_REBALANCE', 'CLOSED', 'LIVE_UPSTOX', 340.0, 0.0,
                '2026-12-02 10:00:00', 340.0, '2026-12-09 11:30:00', 'BOOK1_RANK_HYSTERESIS_EXIT',
                -200.0, 40.0, -240.0, 7000.0, 1.0
            )
            """,
            (bridge.live_session_id,),
        )
        conn.execute(
            "UPDATE consensus_v3_arena_state SET realized_pnl_inr = -240.0 WHERE session_id = ?",
            (bridge.live_session_id,),
        )
        conn.commit()


class TestConsensusV3LedgerViewSelector(unittest.TestCase):
    def test_resolve_ledger_session_id_aliases_and_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "v3_ledger_resolve.db")
            orch = ConsensusV3Orchestrator(db_path=db_path, model_dir=tmpdir)
            b = orch.bridge

            self.assertIsNone(b.resolve_ledger_session_id(None))
            self.assertIsNone(b.resolve_ledger_session_id(""))
            self.assertIsNone(b.resolve_ledger_session_id("AUTO"))
            self.assertEqual(b.resolve_ledger_session_id("PAPER"), b.shadow_session_id)
            self.assertEqual(b.resolve_ledger_session_id("PAPER_SHADOW"), b.shadow_session_id)
            self.assertEqual(b.resolve_ledger_session_id("SHADOW"), b.shadow_session_id)
            self.assertEqual(b.resolve_ledger_session_id("LIVE"), b.live_session_id)
            self.assertEqual(b.resolve_ledger_session_id("LIVE_UPSTOX"), b.live_session_id)
            with self.assertRaises(ValueError):
                b.resolve_ledger_session_id("INVALID")

    def test_dual_ledger_views_isolate_rows_metrics_and_preserve_safety(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "v3_dual_ledger.db")
            orch = ConsensusV3Orchestrator(db_path=db_path, model_dir=tmpdir)
            b = orch.bridge
            _seed_dual_ledger_positions(orch)

            self.assertTrue(b.simulation_mode)
            self.assertEqual(b.session_id, b.live_session_id)

            # Default AUTO preserves Day-2 live visibility invariant
            auto_pos = b.get_positions_and_reservations(ledger=None)
            self.assertEqual(auto_pos["requested_ledger"], "AUTO")
            self.assertEqual(auto_pos["accounting"]["active_ledger"], "LIVE_UPSTOX")
            self.assertEqual(len(auto_pos["open_positions"]), 2)
            self.assertEqual(len(auto_pos["closed_positions"]), 1)
            self.assertEqual(
                auto_pos["ledger_counts"],
                {"live_open": 2, "live_closed": 1, "paper_open": 1, "paper_closed": 1},
            )

            # Explicit PAPER_SHADOW view returns ONLY paper positions & paper performance/curve
            paper_pos = b.get_positions_and_reservations(ledger="PAPER_SHADOW")
            self.assertEqual(paper_pos["requested_ledger"], "PAPER_SHADOW")
            self.assertEqual(paper_pos["accounting"]["active_ledger"], "PAPER_SHADOW")
            self.assertEqual([r["symbol"] for r in paper_pos["open_positions"]], ["LAURUSLABS"])
            self.assertEqual([r["symbol"] for r in paper_pos["closed_positions"]], ["CUB"])
            self.assertEqual(
                paper_pos["ledger_counts"],
                {"live_open": 2, "live_closed": 1, "paper_open": 1, "paper_closed": 1},
            )

            paper_eq = b.get_equity_curve_and_calendar(ledger="PAPER_SHADOW")
            self.assertEqual(paper_eq["accounting"]["active_ledger"], "PAPER_SHADOW")
            self.assertEqual(paper_eq["closed_trades_count"], 1)
            self.assertEqual(paper_eq["equity_curve"][1]["symbol"], "CUB")

            live_eq = b.get_equity_curve_and_calendar(ledger="LIVE_UPSTOX")
            self.assertEqual(live_eq["accounting"]["active_ledger"], "LIVE_UPSTOX")
            self.assertEqual(live_eq["closed_trades_count"], 1)
            self.assertEqual(live_eq["equity_curve"][1]["symbol"], "FEDERALBNK")

            paper_perf = orch.get_performance_vs_baseline(ledger="PAPER_SHADOW")["prospective_forward_v3"]
            self.assertEqual(paper_perf["active_ledger"], "PAPER_SHADOW")
            self.assertEqual(paper_perf["closed_trades"], 1)
            self.assertEqual(paper_perf["net_pnl_inr"], 350.0)

            live_perf = orch.get_performance_vs_baseline(ledger="LIVE_UPSTOX")["prospective_forward_v3"]
            self.assertEqual(live_perf["active_ledger"], "LIVE_UPSTOX")
            self.assertEqual(live_perf["closed_trades"], 1)
            self.assertEqual(live_perf["net_pnl_inr"], -240.0)

            # Read-only guarantee: bridge flags and active routing untouched
            self.assertTrue(b.simulation_mode)
            self.assertEqual(b.session_id, b.live_session_id)

    def test_fastapi_endpoints_return_400_on_bogus_ledger(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "v3_api_ledger.db")
            orch = ConsensusV3Orchestrator(db_path=db_path, model_dir=tmpdir)
            _seed_dual_ledger_positions(orch)

            with patch("app.api.consensus_v3_api.get_consensus_v3_orchestrator", return_value=orch):
                res_pos = get_v3_positions(limit=100, reconcile=False, ledger="PAPER_SHADOW")
                self.assertEqual(res_pos["accounting"]["active_ledger"], "PAPER_SHADOW")

                res_perf = get_v3_performance(ledger="PAPER_SHADOW")
                self.assertEqual(res_perf["prospective_forward_v3"]["active_ledger"], "PAPER_SHADOW")

                res_eq = get_v3_equity_curve(ledger="LIVE_UPSTOX")
                self.assertEqual(res_eq["accounting"]["active_ledger"], "LIVE_UPSTOX")

                for fn, kwargs in (
                    (get_v3_positions, {"limit": 100, "reconcile": False, "ledger": "BOGUS"}),
                    (get_v3_performance, {"ledger": "BOGUS"}),
                    (get_v3_equity_curve, {"ledger": "BOGUS"}),
                ):
                    with self.assertRaises(HTTPException) as ctx:
                        fn(**kwargs)
                    self.assertEqual(ctx.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
