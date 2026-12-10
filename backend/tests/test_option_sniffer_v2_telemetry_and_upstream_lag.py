from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_BACKEND_DIR = os.path.join(_REPO_ROOT, "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from app.analytics.option_sniffer_v2.v2_book_a_engine import (  # noqa: E402
    evaluate_book_a_intraday_credit_signal,
)
from app.analytics.option_sniffer_v2.v2_book_b_engine import (  # noqa: E402
    evaluate_book_b_entry_signal,
)
from app.analytics.option_sniffer_v2.v2_config import (  # noqa: E402
    load_v2_preregistration,
    parse_ist_timestamp_ms,
)
from app.analytics.option_sniffer_v2.v2_data_contract import (  # noqa: E402
    classify_v2_primary_reason,
    classify_v2_rejection_category,
)
from app.analytics.option_sniffer_v2.v2_feed_consumer import V2BoundedFeedConsumer  # noqa: E402
from app.analytics.option_sniffer_v2.v2_service import (  # noqa: E402
    OptionSnifferV2Service,
    reset_option_sniffer_v2_service,
)


def _mk_contract(ikey: str, strike: float, ot: str, exp: str) -> dict:
    return {
        "instrument_key": ikey,
        "trading_symbol": f"NIFTY {int(strike)} {ot} {exp}",
        "underlying": "NIFTY",
        "expiry": exp,
        "strike": float(strike),
        "option_type": ot,
        "lot_size": 65,
    }


def _mk_opt_quote(ikey: str, bid: float, ask: float, ts_ms: int, strike: float, ot: str, exp: str, obi: float = 0.25) -> dict:
    return {
        "instrument_key": ikey,
        "trading_symbol": f"NIFTY {int(strike)} {ot} {exp}",
        "underlying": "NIFTY",
        "expiry": exp,
        "strike": float(strike),
        "option_type": ot,
        "raw_bid": float(bid),
        "raw_ask": float(ask),
        "bid": float(bid),
        "ask": float(ask),
        "book_obi_l5": float(obi),
        "is_observed_l1_book": True,
        "l1_observed_on_tick": True,
        "depth_observed_on_tick": True,
        "l1_timestamp_ms": ts_ms,
        "depth_timestamp_ms": ts_ms,
        "exchange_ltt_ms": ts_ms,
        "local_receipt_ts_ms": ts_ms,
        "availability_ts_ms": ts_ms,
        "book_provenance": "OBSERVED_V3_L5",
        "depth_levels": [
            {"bid_p": float(bid), "bid_q": 650, "ask_p": float(ask), "ask_q": 650},
            {"bid_p": round(bid - 0.1, 2), "bid_q": 650, "ask_p": round(ask + 0.1, 2), "ask_q": 650},
        ],
    }


def _mk_spot_fut_quotes(ts_ms: int, spot_ltp: float = 25900.0, fut_ltp: float = 26010.0) -> tuple[dict, dict, dict]:
    spot_q = {
        "instrument_key": "NSE_INDEX|Nifty 50",
        "underlying": "NIFTY",
        "spot_ltp": spot_ltp,
        "source_ts_proven": True,
        "source_timestamp_ms": ts_ms,
        "packet_current_ts_ms": ts_ms,
        "timestamp_ms": ts_ms,
        "availability_ts_ms": ts_ms,
        "local_receipt_ts_ms": ts_ms,
        "basis_price_kind": "INDEX_SNAPSHOT",
    }
    fut_q = {
        "instrument_key": "NSE_FO|58875",
        "trading_symbol": "NIFTY FUT 29 DEC 26",
        "underlying": "NIFTY",
        "expiry": "2026-12-29",
        "fut_ltp": fut_ltp,
        "source_ts_proven": True,
        "source_timestamp_ms": ts_ms,
        "packet_current_ts_ms": ts_ms,
        "timestamp_ms": ts_ms,
        "availability_ts_ms": ts_ms,
        "local_receipt_ts_ms": ts_ms,
        "basis_price_kind": "FUTURES_BOOK_MID",
    }
    open_ref = {
        "ok": True,
        "basis_pts": 100.0,
        "fut_instrument_key": "NSE_FO|58875",
        "fut_expiry": "2026-12-29",
        "basis_price_kind": "FUTURES_BOOK_MID",
        "sample_count": 15,
    }
    return spot_q, fut_q, open_ref


