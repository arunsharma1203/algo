"""Qualification policy tests: isolated SQLite, no broker or arm/disarm calls."""
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.analytics.consensus_v3.arena_execution_bridge import (
    ConsensusArenaExecutionBridge, MODE_DUAL_FUNDED_ARENA, MODE_BOOK2_INTRADAY_MIS,
)


class Book2AdvisoryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bridge = ConsensusArenaExecutionBridge(db_path=os.path.join(self.tmp.name, 'test_arena.db'))
        self.bridge.configure_arena_capital(80000, MODE_DUAL_FUNDED_ARENA)
        stream = types.ModuleType('app.data.upstox_stream_service')
        stream.get_stream_service = lambda: types.SimpleNamespace(get_status=lambda: {'connected': True})
        self.stream_patch = patch.dict(sys.modules, {'app.data.upstox_stream_service': stream})
        self.stream_patch.start()
        self.addCleanup(self.stream_patch.stop)
        self.sniffer_patch = patch.object(self.bridge, '_is_option_sniffer_armed', return_value=(False, 'DISARMED'))
        self.sniffer_patch.start()
        self.addCleanup(self.sniffer_patch.stop)

    def status(self, **overrides):
        readiness = dict(token_valid=True, available_margin=85000, is_read_only_token=False, static_ip_matched=True)
        readiness.update(overrides)
        with patch.object(self.bridge, '_fetch_upstox_readiness', return_value=readiness):
            return self.bridge.get_live_status()

    def test_default_policy_removes_both_research_locks_without_arming(self):
        for mode in (MODE_DUAL_FUNDED_ARENA, MODE_BOOK2_INTRADAY_MIS):
            self.bridge.set_execution_mode(mode)
            status = self.status()
            gate = status['book2_incubation_gate']
            self.assertEqual(gate['shadow_sessions_completed'], 0)
            self.assertLess(gate['oos_audit_net_pnl_inr'], 0)
            self.assertFalse(gate['enforced'])
            self.assertTrue(gate['eligible_for_live_mis'])
            self.assertTrue(status['readiness']['live_trading_eligible'])
            self.assertTrue(status['simulation_mode'])
            self.assertFalse(status['is_armed'])

    def test_authentication_and_cash_blockers_survive(self):
        for overrides, blocker in [
            ({'token_valid': False}, 'UPSTOX_ACCESS_TOKEN_INVALID_OR_EXPIRED'),
            ({'is_read_only_token': True}, 'UPSTOX_READ_ONLY_TOKEN_CANNOT_PLACE_ORDERS'),
            ({'static_ip_matched': False}, 'UPSTOX_STATIC_PROXY_IP_MISMATCH'),
            ({'available_margin': 1000}, 'INSUFFICIENT_BROKER_CASH_FOR_FUNDED_ARENA'),
        ]:
            with self.subTest(blocker=blocker):
                status = self.status(**overrides)
                self.assertFalse(status['readiness']['live_trading_eligible'])
                self.assertTrue(any(blocker in b for b in status['readiness']['blockers']))
                self.assertTrue(self.bridge.simulation_mode)

    def test_unarmed_routing_still_cannot_submit_live_orders(self):
        result = self.bridge._route_upstox_equity_order(
            order_or_pos_id='test', action='SELL', product_type='MIS',
            order_type='LIMIT', ticker='TEST.NS', instrument_key='NSE_EQ|TEST', shares=1, price=100,
        )
        self.assertFalse(result['routed'])
        self.assertEqual(result['state'], 'PAPER_SHADOW_ONLY')

    def test_explicit_strict_policy_remains_available(self):
        strict = ConsensusArenaExecutionBridge(
            db_path=os.path.join(self.tmp.name, 'test_strict.db'), enforce_book2_incubation_gate=True,
        )
        gate = strict._get_book2_live_incubation_gate()
        self.assertTrue(gate['enforced'])
        self.assertFalse(gate['eligible_for_live_mis'])


if __name__ == '__main__':
    unittest.main()
