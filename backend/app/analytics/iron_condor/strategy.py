"""Pure, causal Dual-Sleeve candidate selection, VRP/VIX/gap-buffer gates, and canonical four-leg accounting."""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.analytics.common.options_accounting import (
    OptionLeg, apply_adverse_slippage_and_tick, compute_package_accounting,
)

IST = timezone(timedelta(hours=5, minutes=30))
PROTOCOL_PATH = Path(__file__).with_name("protocol.json")
SLEEVE_ORDER = ("INTRADAY_0DTE_EXPIRY", "MULTIDAY_THETA_HOLD")


def now_ist() -> datetime:
    return datetime.now(IST)


def ist_time(value: datetime) -> datetime:
    return value.replace(tzinfo=IST) if value.tzinfo is None else value.astimezone(IST)


def load_protocol() -> dict:
    cfg = json.loads(PROTOCOL_PATH.read_text())
    if cfg.get("simulation_mode") is not True:
        raise ValueError("Iron Condor must remain paper-only")
    return cfg


def config_hash(cfg: dict) -> str:
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def finite(value: Any) -> bool:
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


def resolve_sleeve_config(cfg: dict, sleeve_id: str | None = None) -> tuple[str, dict]:
    """Merges global protocol hygiene/risk defaults with sleeve-specific parameters."""
    sleeves = cfg.get("sleeves") or {}
    if not sleeves:
        sid = sleeve_id or "INTRADAY_0DTE_EXPIRY"
        return sid, {**cfg, "sleeve_id": sid, "enabled": True, "holding_mode": "INTRADAY"}
    target_id = sleeve_id if sleeve_id in sleeves else next(iter(sleeves))
    merged = {k: v for k, v in cfg.items() if k != "sleeves"}
    merged.update(sleeves[target_id])
    merged["sleeve_id"] = target_id
    return target_id, merged


def selected_expiry_for_sleeve(quotes: list[dict], now: datetime, min_days: int = 0, max_days: int = 7) -> str | None:
    """Selects nearest observed NIFTY expiry matching `[min_days, max_days]` calendar DTE (never synthesized)."""
    today_d = ist_time(now).date()
    dates = set()
    for q in quotes:
        exp = str(q.get("expiry") or "")[:10]
        try:
            exp_d = datetime.strptime(exp, "%Y-%m-%d").date()
        except ValueError:
            continue
        days = (exp_d - today_d).days
        if min_days <= days <= max_days and q.get("underlying") == "NIFTY":
            dates.add(exp)
    return min(dates) if dates else None


def selected_expiry(quotes: list[dict], now: datetime, max_days: int = 8, min_days: int = 1) -> str | None:
    """Compatibility helper for single-sleeve / unit tests."""
    return selected_expiry_for_sleeve(quotes, now, min_days=min_days, max_days=max_days)