class TestV2TelemetryAndUpstreamLag(unittest.TestCase):
    def setUp(self) -> None:
        reset_option_sniffer_v2_service()
        self.cfg, _ = load_v2_preregistration()

    def tearDown(self) -> None:
        reset_option_sniffer_v2_service()

    def test_01_three_bucket_rejection_classifier(self) -> None:
        data_cases = [
            ("BasisGate", "STALE_SPOT_OR_FUT_QUOTE"),
            ("BasisGate", "SPOT_FUT_SKEW_6894MS"),
            ("ObsL5Depth", "STALE_L5_BOOK"),
            ("VRPRatio", "MISSING_ATM_STRADDLE"),
            ("CashCap", "Rs0"),
            ("CashCap", "UNAVAILABLE_DUE_TO_L5"),
            ("StructRisk", "UNAVAILABLE_DUE_TO_L5"),
        ]
        for gate_n, detail in data_cases:
            self.assertEqual(classify_v2_rejection_category(gate_n, detail), "DATA_UNAVAILABLE")
            self.assertEqual(classify_v2_primary_reason(f"{gate_n}:{detail}", "REJECTED"), "DATA_UNAVAILABLE")

        strat_cases = [
            ("BasisGate", "dBasis=+11.7pt"),
            ("ADX/ER", "20.6/0.28"),
            ("ObsL5Depth", "LOW_OBI:-0.25"),
            ("VRPRatio", "1.47"),
            ("Window", "1405"),
            ("FriCalDTE", "calDTE=5"),
            ("MinCredit", "18.5pt"),
        ]
        for gate_n, detail in strat_cases:
            self.assertEqual(classify_v2_rejection_category(gate_n, detail), "STRATEGY_FILTER")
            self.assertEqual(classify_v2_primary_reason(f"{gate_n}:{detail}", "REJECTED"), "STRATEGY_FILTER")

        self.assertEqual(classify_v2_rejection_category("CashCap", "Rs22,500"), "CAPITAL_RISK")
        self.assertEqual(classify_v2_rejection_category("StructRisk", "Rs8,100"), "CAPITAL_RISK")
        self.assertEqual(classify_v2_primary_reason("CashCap:Rs22,500", "REJECTED"), "CAPITAL_RISK")
        self.assertEqual(classify_v2_primary_reason(None, "ACCEPTED"), "ACCEPTED")

    def test_02_book_b_no_false_cashcap_failure_on_stale_l5_and_true_failure_on_expensive_l5(self) -> None:
        session_date = "2026-12-10"
        bar_ts = f"{session_date} 11:00:00"
        dec_ms = parse_ist_timestamp_ms(bar_ts) + 60_000
        exp = "2026-12-15"
        spot_q, fut_q, open_ref = _mk_spot_fut_quotes(dec_ms - 100, spot_ltp=25900.0, fut_ltp=26010.0)
        c_atm = _mk_contract("NSE_FO|11111", 25900.0, "CE", exp)
        c_otm = _mk_contract("NSE_FO|11112", 25950.0, "CE", exp)

        # Case A: Stale L5 book (>5000ms) -> ObsL5Depth MUST fail (DATA_UNAVAILABLE), CashCap MUST NOT fail!
        q_stale = _mk_opt_quote("NSE_FO|11111", 150.0, 150.5, dec_ms - 25_000, 25900.0, "CE", exp, obi=0.25)
        sig_stale = evaluate_book_b_entry_signal(
            cfg=self.cfg,
            session_date=session_date,
            bar_ts=bar_ts,
            ist_hhmm=1100,
            decision_ts_ms=dec_ms,
            spot_close=25900.0,
            spot_vwap=25840.0,
            orb30_h=25870.0,
            orb30_l=25810.0,
            adx14=28.0,
            er20=0.42,
            spot_quote=spot_q,
            fut_quote=fut_q,
            open_basis_ref=open_ref,
            expiries=[exp],
            contracts_lookup={(exp, 25900.0, "CE"): c_atm},
            quote_lookup={(exp, 25900.0, "CE"): q_stale},
            observed_sessions={"2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15"},
        )
        self.assertFalse(sig_stale["passed"])
        gmap_stale = {g["name"]: g for g in sig_stale["gates"]}
        self.assertFalse(gmap_stale["ObsL5Depth"]["passed"])
        self.assertEqual(gmap_stale["ObsL5Depth"]["category"], "DATA_UNAVAILABLE")
        self.assertTrue(gmap_stale["CashCap"]["passed"])
        self.assertFalse(gmap_stale["CashCap"]["evaluated"])
        self.assertEqual(gmap_stale["CashCap"]["current"], "UNAVAILABLE_DUE_TO_L5")
        self.assertEqual(gmap_stale["CashCap"]["category"], "DATA_UNAVAILABLE")

        # Case B: Fresh liquid L5 quotes where BOTH ATM and 1-OTM exceed Rs 18,500 cap -> CashCap MUST fail as CAPITAL_RISK
        q_exp_atm = _mk_opt_quote("NSE_FO|11111", 340.0, 341.0, dec_ms - 100, 25900.0, "CE", exp, obi=0.30)
        q_exp_otm = _mk_opt_quote("NSE_FO|11112", 310.0, 311.0, dec_ms - 100, 25950.0, "CE", exp, obi=0.30)
        sig_exp = evaluate_book_b_entry_signal(
            cfg=self.cfg,
            session_date=session_date,
            bar_ts=bar_ts,
            ist_hhmm=1100,
            decision_ts_ms=dec_ms,
            spot_close=25900.0,
            spot_vwap=25840.0,
            orb30_h=25870.0,
            orb30_l=25810.0,
            adx14=28.0,
            er20=0.42,
            spot_quote=spot_q,
            fut_quote=fut_q,
            open_basis_ref=open_ref,
            expiries=[exp],
            contracts_lookup={(exp, 25900.0, "CE"): c_atm, (exp, 25950.0, "CE"): c_otm},
            quote_lookup={(exp, 25900.0, "CE"): q_exp_atm, (exp, 25950.0, "CE"): q_exp_otm},
            observed_sessions={"2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15"},
        )
        self.assertFalse(sig_exp["passed"])
        gmap_exp = {g["name"]: g for g in sig_exp["gates"]}
        self.assertTrue(gmap_exp["ObsL5Depth"]["passed"])
        self.assertFalse(gmap_exp["CashCap"]["passed"])
        self.assertTrue(gmap_exp["CashCap"]["evaluated"])
        self.assertEqual(gmap_exp["CashCap"]["category"], "CAPITAL_RISK")

    def test_03_book_a_intraday_no_false_credit_or_risk_failure_when_l5_missing_or_stale(self) -> None:
        session_date = "2026-12-11"  # Friday -> calDTE=4 to Tue 2026-12-15
        bar_ts = f"{session_date} 12:00:00"
        dec_ms = parse_ist_timestamp_ms(bar_ts) + 60_000
        exp = "2026-12-15"
        c_short = _mk_contract("NSE_FO|22001", 25850.0, "PE", exp)
        c_wing = _mk_contract("NSE_FO|22002", 25750.0, "PE", exp)
        q_short_stale = _mk_opt_quote("NSE_FO|22001", 95.0, 96.0, dec_ms - 25_000, 25850.0, "PE", exp)
        q_wing_stale = _mk_opt_quote("NSE_FO|22002", 55.0, 56.0, dec_ms - 25_000, 25750.0, "PE", exp)

        sig_a = evaluate_book_a_intraday_credit_signal(
            cfg=self.cfg,
            session_date=session_date,
            bar_ts=bar_ts,
            ist_hhmm=1200,
            decision_ts_ms=dec_ms,
            spot_close=25900.0,
            spot_vwap=25860.0,
            orb30_h=25910.0,
            orb30_l=25850.0,
            expiries=[exp],
            contracts_lookup={(exp, 25850.0, "PE"): c_short, (exp, 25750.0, "PE"): c_wing},
            quote_lookup={(exp, 25850.0, "PE"): q_short_stale, (exp, 25750.0, "PE"): q_wing_stale},
        )
        self.assertFalse(sig_a["passed"])
        gmap_a = {g["name"]: g for g in sig_a["gates"]}
        self.assertFalse(gmap_a["SpreadL5"]["passed"])
        self.assertEqual(gmap_a["SpreadL5"]["category"], "DATA_UNAVAILABLE")
        self.assertTrue(gmap_a["MinCredit"]["passed"])
        self.assertFalse(gmap_a["MinCredit"]["evaluated"])
        self.assertEqual(gmap_a["MinCredit"]["current"], "UNAVAILABLE_DUE_TO_L5")
        self.assertTrue(gmap_a["StructRisk"]["passed"])
        self.assertFalse(gmap_a["StructRisk"]["evaluated"])
        self.assertEqual(gmap_a["StructRisk"]["current"], "UNAVAILABLE_DUE_TO_L5")

    def test_04_upstream_receipt_lag_split_and_alert_gating(self) -> None:
        consumer = V2BoundedFeedConsumer(config_hash="cfg_lag_test")
        now_ms = int(time.time() * 1000)
        events = [
            (
                "depth_l5",
                f"NSE_FO|{i}",
                {
                    "instrument_key": f"NSE_FO|{i}",
                    "packet_current_ts_ms": now_ms - 4500,
                    "exchange_ltt_ms": now_ms - 4600,
                    "local_receipt_ts_ms": now_ms,
                    "availability_ts_ms": now_ms,
                    "raw_bid": 100.0,
                    "raw_ask": 100.5,
                },
            )
            for i in range(10)
        ]
        consumer.push_events(events, receipt_ts_ms=now_ms)
        consumer.record_processing_duration_ms(2.5)
        hm = consumer.get_health_metrics()
        self.assertGreaterEqual(hm["upstream_receipt_lag_p95_ms"], 4000.0)
        self.assertLess(hm["processing_lag_p95_ms"], 50.0)
        self.assertEqual(hm["upstream_receipt_lag_samples_count"], 10)

        # Edge-case timestamp resilience: missing, None, numeric string, ISO string, float string, NaN, bool
        edge_consumer = V2BoundedFeedConsumer(config_hash="cfg_edge")
        edge_events = [
            ("depth_l5", "EDGE|1", {"instrument_key": "EDGE|1"}),
            ("depth_l5", "EDGE|2", {"instrument_key": "EDGE|2", "packet_current_ts_ms": None, "local_receipt_ts_ms": None}),
            ("depth_l5", "EDGE|3", {"instrument_key": "EDGE|3", "packet_current_ts_ms": "2026-12-10T11:00:00", "local_receipt_ts_ms": "bad"}),
            ("depth_l5", "EDGE|4", {"instrument_key": "EDGE|4", "packet_current_ts_ms": "1733832000123.5"}),
            ("depth_l5", "EDGE|5", {"instrument_key": "EDGE|5", "packet_current_ts_ms": float("nan")}),
            ("depth_l5", "EDGE|6", {"instrument_key": "EDGE|6", "packet_current_ts_ms": True, "local_receipt_ts_ms": True}),
            ("depth_l5", "EDGE|7", {"instrument_key": "EDGE|7", "packet_current_ts_ms": str(now_ms - 3100), "local_receipt_ts_ms": str(now_ms)}),
        ]
        pushed_edge = edge_consumer.push_events(edge_events, receipt_ts_ms=now_ms)
        self.assertEqual(pushed_edge, 7)
        edge_hm = edge_consumer.get_health_metrics()
        self.assertEqual(edge_hm["upstream_receipt_lag_samples_count"], 1)
        self.assertEqual(edge_hm["upstream_receipt_lag_max_ms"], 3100.0)

        with tempfile.TemporaryDirectory() as td:
            svc = OptionSnifferV2Service(db_path=os.path.join(td, "v2_lag.db"))
            now_s_ms = int(time.time() * 1000)
            svc._listener_attached = True
            svc.unified_engine.last_usable_event_ts_ms = now_s_ms - 400
            svc.unified_engine.latest_spot_q = {
                "instrument_key": "NSE_INDEX|Nifty 50",
                "underlying": "NIFTY",
                "spot_ltp": 25900.0,
                "source_ts_proven": True,
                "packet_current_ts_ms": now_s_ms - 200,
                "timestamp_ms": now_s_ms - 200,
            }
            svc.unified_engine.latest_fut_q = {
                "instrument_key": "NSE_FO|58875",
                "trading_symbol": "NIFTY FUT 29 DEC 26",
                "underlying": "NIFTY",
                "expiry": "2026-12-29",
                "fut_ltp": 26000.0,
                "source_ts_proven": True,
                "packet_current_ts_ms": now_s_ms - 200,
                "timestamp_ms": now_s_ms - 200,
                "basis_price_kind": "FUTURES_BOOK_MID",
            }

            # 1. Degraded upstream lag -> active_alerts includes UPSTREAM_FEED_LAG_DETECTED
            svc.feed_consumer.push_events(
                [
                    (
                        "depth_l5",
                        "NSE_FO|58875",
                        {
                            "instrument_key": "NSE_FO|58875",
                            "packet_current_ts_ms": now_s_ms - 4200,
                            "local_receipt_ts_ms": now_s_ms,
                            "availability_ts_ms": now_s_ms,
                        },
                    )
                ],
                receipt_ts_ms=now_s_ms,
            )
            diag_bad = svc.get_diagnostics()
            self.assertTrue(diag_bad["feed_hygiene"]["latency_split"]["upstream_lag_degraded"])
            self.assertIn("UPSTREAM_FEED_LAG_DETECTED", [a["code"] for a in diag_bad["active_alerts"]])

            # 2. Fresh listener -> zero UPSTREAM_FEED_LAG_DETECTED alert
            svc2 = OptionSnifferV2Service(db_path=os.path.join(td, "v2_ok.db"))
            svc2._listener_attached = True
            svc2.unified_engine.last_usable_event_ts_ms = now_s_ms - 100
            svc2.unified_engine.latest_spot_q = svc.unified_engine.latest_spot_q
            svc2.unified_engine.latest_fut_q = svc.unified_engine.latest_fut_q
            svc2.feed_consumer.push_events(
                [
                    (
                        "depth_l5",
                        "NSE_FO|58875",
                        {
                            "instrument_key": "NSE_FO|58875",
                            "packet_current_ts_ms": now_s_ms - 10,
                            "local_receipt_ts_ms": now_s_ms,
                            "availability_ts_ms": now_s_ms,
                        },
                    )
                ],
                receipt_ts_ms=now_s_ms,
            )
            diag_ok = svc2.get_diagnostics()
            self.assertFalse(diag_ok["feed_hygiene"]["latency_split"]["upstream_lag_degraded"])
            self.assertNotIn("UPSTREAM_FEED_LAG_DETECTED", [a["code"] for a in diag_ok["active_alerts"]])

    def test_05_get_opportunities_three_bucket_summary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc = OptionSnifferV2Service(db_path=os.path.join(td, "v2_opps.db"))
            svc.store.ensure_initialized()
            base_row = {
                "run_mode": "FORWARD_PAPER",
                "config_hash": svc.config_hash,
                "protocol_version": "2.4.0",
                "session_date": "2026-12-10",
                "decision_ts_ms": parse_ist_timestamp_ms("2026-12-10 11:01:00"),
                "book_id": "V2_BOOK_B_PAID_FLOW",
                "candidate_variant": "V2_BOOK_B_HORIZON_VRP_PRIMARY",
                "direction": "PE",
                "execution_availability": "BLOCKED",
                "is_breakout_bar": 1,
            }
            svc.store.record_opportunity_idempotent({
                **base_row,
                "opportunity_id": "opp_data",
                "bar_ts": "2026-12-10 11:00:00",
                "decision_status": "REJECTED",
                "primary_reject_reason": "BasisGate:STALE_SPOT_OR_FUT_QUOTE",
                "failed_gates": [
                    {"name": "BasisGate", "passed": False, "current": "STALE_SPOT_OR_FUT_QUOTE"},
                    {"name": "ObsL5Depth", "passed": False, "current": "STALE_L5_BOOK"},
                    {"name": "CashCap", "passed": False, "current": "Rs0"},
                ],
            })
            svc.store.record_opportunity_idempotent({
                **base_row,
                "opportunity_id": "opp_strat",
                "bar_ts": "2026-12-10 12:50:00",
                "decision_status": "REJECTED",
                "primary_reject_reason": "BasisGate:dBasis=+11.7pt (now=+114.0, open=+102.3)",
                "failed_gates": [
                    {"name": "BasisGate", "passed": False, "current": "dBasis=+11.7pt", "category": "STRATEGY_FILTER"},
                    {"name": "ADX/ER", "passed": False, "current": "20.6/0.28", "category": "STRATEGY_FILTER"},
                ],
            })
            svc.store.record_opportunity_idempotent({
                **base_row,
                "opportunity_id": "opp_cap",
                "bar_ts": "2026-12-10 12:55:00",
                "decision_status": "REJECTED",
                "primary_reject_reason": "CashCap:Rs24,000",
                "failed_gates": [
                    {"name": "CashCap", "passed": False, "current": "Rs24,000", "category": "CAPITAL_RISK"},
                ],
            })

            res = svc.get_opportunities(session_date="2026-12-10", book_id="V2_BOOK_B_PAID_FLOW", limit=50)
            self.assertEqual(
                res["summary_by_rejection_category"],
                {"DATA_UNAVAILABLE": 1, "STRATEGY_FILTER": 1, "CAPITAL_RISK": 1},
            )
            self.assertEqual(
                res["summary_by_failed_gate_category"],
                {"DATA_UNAVAILABLE": 3, "STRATEGY_FILTER": 2, "CAPITAL_RISK": 1},
            )
            cats_by_id = {r["opportunity_id"]: r["primary_reject_category"] for r in res["rows"]}
            self.assertEqual(cats_by_id["opp_data"], "DATA_UNAVAILABLE")
            self.assertEqual(cats_by_id["opp_strat"], "STRATEGY_FILTER")
            self.assertEqual(cats_by_id["opp_cap"], "CAPITAL_RISK")


if __name__ == "__main__":
    unittest.main()
