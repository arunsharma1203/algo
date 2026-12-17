"""
Layers 4 & 6 — Consensus Arbiter & Explicit Exit Controller (`consensus_v3/consensus_arbiter.py`)
================================================================================================
Responsibilities:
  - Layer 4 (Consensus):
      * Compares expected NET payoff (`bps`) after exact statutory charges + realistic spread/slippage.
      * Measures true model disagreement (`|E_qlib_net_bps - E_legacy_net_bps|`).
      * Penalizes uncertainty (`Edge_bps = E_cons_net_bps - 0.20 * Disagreement_bps`).
      * Applies Macro Breadth/SMA50 Portfolio Exposure Shield (`Book 1`).
      * Explicitly ABSTAINS (`ABSTAIN_*`) whenever evidence is insufficient or engines disagree!
  - Layer 6 (Exits):
      * Book 1 (`20d` Scheduled Positional): Scheduled `20`-day rebalance + `Rank >= 78%` hysteresis
        + Macro Shield step-down + Corporate-Action Guard (`0` ML exit model initially).
      * Book 2 (`15m` Intraday Sniffer): Explicit structural stop (`max(SessionHigh * 1.0015, Limit + 0.55 * ATR15)`)
        + Mandatory `15:10:00 IST` NSE `MIS` square-off (`0` ML exit model initially).
"""

from typing import Any, Dict, List, Optional

from app.analytics.consensus_v3.legacy_payoff_estimator import LegacyPayoffEstimator
from app.analytics.consensus_v3.math_and_costs import (
    compute_nse_cnc_charges,
    compute_nse_mis_charges,
    round_nse_eq_tick,
)


class ExitController:
    """Explicit rule-based exit parameters & triggers (ML Exit Challenger locked behind Phase-2 gate)."""

    @staticmethod
    def build_book2_sniffer_exit_plan(
        item: Dict[str, Any],
        direction: str,
        limit_px: float,
        playbook_family: str = "SWEEP_REVERSAL",
    ) -> Dict[str, Any]:
        atr_px = float(item["atr_px"])
        if playbook_family == "ORB30_RS_CONTINUATION":
            vwap = float(item.get("vwap") or limit_px)
            orb_h = float(item.get("orb30_high") or limit_px)
            orb_l = float(item.get("orb30_low") or limit_px)
            bl = float(item.get("low") or orb_l)
            bh = float(item.get("high") or orb_h)
            if direction == "BUY":
                raw_sl = max(limit_px - 1.25 * atr_px, min(bl, max(orb_l, vwap - 0.35 * atr_px)) - 0.15 * atr_px)
                stop_raw = min(raw_sl, limit_px - 0.35 * atr_px)
            else:
                raw_sl = min(limit_px + 1.25 * atr_px, max(bh, min(orb_h, vwap + 0.35 * atr_px)) + 0.15 * atr_px)
                stop_raw = max(raw_sl, limit_px + 0.35 * atr_px)
        else:
            if direction == "SELL":
                raw_sl = max(float(item["session_high"]) * 1.0015, limit_px + 0.55 * atr_px)
                stop_raw = max(limit_px + 0.05, min(raw_sl, limit_px * 1.018))
            else:
                raw_sl = min(float(item["session_low"]) * 0.9985, limit_px - 0.55 * atr_px)
                stop_raw = min(limit_px - 0.05, max(raw_sl, limit_px * 0.982))
        stop_px = round_nse_eq_tick(stop_raw)
        stop_dist_bps = round(abs(stop_px - limit_px) / max(1e-6, limit_px) * 10000.0, 1)
        return {
            "stop_loss_px": stop_px,
            "stop_distance_bps": stop_dist_bps,
            "scheduled_squareoff_hm": "15:10",
            "limit_tif_minutes": 15,
            "breakeven_lock_r_multiple": 1.0,
            "max_sweep_stop_pct": 1.8,
            "exit_rule_version": "EXPLICIT_STRUCTURAL_SL_PLUS_1510_SQUAREOFF_V2",
            "ml_exit_challenger_active": False,
        }

    @staticmethod
    def build_book1_rebalance_exit_plan() -> Dict[str, Any]:
        return {
            "scheduled_rebalance_trading_days": 20,
            "hysteresis_keep_rank_floor": 0.78,
            "regime_shield_enabled": True,
            "corporate_action_split_guard": True,
            "hard_disaster_stop_pct": -14.0,
            "winner_breakeven_trigger_pct": 20.0,
            "winner_breakeven_floor_pct": 0.5,
            "max_pairwise_corr_60d": 0.55,
            "live_server_side_gtt_stop": True,
            "intra_cycle_institutional_breakdown_guard": True,
            "live_finbert_shock_sentinel": True,
            "exit_rule_version": "SCHEDULED_20D_HYSTERESIS_SHIELD_SMART_SENTINEL_V2",
            "ml_exit_challenger_active": False,
        }