def depth_fill(q: dict | None, side: str, qty: int, now: datetime, cfg: dict, for_exit: bool = False) -> dict:
    """Sweep genuine observed depth only; decouples entry vs exit spread limits so decaying/gap exits never trap."""
    if not q:
        return {"ok": False, "reason": "MISSING_QUOTE"}
    if q.get("underlying") != "NIFTY" or q.get("option_type") not in ("CE", "PE"):
        return {"ok": False, "reason": "CONTRACT_IDENTITY"}
    if not str(q.get("instrument_key") or "").startswith("NSE_FO|"):
        return {"ok": False, "reason": "CONTRACT_IDENTITY"}
    if not isinstance(q.get("lot_size"), int) or q["lot_size"] <= 0 or qty % q["lot_size"]:
        return {"ok": False, "reason": "LOT_SIZE_UNAVAILABLE_OR_INVALID"}
    if q.get("book_provenance") != "OBSERVED_V3_L5" or not q.get("is_observed_l1_book") or not q.get("depth_observed_on_tick"):
        return {"ok": False, "reason": "DEPTH_NOT_OBSERVED"}
    ts = q.get("depth_timestamp_ms")
    available = q.get("availability_ts_ms")
    now_ms = int(ist_time(now).timestamp() * 1000)
    if not finite(ts) or not finite(available) or ts <= 0 or available <= 0:
        return {"ok": False, "reason": "DEPTH_TIMESTAMP_UNAVAILABLE"}
    if ts > now_ms or available > now_ms:
        return {"ok": False, "reason": "FUTURE_QUOTE"}
    age = now_ms - ts
    if age > cfg["max_quote_age_ms"]:
        return {"ok": False, "reason": "STALE_DEPTH", "age_ms": age}
    bid, ask = q.get("raw_bid"), q.get("raw_ask")
    if not finite(bid) or not finite(ask) or bid <= 0 or ask < bid:
        return {"ok": False, "reason": "ZERO_OR_CROSSED_BOOK"}
    mid = (ask + bid) / 2.0
    spread_pts = ask - bid
    if for_exit:
        max_abs = float(cfg.get("exit_max_spread_abs_pts", 5.0))
        max_pct = float(cfg.get("exit_max_spread_pct", 25.0))
    else:
        max_abs = float(cfg.get("max_spread_abs_pts", 0.25))
        max_pct = float(cfg.get("max_spread_pct", 2.5))
    if spread_pts > max(max_abs, (max_pct / 100.0) * mid):
        return {"ok": False, "reason": "SPREAD_TOO_WIDE"}
    pkey, qkey = ("ask_p", "ask_q") if side == "BUY" else ("bid_p", "bid_q")
    remaining, notional = qty, 0.0
    for level in (q.get("depth_levels") or [])[:5]:
        price, size = level.get(pkey), level.get(qkey)
        if not finite(price) or not finite(size) or price <= 0 or size <= 0:
            continue
        take = min(remaining, int(size))
        notional += take * price
        remaining -= take
        if remaining == 0:
            break
    if remaining:
        return {"ok": False, "reason": "INSUFFICIENT_L5_DEPTH"}
    px = apply_adverse_slippage_and_tick(notional / qty, side, half_spread_pts=0.05)
    return {"ok": True, "fill_price": px, "age_ms": age, "depth_timestamp_ms": ts}


def package_accounting(
    legs: list[dict],
    day: str,
    exits: list[float] | None = None,
    settlement_spot: float | None = None,
) -> dict:
    """The sole options cashflow, fee, settlement and structural-risk implementation."""
    if settlement_spot is not None:
        opts = [
            OptionLeg(
                option_type=l["option_type"], strike=l["strike"], qty=l["qty"],
                entry_price=l["entry_price"], exit_mode="CASH_SETTLED_EXPIRY",
                settlement_spot=settlement_spot, lot_size=l["lot_size"], label=l.get("label", ""),
            )
            for l in legs
        ]
    else:
        opts = [
            OptionLeg(
                option_type=l["option_type"], strike=l["strike"], qty=l["qty"],
                entry_price=l["entry_price"], exit_price=exits[i] if exits is not None else l["entry_price"],
                lot_size=l["lot_size"], label=l.get("label", ""),
            )
            for i, l in enumerate(legs)
        ]
    return compute_package_accounting(opts, trade_date=day)


def settle_expired_package(legs: list[dict], settlement_spot: float, expiry_day: str) -> dict:
    """Post-expiry European cash settlement via canonical options_accounting using observed close spot."""
    return package_accounting(legs, day=expiry_day, settlement_spot=settlement_spot)


def mark_package(legs: list[dict], quotes: list[dict], now: datetime, cfg: dict, day: str) -> dict:
    by_key = {q["instrument_key"]: q for q in quotes}
    fills = [
        depth_fill(by_key.get(l["instrument_key"]), "SELL" if l["qty"] > 0 else "BUY", abs(l["qty"]), now, cfg, for_exit=True)
        for l in legs
    ]
    failed = [f["reason"] for f in fills if not f["ok"]]
    if failed:
        return {"ok": False, "reason": ", ".join(sorted(set(failed)))}
    timestamps = [f["depth_timestamp_ms"] for f in fills]
    if max(timestamps) - min(timestamps) > cfg["max_cross_leg_skew_ms"]:
        return {"ok": False, "reason": "CROSS_LEG_SKEW"}
    acc = package_accounting(legs, day, [f["fill_price"] for f in fills])
    short_deltas = [
        abs(float(by_key[l["instrument_key"]]["delta"]))
        for l in legs
        if l["qty"] < 0 and finite(by_key[l["instrument_key"]].get("delta"))
    ]
    short_max_abs_delta = round(max(short_deltas), 4) if short_deltas else None
    return {"ok": True, "accounting": acc, "fills": fills, "short_max_abs_delta": short_max_abs_delta}


