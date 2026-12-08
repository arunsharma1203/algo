"""Broker timestamps and consumed prices must travel together into V2 basis gates."""
import copy
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from app.data.database import set_test_db_override
from app.analytics.option_sniffer_v2.v2_data_contract import normalize_v2_basis_quote, check_spot_futures_sync
from app.analytics.option_sniffer_v2.v2_service import OptionSnifferV2Service


class PrimaryTimestampRepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        set_test_db_override(str(Path(self.tmp.name) / 'market.db'))
        self.now = 1796705100000
        self.spot = dict(instrument_key='NSE_INDEX|Nifty 50', underlying='NIFTY',
                         spot_ltp=26000, exchange_ltt_ms=self.now - 30000,
                         packet_current_ts_ms=self.now - 100, local_receipt_ts_ms=self.now)
        self.fut = dict(instrument_key='NSE_FO|58875', underlying='NIFTY', expiry='2026-12-29',
                        fut_ltp=26080, exchange_ltt_ms=self.now - 32000,
                        packet_current_ts_ms=self.now - 90, local_receipt_ts_ms=self.now,
                        observed_futures_bid=26099, observed_futures_ask=26101,
                        observed_futures_bid_qty=65, observed_futures_ask_qty=65)

    def tearDown(self):
        set_test_db_override(None)
        self.tmp.cleanup()

    def check(self, spot=None, fut=None, expected=None):
        return check_spot_futures_sync(
            normalize_v2_basis_quote(spot or self.spot, 'INDEX', self.now),
            normalize_v2_basis_quote(fut or self.fut, 'FUTURES', self.now),
            now_ms=self.now, expected_fut_contract=expected)

    def test_fresh_book_mid_is_distinct_from_old_last_trade(self):
        original = copy.deepcopy(self.fut)
        q = normalize_v2_basis_quote(self.fut, 'FUTURES', self.now)
        self.assertEqual(self.fut, original)
        self.assertEqual(q['fut_ltp'], 26100)
        self.assertEqual(q['last_trade_price'], 26080)
        self.assertEqual(q['exchange_ltt_ms'], self.now - 32000)
        self.assertEqual(q['source_timestamp_ms'], self.now - 90)
        result = self.check()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['basis_pts'], 100)
        self.assertEqual(result['basis_price_kind'], 'FUTURES_BOOK_MID')
        self.assertTrue(self.check(expected=result)['ok'])

    def test_missing_future_and_delayed_packets_fail_closed(self):
        for value, reason in [(None, 'MISSING_BROKER_PACKET_TIMESTAMP'),
                              (self.now + 1, 'FUTURE_BROKER_PACKET_TIMESTAMP'),
                              (self.now - 10000, 'SPOT_FUT_SKEW_9900MS')]:
            with self.subTest(value=value):
                result = self.check(fut=dict(self.fut, packet_current_ts_ms=value))
                self.assertFalse(result['ok'])
                self.assertEqual(result['reason'], reason)
        self.assertEqual(self.check(spot=dict(self.spot, packet_current_ts_ms=self.now - 10000),
                                    fut=dict(self.fut, packet_current_ts_ms=self.now - 10000))['reason'],
                         'STALE_SPOT_OR_FUT_QUOTE')

    def test_invalid_or_missing_book_and_legacy_reference_rejected(self):
        for updates in [dict(observed_futures_bid=None), dict(observed_futures_ask=1),
                        dict(observed_futures_bid_qty=0), dict(observed_futures_bid=float('nan'))]:
            self.assertFalse(self.check(fut=dict(self.fut, **updates))['ok'])
        old_ref = dict(instrument_key=self.fut['instrument_key'], expiry=self.fut['expiry'])
        self.assertEqual(self.check(expected=old_ref)['reason'], 'OPEN_BASIS_PRICE_KIND_MISMATCH')

    def test_primary_ratio_fail_closed_and_historical_rule_preserved(self):
        svc = OptionSnifferV2Service(db_path=str(Path(self.tmp.name) / 'paper.db'))
        engine = svc.unified_engine
        evidence = dict(status='OK', vrp_ratio=1.5838, vrp_ratio_horizon_matched=1.1322)
        self.assertEqual(engine._book_b_gate_vrp(evidence), (1.1322, 'OK'))
        for invalid in [None, 0, -1, float('nan'), float('inf')]:
            self.assertIsNone(engine._book_b_gate_vrp(dict(evidence, vrp_ratio_horizon_matched=invalid))[0])
        self.assertIsNone(engine._book_b_gate_vrp(dict(evidence, status='WARMING_UP'))[0])
        engine.book_b_params.pop('vrp_ratio_field')
        self.assertEqual(engine._book_b_gate_vrp(evidence), (1.5838, 'OK'))

    def test_broker_envelope_to_manager_to_v2_basis(self):
        from app.data.upstox_stream_service import UpstoxStreamService
        from app.analytics.option_sniffer.option_stream_manager import OptionStreamManager
        manager = object.__new__(OptionStreamManager)
        manager._lock = threading.RLock()
        manager._underlying_quotes = {}
        manager._futures_quotes = {}
        manager._total_ticks_received = 0
        manager._key_to_contract = {
            self.spot['instrument_key']: dict(is_underlying=True, underlying='NIFTY'),
            self.fut['instrument_key']: dict(is_futures=True, underlying='NIFTY', expiry=self.fut['expiry'])}
        events = []
        manager._advance_feed_listeners = [events.extend]
        service = object.__new__(UpstoxStreamService)
        service._lock = threading.RLock()
        service._feed_listeners = [manager.on_feed_message]
        service._key_to_symbol = {}
        service._s1_ingress_probe = None
        service._total_messages = 0
        message = dict(currentTs=str(self.now - 100), feeds={
            self.spot['instrument_key']: dict(fullFeed=dict(indexFF=dict(ltpc=dict(ltp=26000, ltt=self.now-30000)))),
            self.fut['instrument_key']: dict(fullFeed=dict(marketFF=dict(
                ltpc=dict(ltp=26080, ltt=self.now-32000),
                marketLevel=dict(bidAskQuote=[dict(bidP=26099,askP=26101,bidQ=65,askQ=65)]))))})
        original = copy.deepcopy(message)
        with patch('time.time', return_value=self.now/1000):
            service._handle_feed_message(message)
        self.assertEqual(message, original)
        self.assertEqual(len(events), 2)
        sp, ft = [normalize_v2_basis_quote(p, k, self.now) for k, _, p in events]
        self.assertTrue(check_spot_futures_sync(sp, ft, now_ms=self.now)['ok'])
        self.assertEqual(manager._futures_quotes['NIFTY']['fut_ltp'], 26080)
        self.assertEqual(ft['fut_ltp'], 26100)