class ConsensusArbiter:
    """Synthesizes Baseline, Independent Qlib, and Independent Legacy into actionable intents or explicit abstentions."""

    MIN_NET_EDGE_HURDLE_BPS = 8.0
    DISAGREEMENT_PENALTY_WEIGHT = 0.20
    # Gated strictly behind walk-forward OOS profitability proof (Step 3.4)
    ENABLE_ORB30_RS_CONTINUATION = False
    ENABLE_REGIME_GATED_PDL_LONG = False

    @classmethod
    def arbitrate_book2_15m_sniffer(
        cls,
        scored_snapshot: Dict[str, Any],
        legacy_estimator: LegacyPayoffEstimator,
        legacy_artifact: Dict[str, Any],
        slot_cap_inr: float = 100000.0,
        enable_orb30_rs: Optional[bool] = None,
        enable_pdl_long: Optional[bool] = None,
    ) -> Dict[str, Any]:
        items = scored_snapshot.get("items", [])
        is_window = bool(scored_snapshot.get("is_sniffer_window", False))
        use_orb = cls.ENABLE_ORB30_RS_CONTINUATION if enable_orb30_rs is None else bool(enable_orb30_rs)
        use_pdl = cls.ENABLE_REGIME_GATED_PDL_LONG if enable_pdl_long is None else bool(enable_pdl_long)

        approved: List[Dict[str, Any]] = []
        abstained: List[Dict[str, Any]] = []

        for it in items:
            trig = it.get("sniffer_trigger")
            orb_trig = it.get("orb_rs_trigger")
            playbook_family = it.get("playbook_family") or ("SWEEP_REVERSAL" if trig else None)
            if not trig and use_orb and orb_trig:
                trig = orb_trig
                playbook_family = "ORB30_RS_CONTINUATION"
            if not trig:
                continue

            direction = "SELL" if str(trig).endswith("_SELL") or trig == "PDH_FAILED_SWEEP_SELL" else "BUY"
            dsgn = 1.0 if direction == "BUY" else -1.0
            atr_px = float(it["atr_px"])
            if playbook_family == "ORB30_RS_CONTINUATION":
                if direction == "BUY":
                    orb_h = float(it.get("orb30_high") or it["close"])
                    limit_px = round_nse_eq_tick(min(float(it["close"]) - 0.05, max(orb_h, float(it["close"]) - 0.15 * atr_px)))
                else:
                    orb_l = float(it.get("orb30_low") or it["close"])
                    limit_px = round_nse_eq_tick(max(float(it["close"]) + 0.05, min(orb_l, float(it["close"]) + 0.15 * atr_px)))
            else:
                limit_px = round_nse_eq_tick(float(it["close"]) - dsgn * 0.10 * atr_px)

            est_shares = max(1, int(min(slot_cap_inr, float(it["liq_1pct_bar_inr"])) // max(0.05, limit_px)))
            cost_info = compute_nse_mis_charges(limit_px, limit_px, est_shares, direction, True, True, 1.0)
            est_cost_bps = cost_info["total_cost_bps"]

            # Qlib expected net payoff in trade direction (bps) over `-> 15:10 IST`
            e_qlib_gross_bps = (dsgn * float(it.get("qlib_stock_residual_pct", 0.0)) + 0.10 * float(it["adr_pct"])) * 100.0
            e_qlib_net_bps = round(e_qlib_gross_bps - est_cost_bps, 2)
            q_pct = float(it.get("qlib_pct_rank", 0.50))

            # 100% Independent Legacy payoff & risk estimate
            leg_est = legacy_estimator.score_book2_opportunity(it, direction, artifact=legacy_artifact)
            p_leg = leg_est["p_win"]
            e_leg_net_bps = leg_est["expected_net_bps"]

            disagreement_bps = round(abs(e_qlib_net_bps - e_leg_net_bps), 2)
            e_cons_net_bps = round(0.50 * e_qlib_net_bps + 0.50 * e_leg_net_bps, 2)
            edge_penalized_bps = round(e_cons_net_bps - cls.DISAGREEMENT_PENALTY_WEIGHT * disagreement_bps, 2)
            exit_plan = ExitController.build_book2_sniffer_exit_plan(it, direction, limit_px, playbook_family=playbook_family or "SWEEP_REVERSAL")
            rr_ratio = round(max(0.2, (e_cons_net_bps + est_cost_bps) / max(10.0, exit_plan["stop_distance_bps"])), 2)

            # Determine explicit decision / abstention reason
            decision = "APPROVED_POSTONLY_LIMIT"
            abstain_reason = None
            if not is_window:
                decision = "ABSTAIN"
                abstain_reason = "OUTSIDE_0930_1230_SNIFFER_WINDOW"
            elif it.get("trend_steamroll_veto"):
                decision = "ABSTAIN"
                abstain_reason = "EXTREME_INDEX_TREND_AGAINST_FADE"
            elif it.get("l1_is_crossed") or ((it.get("l1_spread_bps") or 0.0) > 15.0):
                decision = "ABSTAIN"
                abstain_reason = "MICROSTRUCTURE_SPREAD_OR_CROSSED_VETO"
            elif playbook_family == "SWEEP_REVERSAL" and direction == "BUY" and not use_pdl:
                decision = "ABSTAIN"
                abstain_reason = "ASYMMETRIC_LONG_SWEEP_ABSTAIN"
            elif e_qlib_net_bps <= 5.0 or (direction == "SELL" and q_pct > 0.55) or (playbook_family == "ORB30_RS_CONTINUATION" and direction == "BUY" and q_pct < 0.45):
                decision = "ABSTAIN"
                abstain_reason = "QLIB_DISAGREES_OR_LOW_NET_PAYOFF"
            elif p_leg < 0.52 or e_leg_net_bps <= 5.0:
                decision = "ABSTAIN"
                abstain_reason = "LEGACY_LOW_WIN_PROB_ABSTAIN"
            elif edge_penalized_bps < cls.MIN_NET_EDGE_HURDLE_BPS:
                decision = "ABSTAIN"
                abstain_reason = f"BELOW_{int(cls.MIN_NET_EDGE_HURDLE_BPS)}BPS_DISAGREEMENT_ADJUSTED_HURDLE"

            record = {
                "book": "BOOK2_INTRADAY_MIS_SNIFFER",
                "strategy": "INTRADAY",
                "timeframe": "15m",
                "playbook": playbook_family or "SWEEP_REVERSAL",
                "ticker": it["ticker"],
                "symbol": it["symbol"],
                "sector": it.get("sector"),
                "instrument_key": it["instrument_key"],
                "fno_eligible": True,
                "session_date": it["session_date"],
                "bar_dt": it["bar_dt"],
                "bar_hm": it["bar_hm"],
                "direction": direction,
                "trigger_type": trig,
                "signal_close_px": it["close"],
                "limit_entry_px": limit_px,
                "stop_loss_px": exit_plan["stop_loss_px"],
                "stop_distance_bps": exit_plan["stop_distance_bps"],
                "scheduled_exit_hm": exit_plan["scheduled_squareoff_hm"],
                "est_roundtrip_cost_bps": est_cost_bps,
                "qlib_pct_rank": q_pct,
                "e_qlib_net_bps": e_qlib_net_bps,
                "legacy_win_prob": p_leg,
                "e_legacy_net_bps": e_leg_net_bps,
                "disagreement_bps": disagreement_bps,
                "e_consensus_net_bps": e_cons_net_bps,
                "edge_penalized_bps": edge_penalized_bps,
                "risk_reward_ratio": rr_ratio,
                "decision": decision,
                "abstain_reason": abstain_reason,
                "liq_1pct_bar_inr": it["liq_1pct_bar_inr"],
                "telemetry": {
                    "rsi": it["rsi"],
                    "adx": it["adx"],
                    "atr_pct": it["adr_pct"],
                    "tod_rvol": it["rvol"],
                    "clv": it["clv"],
                    "vwap": it["vwap"],
                    "pdh": it["pdh"],
                    "pdl": it["pdl"],
                    "sector_resid_pct": it.get("sector_resid_pct"),
                    "l5_obi": it.get("l5_obi"),
                    "l1_spread_bps": it.get("l1_spread_bps"),
                    "fno_pcr": it.get("fno_pcr"),
                    "fno_buildup": it.get("fno_buildup"),
                    "playbook": playbook_family or "SWEEP_REVERSAL",
                    "finbert_badge": "NEUTRAL_CAUSAL",
                },
                "exit_plan": exit_plan,
            }

            if decision == "APPROVED_POSTONLY_LIMIT":
                approved.append(record)
            else:
                abstained.append(record)

        approved.sort(key=lambda r: r["edge_penalized_bps"], reverse=True)
        abstained.sort(key=lambda r: r["edge_penalized_bps"], reverse=True)
        return {
            "as_of_ts": scored_snapshot.get("as_of_ts"),
            "session_date": scored_snapshot.get("session_date"),
            "bar_hm": scored_snapshot.get("bar_hm"),
            "is_sniffer_window": is_window,
            "market_context": scored_snapshot.get("market_context", {}),
            "universe_evaluated": len(items),
            "structural_triggers_found": len(approved) + len(abstained),
            "approved_signals": approved,
            "abstained_signals": abstained,
        }

    @classmethod
    def arbitrate_book1_20d_rebalance(
        cls,
        scored_snapshot: Dict[str, Any],
        slot_cap_inr: float = 50000.0,
        check_live_finbert: bool = False,
    ) -> Dict[str, Any]:
        from app.analytics.consensus_v3.baseline_engine import resolve_fno_sector

        cands = scored_snapshot.get("candidates", [])
        shield = scored_snapshot.get("macro_shield", {})
        target_slots = int(shield.get("target_slots", 8))
        eff_slot_cap = max(5000.0, float(slot_cap_inr or 50000.0))

        nlp_analyzer = None
        if check_live_finbert:
            try:
                from app.analytics.nlp_engine import get_nlp_analyzer
                nlp_analyzer = get_nlp_analyzer()
            except Exception:
                nlp_analyzer = None

        approved: List[Dict[str, Any]] = []
        abstained: List[Dict[str, Any]] = []
        exit_plan = ExitController.build_book1_rebalance_exit_plan()

        for c in cands:
            px = float(c["close"])
            raw_sh = int(eff_slot_cap // max(0.05, px))
            slot_util_pct = round((raw_sh * px) / eff_slot_cap * 100.0, 1) if raw_sh >= 1 else 0.0
            sh_fee = max(1, raw_sh)
            cnc_cost_bps = compute_nse_cnc_charges(px, px, sh_fee, True, 1.0)["total_cost_bps"]
            gross_res_bps = float(c.get("qlib_expected_gross_bps", 0.0))
            e_qlib_net_bps = round(gross_res_bps - cnc_cost_bps, 2)
            # Rank-78% hysteresis holds winners ~2.1 cycles (~42d), amortizing CDSL DP & STT friction over empirical baseline drift
            emp_drift_bps = float(c.get("book1_empirical_drift_bps", 45.0))
            e_qlib_amortized_net_bps = round(gross_res_bps + emp_drift_bps - 0.50 * cnc_cost_bps, 2)
            q_pct = float(c.get("qlib_pct_rank", 0.50))
            leg_shadow = LegacyPayoffEstimator.score_book1_shadow_telemetry(c)
            sector = str(c.get("sector") or resolve_fno_sector(c.get("symbol", "")))
            finbert_badge = "NLP:PASSIVE"

            if target_slots == 0:
                decision, reason = "ABSTAIN", "MACRO_BEAR_CASH_SHIELD_ACTIVE"
            elif not c.get("sma_alignment_ok", False):
                decision, reason = "ABSTAIN", "BELOW_SMA50_OR_SMA200_TREND_FILTER"
            elif raw_sh < 1:
                decision, reason = "ABSTAIN", "SHARE_PRICE_EXCEEDS_SLOT_BUDGET"
            elif eff_slot_cap <= 35000.0 and slot_util_pct < 78.0:
                decision, reason = "ABSTAIN", "LOW_WHOLE_SHARE_SLOT_UTILIZATION"
            elif q_pct < 0.85 or (e_qlib_net_bps <= 0.0 and e_qlib_amortized_net_bps <= 0.0):
                decision, reason = "ABSTAIN", "BELOW_TOP15PCT_QLIB_20D_RANK_OR_NEGATIVE_NET"
            else:
                decision, reason = "APPROVED_20D_REBALANCE_CANDIDATE", None

            rec = {
                "book": "BOOK1_SWING_CNC_CORE",
                "strategy": "SWING",
                "timeframe": "1d",
                "ticker": c["ticker"],
                "symbol": c["symbol"],
                "sector": sector,
                "instrument_key": c["instrument_key"],
                "fno_eligible": True,
                "as_of_date": c["as_of_date"],
                "direction": "BUY",
                "close_px": px,
                "vol60_ann_pct": float(c.get("vol60_ann_pct", 30.0)),
                "slot_utilization_pct": slot_util_pct,
                "est_roundtrip_cost_bps": cnc_cost_bps,
                "baseline_mom_pct": c.get("baseline_mom_pct", 0.50),
                "qlib_pct_rank": q_pct,
                "e_qlib_net_bps": e_qlib_net_bps,
                "e_qlib_amortized_net_bps": e_qlib_amortized_net_bps,
                "legacy_shadow": leg_shadow,
                "decision": decision,
                "abstain_reason": reason,
                "telemetry": {
                    "rsi": c["rsi"],
                    "adx": c["adx"],
                    "atr_pct": c["atr_pct"],
                    "mom_12_1_pct": c["mom_12_1_pct"],
                    "near_52w_ratio": c["near_52w_ratio"],
                    "sma50": c.get("sma50"),
                    "sma200": c.get("sma200"),
                    "ret_1d_pct": c.get("ret_1d_pct", 0.0),
                    "rvol_20d": c.get("rvol_20d", 1.0),
                    "overnight_vs_intraday_20d_pct": c.get("overnight_vs_intraday_20d_pct"),
                    "sector_resid_mom_6m_pct": c.get("sector_resid_mom_6m_pct"),
                    "fip_smoothness_60d": c.get("fip_smoothness_60d"),
                    "up_down_vol_20d": c.get("up_down_vol_20d"),
                    "fno_pcr": c.get("fno_pcr"),
                    "fno_buildup": c.get("fno_buildup"),
                    "finbert_badge": finbert_badge,
                },
                "exit_plan": exit_plan,
            }
            if decision == "APPROVED_20D_REBALANCE_CANDIDATE":
                approved.append(rec)
            else:
                abstained.append(rec)

        approved.sort(key=lambda r: r["qlib_pct_rank"], reverse=True)

        # Vet only the top ranked buyable leaders (plus replacement buffer) via live FinBERT + NSE Corporate Filings
        if nlp_analyzer is not None and approved:
            vet_limit = max(8, target_slots + 2)
            clean_approved: List[Dict[str, Any]] = []
            vetted_clean_count = 0
            for rec in approved:
                if vetted_clean_count < vet_limit:
                    try:
                        nlp_res = nlp_analyzer.analyze_ticker_news(rec["ticker"])
                        if nlp_res.get("is_severe_negative_shock"):
                            rec["decision"] = "ABSTAIN"
                            rec["abstain_reason"] = "FINBERT_SEVERE_REGULATORY_SHOCK_VETO"
                            rec["telemetry"]["finbert_badge"] = "NLP:SHOCK_VETO"
                            abstained.insert(0, rec)
                            continue
                        sc = float(nlp_res.get("score", 0.0))
                        n_art = int(nlp_res.get("articles_analyzed", 0))
                        if sc >= 15.0:
                            rec["telemetry"]["finbert_badge"] = f"NLP:BULL({n_art})"
                        elif sc <= -20.0:
                            rec["telemetry"]["finbert_badge"] = f"NLP:BEAR({n_art})"
                        elif n_art > 0:
                            rec["telemetry"]["finbert_badge"] = f"NLP:FILINGS_OK({n_art})"
                        else:
                            rec["telemetry"]["finbert_badge"] = "NLP:NEUTRAL"
                    except Exception:
                        rec["telemetry"]["finbert_badge"] = "NLP:OFFLINE_OK"
                    vetted_clean_count += 1
                clean_approved.append(rec)
            approved = clean_approved

        return {
            "as_of_date": scored_snapshot.get("as_of_date"),
            "macro_shield": shield,
            "universe_evaluated": len(cands),
            "approved_rebalance_leaders": approved[: max(target_slots * 2, 16)],
            "abstained_count": len(abstained),
            "top_abstained_sample": abstained[:15],
        }