def _net_exit_thresholds(credit: float, est_friction: float, s_cfg: dict) -> tuple[float, float]:
    """Computes frozen net-of-fees target (+) and stop (-) thresholds at entry."""
    net_credit_after_fees = max(0.0, credit - est_friction)
    frac = float(s_cfg.get("profit_capture_net_fraction", s_cfg.get("profit_capture_fraction", 0.35)))
    min_tgt = float(s_cfg.get("min_net_profit_target_inr", 300.0))
    target_net = round(max(min_tgt, frac * net_credit_after_fees), 2)
    stop_cap = float(s_cfg.get("stop_loss_net_inr", s_cfg.get("max_package_loss_inr", 2500.0)))
    cred_frac = s_cfg.get("stop_credit_loss_fraction")
    if finite(cred_frac) and cred_frac > 0:
        stop_mag = min(stop_cap, float(cred_frac) * credit + est_friction)
    else:
        stop_mag = stop_cap
    return target_net, -round(stop_mag, 2)


def _ratchet_thresholds(credit: float, est_friction: float, s_cfg: dict) -> tuple[float, float]:
    """Computes close-only breakeven ratchet activation & lock net P&L thresholds."""
    net_credit_after_fees = max(0.0, credit - est_friction)
    act_frac = float(s_cfg.get("ratchet_activation_net_fraction", 0.22))
    act_min = float(s_cfg.get("ratchet_activation_min_inr", 200.0))
    lock_lvl = float(s_cfg.get("ratchet_lock_net_pnl_inr", 50.0))
    return round(max(act_min, act_frac * net_credit_after_fees), 2), round(lock_lvl, 2)


def _compute_expiry_atm_iv(chain: list[dict], spot: float, now_ms: int, max_age_ms: int) -> float | None:
    """Computes mean quoted ATM IV (%) for the target expiry from fresh quotes (nearest symmetric pair fallback)."""
    if not finite(spot) or spot <= 0 or not chain:
        return None
    atm = round(spot / 50.0) * 50.0
    valid_ivs: dict[tuple[float, str], float] = {}
    for q in chain:
        ot = q.get("option_type")
        k = q.get("strike")
        iv = q.get("iv")
        if ot not in ("CE", "PE") or not finite(k) or not finite(iv) or iv <= 0:
            continue
        ts = q.get("depth_timestamp_ms")
        if finite(ts) and ts > 0 and (now_ms - ts > max_age_ms or ts > now_ms):
            continue
        valid_ivs[(float(k), ot)] = float(iv)
    for offset in (0.0, 50.0, 100.0):
        sample = []
        for s_off in ({0.0} if offset == 0.0 else (-offset, offset)):
            k = atm + s_off
            ce_iv = valid_ivs.get((k, "CE"))
            pe_iv = valid_ivs.get((k, "PE"))
            if ce_iv is not None:
                sample.append(ce_iv)
            if pe_iv is not None:
                sample.append(pe_iv)
        if sample:
            return round(sum(sample) / len(sample), 4)
    return None


