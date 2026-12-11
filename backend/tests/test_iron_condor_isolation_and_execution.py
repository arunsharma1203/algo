"""Isolated fixtures only: no runtime ledgers, broker calls, subscriptions or services."""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.analytics.iron_condor.strategy import (
    IST,
    depth_fill,
    load_protocol,
    mark_package,
    selected_expiry,
    selected_expiry_for_sleeve,
    select_condor,
    select_condor_for_sleeve,
)
from app.analytics.iron_condor.ledger import CondorLedger
from app.analytics.iron_condor.service import IronCondorService
from app.analytics.iron_condor.gateway import CondorDataGateway
from app.analytics.option_sniffer.option_stream_manager import OptionStreamManager
from app.data.database import set_test_db_override


def _make_leg_quote(ts_ms: int, exp: str, strike: float, ot: str, delta: float, theta: float, bid: float, ask: float) -> dict:
    return dict(
        instrument_key=f"NSE_FO|TEST_{exp}_{int(strike)}_{ot}",
        trading_symbol=f"NIFTY {int(strike)} {ot} {exp}",
        underlying="NIFTY",
        expiry=exp,
        strike=float(strike),
        option_type=ot,
        lot_size=65,
        delta=delta,
        theta=theta,
        gamma=0.001,
        vega=10.0,
        iv=14.0,
        raw_bid=bid,
        raw_ask=ask,
        is_observed_l1_book=True,
        depth_observed_on_tick=True,
        book_provenance="OBSERVED_V3_L5",
        depth_timestamp_ms=ts_ms - 100,
        depth_exchange_ts_ms=ts_ms - 150,
        local_receipt_ts_ms=ts_ms - 90,
        availability_ts_ms=ts_ms - 50,
        depth_levels=[dict(bid_p=bid, bid_q=650, ask_p=ask, ask_q=650)],
    )


