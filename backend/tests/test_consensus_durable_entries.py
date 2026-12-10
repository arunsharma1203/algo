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

    def test_disarm_aborts_inflight_order_before_broker_post(self):
        import types
        from datetime import datetime
        adapter=types.ModuleType('app.analytics.option_sniffer.option_live_adapter')
        adapter.get_option_live_adapter=lambda: types.SimpleNamespace(get_proxy_url=lambda:None,
            fetch_account_readiness=lambda **kw: {'token_valid':True,'available_margin':85000})
        provider=types.ModuleType('app.data.upstox_provider')
        provider.get_upstox_config=lambda: {'algo_token':'test-only'}
        provider.get_upstox_token=lambda: 'test-only'
        provider.get_upstox_limiter=lambda: types.SimpleNamespace(acquire=lambda **kw:None)
        self.b._is_live_armed=True
        self.b._armed_for_date=datetime.now().strftime('%Y-%m-%d')

        def fake_recover():
            self.b.disarm_live_trading()
            return {'ready':True}

        with patch.dict(sys.modules,{'app.analytics.option_sniffer.option_live_adapter':adapter,'app.data.upstox_provider':provider}), \
            patch('app.analytics.consensus_v3.equity_ticks.equity_tick',return_value=.1), \
            patch.object(self.b,'recover_book1_live_entries',side_effect=fake_recover), \
            patch.object(self.b,'_check_option_sniffer_margin_firewall',return_value={'allowed':True}), \
            patch('requests.post') as post:
            res=self.b._route_upstox_equity_order(order_or_pos_id='p_abort',action='BUY',product_type='CNC',
                order_type='LIMIT',ticker='MCX.NS',instrument_key='NSE_EQ|MCX',shares=4,price=4099.5)
            self.assertFalse(res['routed'])
            self.assertEqual(res['state'],'PAPER_SHADOW_ONLY')
            post.assert_not_called()

    def test_holdings_sync_net_cnc_qty_fail_closed_and_auto_reconcile(self):
        import types
        from unittest.mock import Mock
        adapter=types.ModuleType('app.analytics.option_sniffer.option_live_adapter')
        adapter.get_option_live_adapter=lambda: types.SimpleNamespace(get_proxy_url=lambda:None)
        provider=types.ModuleType('app.data.upstox_provider')
        provider.get_upstox_config=lambda: {'algo_token':'tok'}
        provider.get_upstox_token=lambda: 'tok'
        provider.get_upstox_limiter=lambda: types.SimpleNamespace(acquire=lambda **kw:None)

        with self.b._conn() as c:
            c.execute("""INSERT INTO consensus_v3_positions
                (position_id,session_id,book,product_type,ticker,symbol,instrument_key,direction,shares,entry_price,invested_notional_inr,stop_loss_px,status,execution_env,current_price,entry_time,details_json,margin_used_inr)
                VALUES ('p_sync_1',?,'BOOK1_SWING_CNC_CORE','CNC','MCX.NS','MCX','NSE_EQ|MCX','BUY',8,4000,32000,3440,'EXIT_RETRY_PENDING','LIVE_UPSTOX',4010,'2026-12-09 09:15:00','{}',32000)""",
                (self.b.live_session_id,))
            c.commit()

        # Case 1: Fail closed on HTTP 500 -> never reports SYNCED or closes position
        err_resp = Mock(status_code=500, content=b'{}')
        with patch.dict(sys.modules,{'app.analytics.option_sniffer.option_live_adapter':adapter,'app.data.upstox_provider':provider}), \
            patch('requests.get', return_value=err_resp):
            fail_res = self.b.sync_live_upstox_holdings(reconcile=True)
            self.assertEqual(fail_res['status'], 'BROKER_PORTFOLIO_UNAVAILABLE')

        # Case 2: Net qty == 0 in Upstox (8 BOD + (-8) short-term sell) + Extra broker holding
        h_resp = Mock(status_code=200, content=b'ok')
        h_resp.json.return_value = {'status':'success','data':[
            {'instrument_token':'NSE_EQ|MCX','trading_symbol':'MCX-EQ','quantity':8,'t1_quantity':0,'average_price':4000,'last_price':4010},
            {'instrument_token':'NSE_EQ|EXTRA','trading_symbol':'EXTRA-EQ','quantity':5,'t1_quantity':2,'average_price':200,'last_price':210},
        ]}
        p_resp = Mock(status_code=200, content=b'ok')
        p_resp.json.return_value = {'status':'success','data':[
            {'instrument_token':'NSE_EQ|MCX','trading_symbol':'MCX-EQ','product':'D','quantity':-8,'day_sell_price':4050},
        ]}
        sell_ord = dict(self.order(8), transaction_type='SELL', average_price=4050, tag='manual_exit')
        self.b._live_orders_cache = (time.time() + 10, {'b1': self.order(8), 's1': sell_ord}, {})
        with patch.dict(sys.modules,{'app.analytics.option_sniffer.option_live_adapter':adapter,'app.data.upstox_provider':provider}), \
            patch('requests.get', side_effect=[h_resp, p_resp]), \
            patch.object(self.b, '_fetch_upstox_day_orders_map', return_value=({'b1': self.order(8), 's1': sell_ord}, {})):
            self.b._live_orders_cache = (time.time() + 10, {'b1': self.order(8), 's1': sell_ord}, {})
            sync_res = self.b.sync_live_upstox_holdings(reconcile=True)
        self.assertEqual(sync_res['status'], 'SYNCED')
        self.assertEqual(len(sync_res['reconciled_flat']), 1)
        self.assertEqual(sync_res['reconciled_flat'][0]['exit_px'], 4050.0)
        self.assertEqual(len(sync_res['upstox_only_holdings']), 1)
        self.assertEqual(sync_res['upstox_only_holdings'][0]['net_cnc_qty'], 7)

    def test_sos_flatten_closes_flat_ghost_and_unlocks_rebalance_without_spam(self):
        from datetime import datetime
        today_s = datetime.now().strftime('%Y-%m-%d')
        with self.b._conn() as c:
            c.execute("UPDATE consensus_v3_arena_state SET last_book1_rebalance_date=? WHERE session_id=?", (today_s, self.b.live_session_id))
            c.execute("""INSERT INTO consensus_v3_positions
                (position_id,session_id,book,product_type,ticker,symbol,instrument_key,direction,shares,entry_price,invested_notional_inr,stop_loss_px,status,execution_env,current_price,entry_time,details_json,margin_used_inr)
                VALUES ('p_sos_1',?,'BOOK1_SWING_CNC_CORE','CNC','MCX.NS','MCX','NSE_EQ|MCX','BUY',8,4087.1,32696.8,3514.9,'EXIT_RETRY_PENDING','LIVE_UPSTOX',4010,?,'{"live_exit":{"reason":"SOS_PANIC_EXIT","attempt":null,"fills":[]}}',32696.8)""",
                (self.b.live_session_id, today_s + ' 09:15:00'))
            c.commit()

        sell_ord = dict(self.order(8), order_id='s_sos', transaction_type='SELL', average_price=4020, tag='manual')
        rej_sell = dict(self.order(0, 'rejected'), order_id='s_rej', transaction_type='SELL', tag='cv3S-old')
        buy_ord = dict(self.order(8), order_id='b_sos', tag='cv3B-sos')
        day_book = {'b_sos': buy_ord, 's_sos': sell_ord, 's_rej': rej_sell}

        def fake_orders(force=False):
            self.b._live_orders_cache = (time.time() + 5, day_book, {})
            return day_book, {}

        with patch.object(self.b, '_fetch_upstox_equity_inventory', return_value={'ok': True, 'cnc_by_ikey': {}, 'mis_by_ikey': {}}), \
            patch.object(self.b, '_fetch_upstox_day_orders_map', side_effect=fake_orders), \
            patch.object(self.b, '_route_upstox_equity_order') as submit:
            sos_res = self.b.execute_sos_panic_exit()
            submit.assert_not_called()
            self.assertEqual(sos_res['status'], 'SOS_FLATTENED_AND_DISARMED')
            self.assertEqual(sos_res['flattened_count'], 1)
            self.assertEqual(self.b.recover_book1_live_entries(), {'ready': True, 'recovered': 0})

        with self.b._conn() as c:
            pos = c.execute("SELECT status, exit_reason, exit_price FROM consensus_v3_positions WHERE position_id='p_sos_1'").fetchone()
            self.assertEqual(pos['status'], 'CLOSED')
            self.assertIn('BROKER_CONFIRMED_FLAT', pos['exit_reason'])
            self.assertEqual(pos['exit_price'], 4020.0)
            reb = c.execute("SELECT last_book1_rebalance_date FROM consensus_v3_arena_state WHERE session_id=?", (self.b.live_session_id,)).fetchone()[0]
            self.assertIsNone(reb)

    def test_rebalance_skips_broker_held_stock_and_capital_halt_reset_preserves_pnl(self):
        from datetime import datetime
        self.b.configure_arena_capital(80000.0)
        self.b._is_live_armed = True
        self.b._armed_for_date = datetime.now().strftime('%Y-%m-%d')
        leaders = [
            dict(ticker='MCX.NS', symbol='MCX', instrument_key='NSE_EQ|MCX', close_px=4000, sector='FIN', vol60_ann_pct=30),
            dict(ticker='GRANULES.NS', symbol='GRANULES', instrument_key='NSE_EQ|GRAN', close_px=800, sector='PHARMA', vol60_ann_pct=30),
        ]
        quotes = {'MCX.NS': {'price': 4000, 'source': 'upstox', 'is_realtime': True}, 'GRANULES.NS': {'price': 800, 'source': 'upstox', 'is_realtime': True}}
        inv_held = {'ok': True, 'cnc_by_ikey': {'NSE_EQ|MCX': {'instrument_key': 'NSE_EQ|MCX', 'symbol': 'MCX', 'net_cnc_qty': 4}}}
        with patch.object(self.b, 'recover_book1_live_entries', return_value={'ready': True, 'recovered': 0}), \
            patch.object(self.b, '_fetch_upstox_equity_inventory', return_value=inv_held), \
            patch.object(self.b, '_route_upstox_equity_order', return_value={'routed': True, 'avg_fill_price': 800}) as route_mock:
            rb = self.b.execute_book1_scheduled_rebalance({'candidates': []}, {'approved_rebalance_leaders': leaders, 'macro_shield': {'target_slots': 8}}, force=True, live_quotes=quotes)
            self.assertEqual(route_mock.call_count, 1)
            self.assertEqual(route_mock.call_args.kwargs['ticker'], 'GRANULES.NS')
            self.assertEqual(rb['opened'], 1)

        # Close Book-1 CNC GRANULES at big loss: must record realized_pnl_inr WITHOUT tripping intraday CB.
        # Then close a Book-2 MIS loss <= -1.25% (-₹1,000) to trip intraday halt and verify capital/halt reset preserves PnL.
        today_s = datetime.now().strftime('%Y-%m-%d')
        now_s = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        with self.b._conn() as c:
            pos_g = c.execute("SELECT * FROM consensus_v3_positions WHERE ticker='GRANULES.NS'").fetchone()
            with patch.object(self.b, '_reconcile_live_exit', return_value=(720.0, 'TEST_STOP')):
                self.b._close_position_in_tx(c, pos_g, 720.0, 'TEST_STOP', now_s, today_s, session_id=self.b.live_session_id)
            c.commit()
        acct_b1_only = self.b.get_arena_accounting(session_override=self.b.live_session_id)
        self.assertFalse(acct_b1_only['circuit_breaker']['is_session_halted'])

        with self.b._conn() as c:
            c.execute(
                """INSERT INTO consensus_v3_positions
                (position_id,session_id,book,product_type,ticker,symbol,instrument_key,direction,shares,entry_price,invested_notional_inr,stop_loss_px,status,execution_env,current_price,entry_time,details_json,margin_used_inr)
                VALUES ('p_mis_halt',?,'BOOK2_INTRADAY_MIS_SNIFFER','MIS','RELIANCE.NS','RELIANCE','NSE_EQ|REL','SELL',50,1000.0,50000.0,1030.0,'OPEN','LIVE_UPSTOX',1000.0,?,'{}',10000.0)""",
                (self.b.live_session_id, now_s),
            )
            pos_mis = c.execute("SELECT * FROM consensus_v3_positions WHERE position_id='p_mis_halt'").fetchone()
            with patch.object(self.b, '_reconcile_live_exit', return_value=(1030.0, 'STRUCTURAL_STOP_HIT')):
                self.b._close_position_in_tx(c, pos_mis, 1030.0, 'STRUCTURAL_STOP_HIT', now_s, today_s, session_id=self.b.live_session_id)
            c.commit()

        self.b.disarm_live_trading()
        acct_before = self.b.get_arena_accounting(session_override=self.b.live_session_id)
        self.assertTrue(acct_before['circuit_breaker']['is_session_halted'])
        self.b.configure_arena_capital(50000.0, reset_ledger=False)
        rst = self.b.reset_daily_loss_halt()
        self.assertEqual(rst['status'], 'RESET_OK')
        acct_after = self.b.get_arena_accounting(session_override=self.b.live_session_id)
        self.assertEqual(acct_after['funded_capital_inr'], 50000.0)
        self.assertEqual(acct_after['realized_pnl_inr'], acct_before['realized_pnl_inr'])
        self.assertFalse(acct_after['circuit_breaker']['is_session_halted'])
        self.assertEqual(acct_after['circuit_breaker']['pnl_since_halt_reset_inr'], 0.0)