def select_condor_for_sleeve(snapshot: dict, now: datetime, cfg: dict, sleeve_id: str) -> dict:
    now = ist_time(now)
    now_ms = int(now.timestamp() * 1000)
    sid, s_cfg = resolve_sleeve_config(cfg, sleeve_id)
    t = snapshot.get("telemetry") or {}
    gates = []

    def gate(name, passed, detail):
        gates.append({"name": name, "passed": bool(passed), "detail": detail})

    min_dte = int(s_cfg.get("min_calendar_dte", 0))
    max_dte = int(s_cfg.get("max_calendar_dte", 7))
    enabled = bool(s_cfg.get("enabled", True))
    quotes = snapshot.get("quotes") or []
    exp = selected_expiry_for_sleeve(quotes, now, min_days=min_dte, max_days=max_dte)

    gate("Sleeve enabled", enabled, s_cfg.get("label", sid))
    gate("Entry day", now.weekday() in s_cfg["entry_weekdays_ist"], "Mon–Fri IST" if len(s_cfg["entry_weekdays_ist"]) >= 5 else "Configured IST weekdays")
    gate("Entry window", s_cfg["entry_start"] <= now.strftime("%H:%M") <= s_cfg["entry_end"], f"{s_cfg['entry_start']}–{s_cfg['entry_end']} IST")
    gate("Completed current bars", snapshot.get("bars_ready", False), snapshot.get("data_reason", "NO_DATA"))
    for key, name, limit in [
        ("adx14", "Range strength", s_cfg["max_adx14"]),
        ("er20", "Directional efficiency", s_cfg["max_er20"]),
        ("atr_ratio", "Volatility expansion", s_cfg["max_atr_ratio"]),
    ]:
        val = t.get(key)
        gate(name, finite(val) and val <= limit, f"{round(val, 3) if finite(val) else 'UNAVAILABLE'} ≤ {limit}")

    vix_now = t.get("india_vix")
    vix_chg = t.get("vix_intraday_chg_pct")
    max_vix = float(s_cfg.get("max_india_vix", 22.0))
    max_vix_chg = float(s_cfg.get("max_vix_intraday_chg_pct", 8.0))
    if finite(vix_now):
        vix_ok = float(vix_now) <= max_vix and (not finite(vix_chg) or float(vix_chg) <= max_vix_chg)
        chg_str = f" (chg {float(vix_chg):+.1f}%)" if finite(vix_chg) else ""
        vix_detail = f"VIX {float(vix_now):.2f}{chg_str} ≤ {max_vix:.1f}/+{max_vix_chg:.1f}%"
    else:
        vix_ok = True
        vix_detail = "VIX not quoted (advisory skip)"
    gate("India VIX regime", vix_ok, vix_detail)

    exp_label = "Today 0-DTE expiry" if max_dte == 0 else f"Next expiry ({min_dte}–{max_dte} DTE)"
    gate(exp_label, exp is not None, exp or (f"NO OBSERVED {min_dte}–{max_dte} DTE EXPIRY"))

    spot = t.get("spot")
    chain = [q for q in quotes if q.get("expiry") == exp and q.get("underlying") == "NIFTY"] if exp else []
    atm_iv = _compute_expiry_atm_iv(chain, float(spot) if finite(spot) else 0.0, now_ms, int(s_cfg["max_quote_age_ms"]))
    ref_rv = t.get("causal_ref_rv_ann_pct") if finite(t.get("causal_ref_rv_ann_pct")) else t.get("morning_rv_ann_pct")
    min_vrp_ratio = float(s_cfg.get("min_vrp_ratio", 1.05))
    min_vrp_diff = float(s_cfg.get("min_vrp_diff_pts", 1.0))
    vrp_ratio = round(float(atm_iv) / float(ref_rv), 3) if (finite(atm_iv) and finite(ref_rv) and float(ref_rv) > 0) else None
    vrp_diff = round(float(atm_iv) - float(ref_rv), 2) if (finite(atm_iv) and finite(ref_rv)) else None
    vrp_ok = bool(vrp_ratio is not None and vrp_diff is not None and vrp_ratio >= min_vrp_ratio and vrp_diff >= min_vrp_diff)
    vrp_meta = {
        "atm_iv_pct": atm_iv,
        "ref_rv_ann_pct": round(float(ref_rv), 2) if finite(ref_rv) else None,
        "vrp_rv_basis": t.get("vrp_rv_basis"),
        "vrp_ratio": vrp_ratio,
        "vrp_diff_pts": vrp_diff,
        "min_vrp_ratio": min_vrp_ratio,
        "min_vrp_diff_pts": min_vrp_diff,
    }
    if vrp_ratio is not None and vrp_diff is not None:
        vrp_detail = f"IV {atm_iv:.2f}% / RV {float(ref_rv):.2f}% ({vrp_ratio:.2f}x, {vrp_diff:+.2f}pt) ≥ {min_vrp_ratio:.2f}x & {min_vrp_diff:+.1f}pt"
    else:
        vrp_detail = "UNAVAILABLE (ATM IV or causal RV missing)"
    gate("Volatility Risk Premium (VRP)", vrp_ok, vrp_detail)

    result = {
        "sleeve_id": sid,
        "label": s_cfg.get("label", sid),
        "holding_mode": s_cfg.get("holding_mode", "INTRADAY"),
        "gates": gates,
        "expiry": exp,
        "candidate": None,
        "candidates_checked": 0,
        "vrp_meta": vrp_meta,
        "telemetry": t,
        "ml": snapshot.get("ml", {}),
        "reject_counts": {},
    }
    if not all(g["passed"] for g in gates):
        result["status"] = "WATCHING"
        return result

    cal_dte = (datetime.strptime(exp, "%Y-%m-%d").date() - now.date()).days
    sigma_key = "daily_1d_sigma_pts" if s_cfg.get("sigma_basis") == "DAILY_1D_RV_SIGMA" else "remaining_move_pts"
    sigma = t.get(sigma_key)
    if not finite(sigma) and sigma_key == "daily_1d_sigma_pts":
        sigma = t.get("remaining_move_pts")
    if not finite(spot) or not finite(sigma) or sigma <= 0:
        gate("Volatility range cushion", False, "Completed realized-volatility history unavailable")
        result["status"] = "WATCHING"
        return result

    min_dist_floor = float(s_cfg.get("min_short_distance_pts", 0.0))
    min_tent = float(s_cfg.get("min_tent_width_pts", 0.0))
    d_min = float(s_cfg["short_delta_min"])
    d_max = float(s_cfg["short_delta_max"])
    far_cutoff = int(s_cfg.get("far_dte_delta_cutoff", 99))
    if sid == "MULTIDAY_THETA_HOLD":
        if now.weekday() == 4:
            min_dist_floor = max(min_dist_floor, float(s_cfg.get("friday_min_short_distance_pts", min_dist_floor)))
            min_tent = max(min_tent, float(s_cfg.get("friday_min_tent_width_pts", min_tent)))
            if s_cfg.get("friday_short_delta_max") is not None:
                d_max = min(d_max, float(s_cfg["friday_short_delta_max"]))
        elif cal_dte >= far_cutoff:
            min_dist_floor = max(min_dist_floor, float(s_cfg.get("far_dte_min_short_distance_pts", min_dist_floor)))
            min_tent = max(min_tent, float(s_cfg.get("far_dte_min_tent_width_pts", min_tent)))
            if s_cfg.get("short_delta_max_far_dte") is not None:
                d_max = min(d_max, float(s_cfg["short_delta_max_far_dte"]))

    min_dist = max(min_dist_floor, float(s_cfg.get("min_short_distance_sigma", 0.5)) * float(sigma))
    d_tgt = float(s_cfg.get("short_delta_target", 0.22))

    chain_map = {(q.get("strike"), q.get("option_type")): q for q in chain}
    widths = list(s_cfg["wing_widths_pts"])

    shorts = {}
    for ot in ("PE", "CE"):
        eligible = []
        for q in chain:
            if q.get("option_type") != ot or not finite(q.get("delta")) or not finite(q.get("strike")):
                continue
            abs_d = abs(q["delta"])
            if not (d_min <= abs_d <= d_max):
                continue
            dist_ok = (q["strike"] <= spot - min_dist) if ot == "PE" else (q["strike"] >= spot + min_dist)
            if not dist_ok:
                continue
            has_wing = any(
                ((q["strike"] - w, "PE") if ot == "PE" else (q["strike"] + w, "CE")) in chain_map
                for w in widths
            )
            eligible.append((0 if has_wing else 1, abs(abs_d - d_tgt), -q["strike"] if ot == "PE" else q["strike"], q))
        eligible.sort(key=lambda item: (item[0], item[1], item[2]))
        shorts[ot] = [item[3] for item in eligible]

    reject = result["reject_counts"]

    def fail(reason: str):
        reject[reason] = reject.get(reason, 0) + 1

    candidates = []
    for ot in ("PE", "CE"):
        if not shorts[ot]:
            fail(f"NO_{ot}_SHORT_WITH_QUOTED_DELTA_AND_RANGE_CUSHION")

    for put in shorts["PE"]:
        for call in shorts["CE"]:
            if call["strike"] - put["strike"] < min_tent:
                fail("TENT_TOO_NARROW")
                continue
            for width in widths:
                result["candidates_checked"] += 1
                wing_p, wing_c = chain_map.get((put["strike"] - width, "PE")), chain_map.get((call["strike"] + width, "CE"))
                if not wing_p or not wing_c:
                    fail("WING_NOT_IN_SHARED_FEED")
                    continue
                qs = [wing_p, wing_c, put, call]  # paper buys both wings before either short
                lot = put.get("lot_size")
                if not isinstance(lot, int) or lot <= 0 or any(q.get("lot_size") != lot for q in qs):
                    fail("LOT_SIZE_UNAVAILABLE_OR_MISMATCH")
                    continue
                qty = lot * int(s_cfg["lot_count"])
                signs = [1, 1, -1, -1]
                fills = [depth_fill(q, "BUY" if s > 0 else "SELL", qty, now, s_cfg, for_exit=False) for q, s in zip(qs, signs)]
                if any(not f["ok"] for f in fills):
                    fail(next(f["reason"] for f in fills if not f["ok"]))
                    continue
                times = [f["depth_timestamp_ms"] for f in fills]
                if max(times) - min(times) > s_cfg["max_cross_leg_skew_ms"]:
                    fail("CROSS_LEG_SKEW")
                    continue
                if any(not finite(q.get(k)) for q in qs for k in ("delta", "theta", "gamma", "vega", "iv")) or any(q["iv"] <= 0 for q in qs):
                    fail("GREEKS_OR_IV_UNAVAILABLE")
                    continue
                greeks = {k: round(sum(s * q[k] for s, q in zip(signs, qs)), 6) for k in ("delta", "theta", "gamma", "vega")}
                if abs(greeks["delta"]) > s_cfg["max_abs_net_delta"]:
                    fail("DIRECTIONAL_EXPOSURE")
                    continue
                if s_cfg["require_positive_net_theta"] and greeks["theta"] <= 0:
                    fail("NET_THETA_NOT_POSITIVE")
                    continue
                labels = ["Long put wing", "Long call wing", "Short put", "Short call"]
                legs = [
                    {
                        "instrument_key": q["instrument_key"],
                        "underlying": str(q.get("underlying") or s_cfg.get("underlying") or "NIFTY"),
                        "trading_symbol": str(q.get("trading_symbol") or f"NIFTY {int(q['strike'])} {q['option_type']} {q['expiry']}"),
                        "strike": q["strike"],
                        "option_type": q["option_type"],
                        "expiry": q["expiry"],
                        "lot_size": q["lot_size"],
                        "qty": s * qty,
                        "entry_price": f["fill_price"],
                        "label": label,
                    }
                    for q, s, f, label in zip(qs, signs, fills, labels)
                ]
                acc = package_accounting(legs, now.date().isoformat())
                credit, costs = acc["entry_cashflow"], acc["total_friction"]
                risk = acc["risk"]
                if not risk["is_defined_risk"] or risk["final_package_max_loss_after_friction_inr"] > s_cfg["max_package_loss_inr"]:
                    fail("MAX_PACKAGE_LOSS")
                    continue
                if risk["buy_first_incomplete_leg_exposure_inr"] > s_cfg["max_incomplete_leg_exposure_inr"]:
                    fail("INCOMPLETE_LEG_EXPOSURE")
                    continue
                if credit < s_cfg["min_credit_inr"] or credit < s_cfg["min_credit_to_roundtrip_cost"] * costs:
                    fail("INSUFFICIENT_CREDIT_AFTER_COSTS")
                    continue
                tgt_net, stp_net = _net_exit_thresholds(credit, costs, s_cfg)
                ract_net, rlock_net = _ratchet_thresholds(credit, costs, s_cfg)
                candidates.append({
                    "sleeve_id": sid,
                    "holding_mode": s_cfg.get("holding_mode", "INTRADAY"),
                    "calendar_dte_at_entry": cal_dte,
                    "legs": legs,
                    "accounting_preview": acc,
                    "credit_inr": credit,
                    "entry_est_friction_inr": costs,
                    "target_net_pnl_inr": tgt_net,
                    "stop_net_pnl_inr": stp_net,
                    "ratchet_activation_net_pnl_inr": ract_net,
                    "ratchet_lock_net_pnl_inr": rlock_net,
                    "max_short_abs_delta_exit": s_cfg.get("max_short_abs_delta_exit"),
                    "vrp_meta": vrp_meta,
                    "risk_reserve_inr": max(risk["final_package_max_loss_after_friction_inr"], risk["buy_first_incomplete_leg_exposure_inr"]),
                    "greeks_per_unit": greeks,
                    "width_pts": width,
                    "short_put": put["strike"],
                    "short_call": call["strike"],
                    "score": round((credit - costs) / max(1.0, risk["final_package_max_loss_after_friction_inr"]), 4),
                    "fill_model": "OBSERVED_DEPTH_SNAPSHOT_PAPER_NOT_BROKER_ACK",
                })
    candidates.sort(key=lambda x: (-x["score"], x["width_pts"], x["short_put"]))
    result["candidate"] = candidates[0] if candidates else None
    gate(
        "Four-leg risk and liquidity",
        bool(candidates),
        " | ".join(f"{k}: {v}" for k, v in sorted(reject.items())) if not candidates else f"{len(candidates)} eligible packages",
    )
    result["status"] = "READY_PAPER" if candidates else "WATCHING"
    return result