def fixture_snapshot(now: datetime, include_0dte: bool = False, exp_0dte: str | None = None, exp_next: str = "2026-12-15"):
    ts = int(now.timestamp() * 1000)
    quotes = []
    rows = [
        (25750, "PE", -0.14, -7.0, 52.0, 52.3),
        (25800, "PE", -0.18, -8.5, 65.0, 65.3),
        (25850, "PE", -0.25, -10.5, 81.0, 81.3),
        (25900, "PE", -0.32, -12.0, 99.0, 99.3),
        (26100, "CE", 0.32, -12.0, 99.0, 99.3),
        (26150, "CE", 0.25, -10.5, 81.0, 81.3),
        (26200, "CE", 0.18, -8.5, 65.0, 65.3),
        (26250, "CE", 0.14, -7.0, 52.0, 52.3),
    ]
    for strike, ot, delta, theta, bid, ask in rows:
        quotes.append(_make_leg_quote(ts, exp_next, strike, ot, delta, theta, bid, ask))

    if include_0dte and exp_0dte:
        z_rows = [
            (25750, "PE", -0.06, -5.0, 4.0, 4.2),
            (25800, "PE", -0.10, -10.0, 8.0, 8.2),
            (25850, "PE", -0.16, -16.0, 15.0, 15.2),
            (25900, "PE", -0.22, -24.0, 26.0, 26.2),
            (26100, "CE", 0.22, -24.0, 26.0, 26.2),
            (26150, "CE", 0.16, -16.0, 15.0, 15.2),
            (26200, "CE", 0.10, -10.0, 8.0, 8.2),
            (26250, "CE", 0.06, -5.0, 4.0, 4.2),
        ]
        for strike, ot, delta, theta, bid, ask in z_rows:
            quotes.append(_make_leg_quote(ts, exp_0dte, strike, ot, delta, theta, bid, ask))

    return dict(
        quotes=quotes,
        bars_ready=True,
        data_reason="ISOLATED_TEST_FIXTURE",
        bar_ts=(now - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"),
        telemetry=dict(
            spot=26000.0,
            adx14=15.0,
            er20=0.15,
            atr_ratio=0.8,
            remaining_move_pts=100.0,
            daily_1d_sigma_pts=140.0,
            morning_rv_ann_pct=11.0,
            causal_ref_rv_ann_pct=11.0,
            vrp_rv_basis="BLENDED_20D_MORNING_RV",
            india_vix=14.5,
            india_vix_open=14.3,
            vix_intraday_chg_pct=1.4,
            pcr_oi=1.05,
            chain_net_gex_cr=120.0,
            gex_regime_advisory="POSITIVE_NET_GEX",
            feed_upstream_lag_ms=60.0,
            v2_short_vol_open_count=0,
        ),
        ml=dict(role="ADVISORY_ONLY", condor_calibrated=False, status="TEST_ONLY"),
    )


class FixtureGateway:
    def __init__(self, include_0dte: bool = False):
        self.mode = "normal"
        self.include_0dte = include_0dte
        self.expiry_close_spot = None

    def snapshot(self, now, cfg):
        d_s = now.date().isoformat()
        exp_0 = "2026-12-08" if (self.include_0dte and d_s == "2026-12-08") else None
        exp_n = "2026-12-08" if d_s == "2026-12-07" else ("2026-12-15" if d_s < "2026-12-15" else "2026-12-22")
        s = fixture_snapshot(now, include_0dte=bool(exp_0), exp_0dte=exp_0, exp_next=exp_n)
        if self.mode == "missing":
            s["quotes"] = []
        elif self.mode == "profit":
            for q in s["quotes"]:
                if q["strike"] in (25850, 26150, 25900, 26100):
                    new_bid = max(0.5, round(q["raw_bid"] * 0.45, 2))
                    new_ask = round(new_bid + 0.2, 2)
                    q["raw_bid"], q["raw_ask"] = new_bid, new_ask
                    q["depth_levels"] = [dict(bid_p=new_bid, bid_q=650, ask_p=new_ask, ask_q=650)]
        elif self.mode == "ratchet_arm":
            # Net profit rises above +22% activation (~28%), without hitting +35% profit target
            for q in s["quotes"]:
                if q["strike"] in (25850, 26150):
                    new_bid = round(q["raw_bid"] * 0.88, 2)
                    new_ask = round(new_bid + 0.15, 2)
                    q["raw_bid"], q["raw_ask"] = new_bid, new_ask
                    q["depth_levels"] = [dict(bid_p=new_bid, bid_q=650, ask_p=new_ask, ask_q=650)]
        elif self.mode == "ratchet_pullback":
            # Shorts expand back past entry breakeven -> net MTM drops below +Rs50 ratchet lock!
            for q in s["quotes"]:
                if q["strike"] in (25850, 26150):
                    new_bid = round(q["raw_bid"] * 1.02, 2)
                    new_ask = round(new_bid + 0.15, 2)
                    q["raw_bid"], q["raw_ask"] = new_bid, new_ask
                    q["depth_levels"] = [dict(bid_p=new_bid, bid_q=650, ask_p=new_ask, ask_q=650)]
        elif self.mode == "gamma_breach":
            # Short 0-DTE call delta blows out >= 0.55 while loss is still moderate (not yet -Rs2,500)
            for q in s["quotes"]:
                if q["strike"] == 26100 and q["option_type"] == "CE":
                    q["delta"] = 0.58
                    new_bid, new_ask = 38.0, 38.2
                    q["raw_bid"], q["raw_ask"] = new_bid, new_ask
                    q["depth_levels"] = [dict(bid_p=new_bid, bid_q=650, ask_p=new_ask, ask_q=650)]
        return s

    def read_expiry_close_spot(self, expiry_date: str):
        return self.expiry_close_spot

    @staticmethod
    def sync_open_leg_pins(open_packages, today_str, cfg):
        return {
            "feed_attached": False,
            "active_pins_count": sum(len(p.get("legs") or []) for p in open_packages),
            "pinned_exclusively": [],
            "reused_existing_keys": [],
            "released_from_stream": [],
            "skipped_due_to_headroom": [],
        }


class TestIronCondor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ic_test_")
        self.path = str(Path(self.tmp.name) / "ic_test_ledger.db")
        set_test_db_override(str(Path(self.tmp.name) / "ic_test_canonical.db"))
        self.cfg = load_protocol()
        self.now = datetime(2026, 12, 8, 10, 30, tzinfo=IST)  # Tuesday expiry day
        self.gateway = FixtureGateway(include_0dte=False)
        self.service = IronCondorService(self.path, self.gateway)

    def tearDown(self):
        set_test_db_override(None)
        self.tmp.cleanup()

    def test_cold_reads_do_not_create_database(self):
        result = self.service.status()
        self.assertFalse(Path(self.path).exists())
        self.assertIsNone(result["portfolio"]["win_rate_pct"])
        self.assertTrue(result["simulation_mode"])
        self.assertFalse(result["live_capable"])
        self.assertIn("by_sleeve", result["portfolio"])
        self.assertIn("pin_status", result)
        self.assertIn("short_vol_overlap", result)

    def test_cannot_target_other_database_or_symlink(self):
        with self.assertRaises(ValueError):
            CondorLedger("backend/market_data.db")
        with self.assertRaises(ValueError):
            CondorLedger("backend/data/option_sniffer_advance_v2.db")
        link = Path(self.tmp.name) / "ic_test_link.db"
        link.symlink_to(Path(self.tmp.name) / "target.db")
        with self.assertRaises(ValueError):
            CondorLedger(str(link))

    def test_no_live_config(self):
        cfg = {**self.cfg, "simulation_mode": False}
        with self.assertRaises(ValueError):
            IronCondorService(self.path, self.gateway, cfg)

    def test_tuesday_rolls_multiday_and_selects_0dte_for_intraday_sleeve(self):
        qs = fixture_snapshot(self.now, include_0dte=True, exp_0dte="2026-12-08", exp_next="2026-12-15")["quotes"]
        self.assertEqual(selected_expiry(qs, self.now), "2026-12-15")
        self.assertEqual(selected_expiry(qs, self.now + timedelta(days=1)), "2026-12-15")
        self.assertEqual(selected_expiry_for_sleeve(qs, self.now, min_days=0, max_days=0), "2026-12-08")
        self.assertEqual(selected_expiry_for_sleeve(qs, self.now, min_days=1, max_days=7), "2026-12-15")
        self.assertIsNone(selected_expiry([{**qs[0], "expiry": "2026-12-29"}], self.now))

    def test_entry_windows_block_out_of_hours(self):
        for h, m in [(9, 59), (14, 31), (15, 16)]:
            now = self.now.replace(hour=h, minute=m)
            s = fixture_snapshot(now, include_0dte=True, exp_0dte="2026-12-08", exp_next="2026-12-15")
            self.assertIsNone(select_condor(s, now, self.cfg)["candidate"])

    def test_four_leg_canonical_risk_and_buy_first_order(self):
        r = select_condor(fixture_snapshot(self.now), self.now, self.cfg)
        c = r["candidate"]
        self.assertIsNotNone(c, r)
        self.assertEqual([l["qty"] > 0 for l in c["legs"]], [True, True, False, False])
        self.assertTrue(all(l.get("underlying") == "NIFTY" and l.get("trading_symbol") for l in c["legs"]))
        risk = c["accounting_preview"]["risk"]
        self.assertTrue(risk["is_defined_risk"])
        self.assertGreater(c["target_net_pnl_inr"], 0.0)
        self.assertLess(c["stop_net_pnl_inr"], 0.0)
        self.assertGreater(c["ratchet_activation_net_pnl_inr"], 0.0)
        self.assertEqual(c["ratchet_lock_net_pnl_inr"], 50.0)
        self.assertGreaterEqual(c["risk_reserve_inr"], risk["buy_first_incomplete_leg_exposure_inr"])
        self.assertEqual(c["accounting_preview"]["executed_orders"], 8)
        self.assertEqual(c["accounting_preview"]["brokerage"], 160)

    def test_aplus_vrp_gate_blocks_poor_iv_and_allows_rich_iv(self):
        # Negative VRP (ATM IV=14.0 vs causal RV=15.0) MUST reject!
        s_bad = fixture_snapshot(self.now)
        s_bad["telemetry"]["causal_ref_rv_ann_pct"] = 15.0
        r_bad = select_condor(s_bad, self.now, self.cfg)
        self.assertIsNone(r_bad["candidate"])
        vrp_gate = next(g for g in r_bad["gates"] if g["name"] == "Volatility Risk Premium (VRP)")
        self.assertFalse(vrp_gate["passed"])

        # Missing RV MUST fail closed!
        s_none = fixture_snapshot(self.now)
        s_none["telemetry"]["causal_ref_rv_ann_pct"] = None
        s_none["telemetry"]["morning_rv_ann_pct"] = None
        self.assertIsNone(select_condor(s_none, self.now, self.cfg)["candidate"])

    def test_aplus_vix_regime_and_intraday_spike_gate(self):
        # VIX > 22 blocks
        s_hi = fixture_snapshot(self.now)
        s_hi["telemetry"]["india_vix"] = 23.5
        self.assertIsNone(select_condor(s_hi, self.now, self.cfg)["candidate"])

        # Intraday VIX spike > +8% blocks even when level <= 22
        s_spk = fixture_snapshot(self.now)
        s_spk["telemetry"]["india_vix"] = 16.5
        s_spk["telemetry"]["vix_intraday_chg_pct"] = 9.2
        r_spk = select_condor(s_spk, self.now, self.cfg)
        self.assertIsNone(r_spk["candidate"])
        vix_gate = next(g for g in r_spk["gates"] if g["name"] == "India VIX regime")
        self.assertFalse(vix_gate["passed"])

        # Unquoted VIX falls back cleanly as advisory skip without false starvation
        s_unq = fixture_snapshot(self.now)
        s_unq["telemetry"]["india_vix"] = None
        s_unq["telemetry"]["vix_intraday_chg_pct"] = None
        self.assertIsNotNone(select_condor(s_unq, self.now, self.cfg)["candidate"])

    def test_aplus_friday_weekend_gap_buffer_enforces_wider_shorts(self):
        fri = datetime(2026, 12, 11, 11, 0, tzinfo=IST)
        # Only tight 100pt / 0.32-delta shorts available -> Friday MUST reject (< 150pt & > 0.28 delta)!
        s_tight = fixture_snapshot(fri)
        s_tight["quotes"] = [
            q for q in s_tight["quotes"]
            if q["strike"] in (25800, 25900, 26100, 26200)
        ]
        r_tight = select_condor_for_sleeve(s_tight, fri, self.cfg, "MULTIDAY_THETA_HOLD")
        self.assertIsNone(r_tight["candidate"])

        # Full chain including 25850/26150 (150pt OTM, 0.25 delta <= 0.28) passes on Friday!
        r_ok = select_condor_for_sleeve(fixture_snapshot(fri), fri, self.cfg, "MULTIDAY_THETA_HOLD")
        self.assertIsNotNone(r_ok["candidate"])
        self.assertEqual(r_ok["candidate"]["short_put"], 25850.0)
        self.assertEqual(r_ok["candidate"]["short_call"], 26150.0)

    def test_aplus_profit_lock_ratchet_and_0dte_gamma_breach_stop(self):
        # 1. Profit-lock ratchet on Multi-Day: arms above +22% (Rs300), locks +Rs50, triggers on pullback
        svc = IronCondorService(self.path, self.gateway)
        svc.cycle(self.now)
        self.gateway.mode = "ratchet_arm"
        r_arm = svc.cycle(self.now + timedelta(minutes=1))
        pkg = r_arm["packages"][0]
        self.assertEqual(pkg["status"], "OPEN")
        self.assertEqual(pkg["ratchet_stop_net_pnl_inr"], 50.0)
        self.gateway.mode = "ratchet_pullback"
        r_stop = svc.cycle(self.now + timedelta(minutes=2))
        self.assertEqual(r_stop["packages"][0]["status"], "CLOSED")
        self.assertEqual(r_stop["packages"][0]["exit_reason"], "PROFIT_LOCK_RATCHET_STOP")

        # 2. 0-DTE Gamma/Delta breach stop when short |delta| >= 0.55
        p2 = str(Path(self.tmp.name) / "ic_test_gamma.db")
        gw2 = FixtureGateway(include_0dte=True)
        svc2 = IronCondorService(p2, gw2)
        svc2.cycle(self.now)
        gw2.mode = "gamma_breach"
        r_gam = svc2.cycle(self.now + timedelta(minutes=1))
        by_s = {p["sleeve_id"]: p for p in r_gam["packages"]}
        self.assertEqual(by_s["INTRADAY_0DTE_EXPIRY"]["status"], "CLOSED")
        self.assertEqual(by_s["INTRADAY_0DTE_EXPIRY"]["exit_reason"], "GAMMA_DELTA_BREACH_STOP")

    def test_missing_stale_future_and_crossed_books_fail_closed(self):
        q = fixture_snapshot(self.now)["quotes"][0]
        for changes, reason in [
            ({"depth_timestamp_ms": int(self.now.timestamp() * 1000) - 5001}, "STALE_DEPTH"),
            ({"availability_ts_ms": int(self.now.timestamp() * 1000) + 1}, "FUTURE_QUOTE"),
            ({"depth_timestamp_ms": None}, "DEPTH_TIMESTAMP_UNAVAILABLE"),
            ({"raw_bid": 46, "raw_ask": 45}, "ZERO_OR_CROSSED_BOOK"),
            ({"book_provenance": "CARRIED_PREV_TICK"}, "DEPTH_NOT_OBSERVED"),
            ({"lot_size": None}, "LOT_SIZE_UNAVAILABLE_OR_INVALID"),
            ({"depth_levels": []}, "INSUFFICIENT_L5_DEPTH"),
        ]:
            self.assertEqual(depth_fill({**q, **changes}, "BUY", 65, self.now, self.cfg)["reason"], reason)

    def test_exit_spread_decoupling_allows_decaying_wings_while_entry_guards_wide_books(self):
        q_decay = _make_leg_quote(int(self.now.timestamp() * 1000), "2026-12-08", 25800, "PE", -0.02, -1.0, 0.40, 0.45)
        self.assertTrue(depth_fill(q_decay, "SELL", 65, self.now, self.cfg, for_exit=True)["ok"])
        self.assertTrue(depth_fill(q_decay, "BUY", 65, self.now, self.cfg, for_exit=False)["ok"])
        q_wide = _make_leg_quote(int(self.now.timestamp() * 1000), "2026-12-08", 25800, "PE", -0.10, -5.0, 10.0, 12.0)
        self.assertEqual(depth_fill(q_wide, "BUY", 65, self.now, self.cfg, for_exit=False)["reason"], "SPREAD_TOO_WIDE")
        self.assertTrue(depth_fill(q_wide, "BUY", 65, self.now, self.cfg, for_exit=True)["ok"])

    def test_missing_wing_does_not_make_a_naked_short(self):
        s = fixture_snapshot(self.now)
        s_only_missing_wing = {**s, "quotes": [q for q in s["quotes"] if not (q["option_type"] == "PE" and q["strike"] in (25750, 25800))]}
        self.assertIsNone(select_condor(s_only_missing_wing, self.now, self.cfg)["candidate"])

    def test_no_matching_delta_reports_a_reason(self):
        s = fixture_snapshot(self.now)
        for q in s["quotes"]:
            q["delta"] = 0
        r = select_condor(s, self.now, self.cfg)
        self.assertIsNone(r["candidate"])
        self.assertTrue(r["gates"][-1]["detail"])

    def test_cycle_failure_surfaces_as_error_without_fabricated_result(self):
        class BrokenGateway:
            def snapshot(self, *args):
                raise RuntimeError("source unavailable")
        svc = IronCondorService(self.path, BrokenGateway())
        with self.assertRaisesRegex(RuntimeError, "source unavailable"):
            svc.cycle(self.now)
        self.assertEqual(svc.status(self.now)["cycle_error"]["message"], "source unavailable")
        self.assertFalse(Path(self.path).exists())

    def test_entry_uses_no_future_or_censored_data(self):
        s = fixture_snapshot(self.now)
        for q in s["quotes"]:
            q["availability_ts_ms"] += 100000
        self.assertIsNone(select_condor(s, self.now, self.cfg)["candidate"])
        s = fixture_snapshot(self.now)
        s["bars_ready"] = False
        self.assertIsNone(select_condor(s, self.now, self.cfg)["candidate"])

    def test_cross_leg_skew(self):
        s = fixture_snapshot(self.now)
        for q in s["quotes"]:
            if q["strike"] == 25750:
                q["depth_timestamp_ms"] -= 2000
        r = select_condor(s, self.now, self.cfg)
        self.assertIsNotNone(r["sleeves"]["MULTIDAY_THETA_HOLD"])

    def test_range_filters_and_incomplete_loss_cap(self):
        s = fixture_snapshot(self.now)
        s["telemetry"]["er20"] = 0.8
        self.assertIsNone(select_condor(s, self.now, self.cfg)["candidate"])
        strict_cfg = {**self.cfg, "sleeves": {**self.cfg["sleeves"], "MULTIDAY_THETA_HOLD": {**self.cfg["sleeves"]["MULTIDAY_THETA_HOLD"], "max_incomplete_leg_exposure_inr": 100}}}
        r = select_condor_for_sleeve(fixture_snapshot(self.now), self.now, strict_cfg, "MULTIDAY_THETA_HOLD")
        self.assertIsNone(r["candidate"])
        self.assertIn("INCOMPLETE_LEG_EXPOSURE", r["reject_counts"])

    def test_multiday_sigma_does_not_collapse_late_in_session(self):
        late_now = self.now.replace(hour=14, minute=25)
        s = fixture_snapshot(late_now)
        s["telemetry"]["remaining_move_pts"] = 20.0
        s["telemetry"]["daily_1d_sigma_pts"] = 140.0
        r = select_condor_for_sleeve(s, late_now, self.cfg, "MULTIDAY_THETA_HOLD")
        self.assertIsNotNone(r["candidate"])
        self.assertGreaterEqual(r["candidate"]["short_call"] - r["candidate"]["short_put"], 200.0)

    def test_ml_cannot_change_entry_decision(self):
        s = fixture_snapshot(self.now)
        a = select_condor(s, self.now, self.cfg)["candidate"]
        s["ml"] = {"probability": 0, "forecast_ann_pct": 99999, "status": "UNAVAILABLE"}
        b = select_condor(s, self.now, self.cfg)["candidate"]
        self.assertEqual(a, b)

    def test_repeated_and_parallel_cycles_cannot_duplicate_daily_entry(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.service.cycle(self.now), range(8)))
        view = self.service.status(self.now)
        self.assertEqual(len(view["packages"]), 1)
        self.assertEqual(view["portfolio"]["open_packages"], 1)
        self.assertEqual(view["packages"][0]["mark_status"], "PRICED")
        self.assertFalse(view["portfolio"]["unpriced_exposure"])

    def test_missing_exit_keeps_exposure_and_reserve_on_0dte(self):
        self.gateway.include_0dte = True
        svc = IronCondorService(self.path, self.gateway)
        svc.cycle(self.now)
        reserve = svc.status(self.now)["portfolio"]["reserved_inr"]
        self.gateway.mode = "missing"
        result = svc.cycle(self.now.replace(hour=15, minute=15))
        by_s = {p["sleeve_id"]: p for p in result["packages"]}
        self.assertEqual(by_s["INTRADAY_0DTE_EXPIRY"]["status"], "EXIT_PENDING")
        self.assertTrue(result["portfolio"]["unpriced_exposure"])
        self.assertIsNone(result["portfolio"]["equity_inr"])
        self.assertEqual(result["portfolio"]["reserved_inr"], reserve)
        self.assertEqual(result["portfolio"]["closed_trades"], 0)

    def test_post_expiry_cash_settlement_clears_zombie_position(self):
        self.gateway.include_0dte = True
        svc = IronCondorService(self.path, self.gateway)
        svc.cycle(self.now)
        self.gateway.mode = "missing"
        self.gateway.expiry_close_spot = 26000.0
        res = svc.cycle(self.now + timedelta(days=1))
        by_s = {p["sleeve_id"]: p for p in res["packages"]}
        self.assertEqual(by_s["INTRADAY_0DTE_EXPIRY"]["status"], "CLOSED")
        self.assertEqual(by_s["INTRADAY_0DTE_EXPIRY"]["exit_reason"], "CASH_SETTLED_EXPIRY_CLOSE_PROXY")
        self.assertGreater(by_s["INTRADAY_0DTE_EXPIRY"]["net_pnl"], 0.0)

    def test_pause_blocks_entries_but_never_blocks_exit(self):
        self.gateway.include_0dte = True
        svc = IronCondorService(self.path, self.gateway)
        svc.ledger.set_entries_enabled(False)
        self.assertEqual(svc.cycle(self.now)["portfolio"]["open_packages"], 0)
        svc.ledger.set_entries_enabled(True)
        svc.cycle(self.now)
        svc.ledger.set_entries_enabled(False)
        r = svc.cycle(self.now.replace(hour=15, minute=15))
        by_s = {p["sleeve_id"]: p for p in r["packages"]}
        self.assertEqual(by_s["INTRADAY_0DTE_EXPIRY"]["status"], "CLOSED")
        self.assertEqual(by_s["INTRADAY_0DTE_EXPIRY"]["exit_reason"], "EOD_SQUAREOFF")
        self.assertEqual(by_s["INTRADAY_0DTE_EXPIRY"]["accounting"]["executed_orders"], 8)
        self.assertEqual(by_s["MULTIDAY_THETA_HOLD"]["status"], "OPEN")

    def test_profit_exit_does_not_reuse_same_cycle_or_same_day_slot(self):
        self.service.cycle(self.now)
        self.gateway.mode = "profit"
        r = self.service.cycle(self.now + timedelta(minutes=1))
        self.assertEqual(len(r["packages"]), 1)
        self.assertEqual(r["packages"][0]["status"], "CLOSED")
        self.assertEqual(r["packages"][0]["exit_reason"], "CREDIT_CAPTURE_TARGET")
        self.assertEqual(r["portfolio"]["open_packages"], 0)

    def test_causal_capital_conservation_blocks_same_cycle_reuse(self):
        tight_cfg = {**self.cfg, "starting_capital_inr": 15000.0}
        self.gateway.include_0dte = False
        svc = IronCondorService(self.path, self.gateway, tight_cfg)
        svc.cycle(self.now)
        self.assertEqual(svc.status(self.now)["portfolio"]["open_packages"], 1)
        self.gateway.include_0dte = True
        self.gateway.mode = "profit"
        r = svc.cycle(self.now + timedelta(minutes=1))
        self.assertEqual(len(r["packages"]), 1)

    def test_after_hours_status_shows_market_closed_last_mark_and_flat_write_churn_suppressed(self):
        self.service.cycle(self.now)
        eve = self.now.replace(hour=19, minute=30)
        st = self.service.status(eve)
        self.assertFalse(st["portfolio"]["unpriced_exposure"])
        self.assertEqual(st["portfolio"]["mark_context"], "MARKET_CLOSED_LAST_MARK")
        self.assertIsNotNone(st["portfolio"]["equity_inr"])

        mon = datetime(2026, 12, 7, 10, 30, tzinfo=IST)
        p2 = str(Path(self.tmp.name) / "ic_test_churn.db")
        empty_cfg = {**self.cfg, "sleeves": {**self.cfg["sleeves"], "MULTIDAY_THETA_HOLD": {**self.cfg["sleeves"]["MULTIDAY_THETA_HOLD"], "enabled": False}}}
        svc2 = IronCondorService(p2, FixtureGateway(), empty_cfg)
        svc2.cycle(mon)
        svc2.cycle(mon + timedelta(seconds=5))
        svc2.cycle(mon + timedelta(seconds=10))
        with sqlite3.connect(p2) as conn:
            cnt = conn.execute("SELECT count(*) FROM ic_evaluations").fetchone()[0]
        self.assertEqual(cnt, 1)

    def test_v1_to_v2_schema_migration_preserves_rows_and_cold_read(self):
        v1_pkg = {
            "package_id": "ic_legacy001", "entry_day": "2026-12-01", "status": "CLOSED",
            "entered_at": "2026-12-01T10:30:00+05:30", "exited_at": "2026-12-01T15:15:00+05:30",
            "expiry": "2026-12-08", "net_pnl": -220.0, "legs": [], "credit_inr": 900.0, "risk_reserve_inr": 2500.0,
        }
        with sqlite3.connect(self.path) as conn:
            conn.executescript("""
                CREATE TABLE ic_state (key TEXT PRIMARY KEY, value_json TEXT NOT NULL);
                CREATE TABLE ic_packages (
                    package_id TEXT PRIMARY KEY, entry_day TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL, entered_at TEXT NOT NULL, exited_at TEXT,
                    net_pnl REAL, payload_json TEXT NOT NULL
                );
                CREATE TABLE ic_evaluations (scan_id TEXT PRIMARY KEY, observed_at TEXT NOT NULL, payload_json TEXT NOT NULL);
            """)
            conn.execute(
                "INSERT INTO ic_packages VALUES (?,?,?,?,?,?,?)",
                (v1_pkg["package_id"], v1_pkg["entry_day"], "CLOSED", v1_pkg["entered_at"], v1_pkg["exited_at"], -220.0, json.dumps(v1_pkg)),
            )
        cold = self.service.status(self.now)
        self.assertEqual(cold["packages"][0]["sleeve_id"], "LEGACY_V1")
        self.gateway.include_0dte = True
        svc = IronCondorService(self.path, self.gateway)
        res = svc.cycle(self.now)
        self.assertEqual(len(res["packages"]), 3)

    def test_non_starvation_across_mon_to_fri_week(self):
        self.gateway.include_0dte = True
        svc = IronCondorService(self.path, self.gateway)
        svc.cycle(datetime(2026, 12, 7, 10, 30, tzinfo=IST))
        svc.cycle(datetime(2026, 12, 8, 10, 30, tzinfo=IST))
        svc.cycle(datetime(2026, 12, 8, 14, 46, tzinfo=IST))
        svc.cycle(datetime(2026, 12, 8, 15, 15, tzinfo=IST))
        r_wed = svc.cycle(datetime(2026, 12, 9, 10, 30, tzinfo=IST))
        by_sleeve = {p["sleeve_id"] for p in r_wed["packages"]}
        self.assertIn("MULTIDAY_THETA_HOLD", by_sleeve)
        self.assertIn("INTRADAY_0DTE_EXPIRY", by_sleeve)
        self.assertEqual(len(r_wed["packages"]), 3)

    def test_stream_manager_owner_pin_r1_fixes(self):
        mgr = OptionStreamManager()
        with mgr._lock:
            mgr._ensure_pin_registry_locked()
            mgr._key_to_contract.clear()
            mgr._pin_owners_by_key.clear()
            mgr._v1_core_chain_keys.clear()
        v2_c = [{"instrument_key": "NSE_FO|V2_SHARED", "underlying": "NIFTY", "strike": 25800}]
        r_v2 = mgr.acquire_owned_pins("V2", v2_c, max_owner_pins=8, soft_cap=1400, v1_headroom=100)
        self.assertEqual(r_v2["pinned_exclusively"], ["NSE_FO|V2_SHARED"])

        ic_contracts = [
            {"instrument_key": f"NSE_FO|IC_{i}", "underlying": "NIFTY", "strike": 25700 + i * 50}
            for i in range(7)
        ] + v2_c
        r_ic = mgr.acquire_owned_pins("IRON_CONDOR", ic_contracts, max_owner_pins=8, soft_cap=1400, v1_headroom=100)
        self.assertEqual(r_ic["skipped_due_to_headroom"], [])
        self.assertEqual(len(r_ic["pinned_exclusively"]) + len(r_ic["reused_existing_keys"]), 8)
        with mgr._lock:
            self.assertTrue(mgr._key_to_contract["NSE_FO|V2_SHARED"].get("v2_owned_only"))

        rel_ic = mgr.release_owned_pins("IRON_CONDOR")
        self.assertEqual(len(rel_ic["released_from_stream"]), 7)
        self.assertEqual(rel_ic["retained_for_other_owner"], ["NSE_FO|V2_SHARED"])
        with mgr._lock:
            for i in range(7):
                self.assertNotIn(f"NSE_FO|IC_{i}", mgr._key_to_contract)
            self.assertIn("NSE_FO|V2_SHARED", mgr._key_to_contract)
        rel_v2 = mgr.release_owned_pins("V2")
        self.assertEqual(rel_v2["released_from_stream"], ["NSE_FO|V2_SHARED"])

    def test_own_database_has_no_shared_tables(self):
        self.service.cycle(self.now)
        with sqlite3.connect(self.path) as conn:
            names = {x[0] for x in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(names, {"ic_state", "ic_packages", "ic_evaluations"})

    def test_readonly_gateway_cannot_consume_future_versions(self):
        path = Path(self.tmp.name) / "ic_test_market.db"
        with sqlite3.connect(path) as conn:
            conn.execute("""CREATE TABLE continuous_index_ohlcv(ticker,timestamp,open,high,low,close,volume,available_at,received_at,version,is_complete,is_synthetic,is_gap,is_point_in_time)""")
            ts = "2026-12-08 10:28:00"
            conn.execute("INSERT INTO continuous_index_ohlcv VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("NIFTY", ts, 26000, 26001, 25999, 26000, 1, "2026-12-08T10:29:00", "2026-12-08T10:29:00", 1, 1, 0, 0, 1))
            conn.execute("INSERT INTO continuous_index_ohlcv VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("NIFTY", ts, 99999, 99999, 99999, 99999, 1, "2026-12-08T11:00:00", "2026-12-08T11:00:00", 2, 1, 0, 0, 1))
            conn.execute("INSERT INTO continuous_index_ohlcv VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("NIFTY", "2026-12-08 10:30:00", 99999, 99999, 99999, 99999, 1, "2026-12-08T10:30:00", "2026-12-08T10:30:00", 1, 1, 0, 0, 1))
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        bars = CondorDataGateway(str(path))._read_bars(self.now)
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]["close"], 26000)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)

    def test_no_imports_of_live_execution_or_orchestrators(self):
        root = Path(__file__).resolve().parents[1] / "app/analytics/iron_condor"
        for p in root.glob("*.py"):
            source = p.read_text()
            for token in ("option_live_adapter", "advance_live_bridge", "get_s205_orchestrator", "place_order(", ".start("):
                self.assertNotIn(token, source, p.name)


if __name__ == "__main__":
    unittest.main()
