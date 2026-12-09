import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.analytics.consensus_v3.arena_execution_bridge import ConsensusArenaExecutionBridge
from app.analytics.consensus_v3.equity_ticks import limit_tick

class DurableEntries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.b = ConsensusArenaExecutionBridge(db_path=os.path.join(self.tmp.name,'test.db'))

    def broker(self, rows):
        self.b._live_orders_cache = (time.time()+1, rows, {})
        return patch.object(self.b, '_fetch_upstox_day_orders_map', return_value=(rows, {}))

    def order(self, qty=4, status='complete'):
        return dict(tag='cv3B-test',product='D',instrument_token='NSE_EQ|MCX',status=status,
                    filled_quantity=qty,average_price=4000,trading_symbol='MCX-EQ',transaction_type='BUY',order_timestamp='2026-12-09 09:15:00')

    def test_tick_precision_and_direction(self):
        self.assertEqual(limit_tick(2764.25,.1,'BUY'),2764.3)
        self.assertEqual(limit_tick(2764.25,.1,'SELL'),2764.2)
        self.assertEqual(limit_tick(4099.5,.1,'BUY'),4099.5)

    def test_orphan_fill_recovered_once_and_valued_at_broker_fill(self):
        with self.broker({'o1':self.order()}):
            self.assertEqual(self.b.recover_book1_live_entries()['recovered'],1)
            self.assertEqual(self.b.recover_book1_live_entries()['recovered'],0)
        with self.b._conn() as c:
            p=c.execute("select * from consensus_v3_positions where execution_env='LIVE_UPSTOX'").fetchall()
            self.assertEqual(len(p),1)
            self.assertEqual(p[0]['shares'],4)
            self.assertEqual(p[0]['ticker'],'MCX.NS')
            self.assertEqual(p[0]['entry_price'],4000)
            self.assertEqual(p[0]['margin_used_inr'],16000)
        self.assertTrue(self.b.simulation_mode)

    def test_partial_fill_monitored_and_blocks_more_entries(self):
        with self.broker({'o1':self.order(2,'open')}):
            self.assertFalse(self.b.recover_book1_live_entries()['ready'])
        with self.broker({'o1':self.order(4)}):
            self.assertTrue(self.b.recover_book1_live_entries()['ready'])
        with self.b._conn() as c:
            self.assertEqual(c.execute('select shares from consensus_v3_positions').fetchone()[0],4)

    def test_orderbook_failure_cannot_be_treated_as_empty(self):
        with patch.object(self.b,'_fetch_upstox_day_orders_map',return_value=({},{})):
            self.assertFalse(self.b.recover_book1_live_entries()['ready'])

    def test_prior_sell_prevents_unverified_adoption(self):
        sell=dict(self.order(),transaction_type='SELL',tag='manual')
        with self.broker({'o1':self.order(),'o2':sell}):
            self.assertFalse(self.b.recover_book1_live_entries()['ready'])
        with self.b._conn() as c:
            self.assertEqual(c.execute('select count(*) from consensus_v3_positions').fetchone()[0],0)

    def test_disarmed_entry_neither_commits_caller_nor_dispatches(self):
        # The durable boundary releases the caller's write lock, allowing an
        # independent journal write; a later outer rollback cannot erase it.
        with self.b._conn() as outer:
            outer.execute("UPDATE consensus_v3_arena_state SET updated_at='verified'")
            # A disarmed route must not commit or dispatch anything.
            result=self.b._route_upstox_equity_order(order_or_pos_id='p1',action='BUY',
                product_type='CNC',order_type='LIMIT',ticker='MCX.NS',instrument_key='NSE_EQ|MCX',
                shares=4,price=4099.5,ledger_conn=outer)
            self.assertEqual(result['state'],'PAPER_SHADOW_ONLY')
            self.assertTrue(outer.in_transaction)
            outer.rollback()
        with self.b._conn() as c:
            self.assertEqual(c.execute('select count(*) from consensus_v3_live_intents').fetchone()[0],0)

    def test_submission_journal_committed_before_broker_io(self):
        import types
        from datetime import datetime
        from unittest.mock import Mock
        adapter=types.ModuleType('app.analytics.option_sniffer.option_live_adapter')
        adapter.get_option_live_adapter=lambda: types.SimpleNamespace(get_proxy_url=lambda:None,
            fetch_account_readiness=lambda **kw: {'token_valid':True,'available_margin':85000})
        provider=types.ModuleType('app.data.upstox_provider')
        provider.get_upstox_config=lambda: {'algo_token':'test-only'}
        provider.get_upstox_token=lambda: 'test-only'
        provider.get_upstox_limiter=lambda: types.SimpleNamespace(acquire=lambda **kw:None)
        self.b._is_live_armed=True
        self.b._armed_for_date=datetime.now().strftime('%Y-%m-%d')
        response=Mock(status_code=200,content=b'{}')
        response.json.return_value={'data':{'order_id':'o1'}}
        def dispatch(*args,**kw):
            with self.b._conn() as c:
                self.assertEqual(c.execute('select state from consensus_v3_live_intents').fetchone()[0],'SUBMITTING')
            return response
        with patch.dict(sys.modules,{'app.analytics.option_sniffer.option_live_adapter':adapter,'app.data.upstox_provider':provider}), \
            patch('app.analytics.consensus_v3.equity_ticks.equity_tick',return_value=.1), \
            patch.object(self.b,'recover_book1_live_entries',return_value={'ready':True}), \
            patch.object(self.b,'_check_option_sniffer_margin_firewall',return_value={'allowed':True}), \
            patch.object(self.b,'_fetch_upstox_day_orders_map',return_value=({'o1':self.order()},{})), \
            patch('requests.post',side_effect=dispatch) as post:
            with self.b._conn() as outer:
                outer.execute("UPDATE consensus_v3_arena_state SET updated_at='test'")
                result=self.b._route_upstox_equity_order(order_or_pos_id='p1',action='BUY',product_type='CNC',
                    order_type='LIMIT',ticker='MCX.NS',instrument_key='NSE_EQ|MCX',shares=4,price=4099.5,ledger_conn=outer)
            self.assertTrue(result['routed'])
            post.assert_called_once()

    def test_later_order_failure_does_not_erase_prior_live_position(self):
        from datetime import datetime
        self.b.configure_arena_capital(80000)
        self.b._is_live_armed=True
        self.b._armed_for_date=datetime.now().strftime('%Y-%m-%d')
        leaders=[dict(ticker=s+'.NS',symbol=s,instrument_key='NSE_EQ|'+s,close_px=100,sector=sec,vol60_ann_pct=30)
                 for s,sec in [('TESTA','A'),('TESTB','B')]]
        quotes={x['ticker']:{'price':100,'source':'upstox','is_realtime':True} for x in leaders}
        with patch.object(self.b,'_route_upstox_equity_order',side_effect=[{'routed':True,'avg_fill_price':100},RuntimeError('simulated later order failure')]):
            with self.assertRaisesRegex(RuntimeError,'simulated'):
                self.b.execute_book1_scheduled_rebalance({'candidates':[]},
                    {'approved_rebalance_leaders':leaders,'macro_shield':{'target_slots':8}},
                    force=True,live_quotes=quotes)
        with self.b._conn() as c:
            rows=c.execute("select ticker from consensus_v3_positions where execution_env='LIVE_UPSTOX'").fetchall()
            self.assertEqual([r[0] for r in rows],['TESTA.NS'])
            self.assertIsNone(c.execute('select last_book1_rebalance_date from consensus_v3_arena_state where session_id=?',(self.b.live_session_id,)).fetchone()[0])

    def test_duplicate_broker_fills_are_aggregated_without_new_orders(self):
        second = dict(self.order(),average_price=4100,tag='cv3B-second')
        with self.broker({'o1':self.order(),'o2':second}):
            self.assertTrue(self.b.recover_book1_live_entries()['ready'])
            self.assertTrue(self.b.recover_book1_live_entries()['ready'])
        with self.b._conn() as c:
            rows=c.execute('select ticker,shares,entry_price from consensus_v3_positions').fetchall()
            self.assertEqual(len(rows),1)
            self.assertEqual(tuple(rows[0]),('MCX.NS',8,4050.0))