def select_condor(snapshot: dict, now: datetime, cfg: dict) -> dict:
    """Evaluates all configured sleeves (0-DTE Intraday + Multi-Day Theta Hold) cleanly in one pass."""
    now = ist_time(now)
    order = tuple(cfg.get("sleeve_order") or SLEEVE_ORDER)
    sleeves_cfg = cfg.get("sleeves") or {}
    if not sleeves_cfg:
        res = select_condor_for_sleeve(snapshot, now, cfg, "INTRADAY_0DTE_EXPIRY")
        return {**res, "sleeves": {"INTRADAY_0DTE_EXPIRY": res}}

    sleeve_results = {}
    for sid in order:
        if sid in sleeves_cfg:
            sleeve_results[sid] = select_condor_for_sleeve(snapshot, now, cfg, sid)
    primary = next((r for r in sleeve_results.values() if r.get("candidate")), None)
    if primary is None:
        primary = next((r for r in sleeve_results.values() if r.get("expiry")), None) or next(iter(sleeve_results.values()))
    total_checked = sum(r.get("candidates_checked", 0) for r in sleeve_results.values())
    merged_rejects = {}
    for sid, r in sleeve_results.items():
        for k, v in (r.get("reject_counts") or {}).items():
            merged_rejects[f"{sid}:{k}"] = v
    return {
        "status": "READY_PAPER" if any(r.get("candidate") for r in sleeve_results.values()) else primary["status"],
        "expiry": primary.get("expiry"),
        "candidate": primary.get("candidate"),
        "candidates_checked": total_checked,
        "gates": primary.get("gates", []),
        "reject_counts": merged_rejects,
        "vrp_meta": primary.get("vrp_meta"),
        "telemetry": snapshot.get("telemetry") or {},
        "ml": snapshot.get("ml", {}),
        "primary_sleeve": primary.get("sleeve_id"),
        "sleeves": sleeve_results,
    }
