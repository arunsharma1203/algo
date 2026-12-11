"""Paper-only Dual-Sleeve cycle, causal capital reservations, profit-lock ratchet, and durable audit history.

No brokers, live adapters, old orchestrator constructors, background threads,
unbounded subscription mutations, or shared database writes exist in this module.
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime

from .gateway import CondorDataGateway
from .ledger import CondorLedger
from .strategy import (
    SLEEVE_ORDER,
    _net_exit_thresholds,
    _ratchet_thresholds,
    config_hash,
    ist_time,
    load_protocol,
    mark_package,
    now_ist,
    resolve_sleeve_config,
    select_condor,
    settle_expired_package,
)

logger = logging.getLogger(__name__)


def _is_market_hours_ist(now: datetime) -> bool:
    now = ist_time(now)
    return now.weekday() < 5 and "09:15" <= now.strftime("%H:%M") <= "15:30"


class IronCondorService:
    simulation_mode = True

    def __init__(self, ledger_path=None, gateway=None, config=None):
        self.cfg = config or load_protocol()
        if self.cfg.get("simulation_mode") is not True:
            raise ValueError("Only paper simulation is supported")
        self.ledger = CondorLedger(ledger_path)
        self.gateway = gateway or CondorDataGateway()
        self._lock = threading.RLock()
        self._last_error = None
        self._latest_assessment = None
        self._pin_status = {
            "feed_attached": False,
            "active_pins_count": 0,
            "pinned_exclusively": [],
            "reused_existing_keys": [],
            "released_from_stream": [],
            "skipped_due_to_headroom": [],
        }
        self._last_persisted_scan_id = None
        self._last_persisted_sig = None

    def status(self, now: datetime | None = None) -> dict:
        with self._lock:
            return self._status_impl(now)

    def _status_impl(self, now: datetime | None = None) -> dict:
        view = self.ledger.overview()
        if self._latest_assessment is not None:
            view["assessment"] = self._latest_assessment
        all_packages = view["packages"]
        totals = view.pop("totals")
        ref_now = ist_time(now or now_ist())
        in_session = _is_market_hours_ist(ref_now)
        stale_grace_ms = int(self.cfg.get("stale_mark_grace_ms", self.cfg["max_quote_age_ms"] * 3))
        open_packages = [p for p in all_packages if p["status"] != "CLOSED"]

        def is_unpriced_live(p: dict) -> bool:
            if p.get("status") == "EXPIRED_SETTLEMENT_REQUIRED":
                return True
            if p.get("mark_status") != "PRICED":
                return True
            if not p.get("last_mark_at"):
                return True
            if not in_session:
                return False
            age_ms = (ref_now - ist_time(datetime.fromisoformat(p["last_mark_at"]))).total_seconds() * 1000.0
            return age_ms > stale_grace_ms

        unpriced = any(is_unpriced_live(p) for p in open_packages)
        if not open_packages:
            mark_context = "FLAT"
        elif unpriced:
            mark_context = "UNPRICED_LIVE_OR_EXPIRED"
        elif not in_session:
            mark_context = "MARKET_CLOSED_LAST_MARK"
        else:
            mark_context = "LIVE_PRICED"

        mtm = None if unpriced else round(sum(float(p.get("mark_net_pnl") or 0.0) for p in open_packages), 2)
        reserve = sum(float(p.get("risk_reserve_inr") or 0.0) for p in open_packages)

        by_sleeve = {}
        order = tuple(self.cfg.get("sleeve_order") or SLEEVE_ORDER)
        for sid in order:
            s_closed = [p for p in all_packages if p.get("sleeve_id") == sid and p["status"] == "CLOSED"]
            s_open = [p for p in open_packages if p.get("sleeve_id") == sid]
            s_realized = round(sum(float(p.get("net_pnl") or 0.0) for p in s_closed), 2)
            s_wins = sum(1 for p in s_closed if float(p.get("net_pnl") or 0.0) > 0)
            by_sleeve[sid] = {
                "closed_trades": len(s_closed),
                "open_packages": len(s_open),
                "wins": s_wins,
                "win_rate_pct": round(s_wins / len(s_closed) * 100.0, 1) if s_closed else None,
                "realized_net_inr": s_realized,
                "reserved_inr": round(sum(float(p.get("risk_reserve_inr") or 0.0) for p in s_open), 2),
            }

        latest_t = ((view.get("assessment") or {}).get("telemetry") or {})
        v2_cnt = latest_t.get("v2_short_vol_open_count")
        short_vol_overlap = {
            "v2_book_a_open": v2_cnt,
            "overlap_warning": bool(isinstance(v2_cnt, int) and v2_cnt > 0 and len(open_packages) > 0),
        }

        return {
            "simulation_mode": True,
            "live_capable": False,
            "protocol": self.cfg,
            "protocol_hash": config_hash(self.cfg),
            "validation_status": "UNVALIDATED_FORWARD_PAPER",
            "cycle_error": self._last_error,
            "pin_status": self._pin_status,
            "short_vol_overlap": short_vol_overlap,
            **view,
            "portfolio": {
                "closed_trades": totals[0],
                "realized_net_inr": round(totals[1], 2),
                "wins": totals[2],
                "win_rate_pct": round(totals[2] / totals[0] * 100, 1) if totals[0] else None,
                "starting_capital_inr": self.cfg["starting_capital_inr"],
                "cash_after_realized_inr": round(self.cfg["starting_capital_inr"] + totals[1], 2),
                "reserved_inr": round(reserve, 2),
                "unrealized_net_inr": mtm,
                "equity_inr": round(self.cfg["starting_capital_inr"] + totals[1] + mtm, 2) if mtm is not None else None,
                "open_packages": len(open_packages),
                "unpriced_exposure": unpriced,
                "mark_context": mark_context,
                "by_sleeve": by_sleeve,
            },
            "execution": {
                "fill_model": "OBSERVED_DEPTH_SNAPSHOT_PAPER_NOT_BROKER_ACK",
                "expiry": "Dual-sleeve: 0-DTE expiry intraday + 1–7 DTE multi-day theta hold",
                "holding": "Sleeve-specific: intraday 15:15 exit vs multi-day hold until net target/ratchet/stop/expiry",
                "margin": "Own paper loss/wing reserves, not certified broker SPAN",
                "feed": "Read-only NIFTY feed; bounded owner pins active only for open packages",
            },
        }

    def cycle(self, now: datetime | None = None) -> dict:
        now = ist_time(now or now_ist())
        if not self._lock.acquire(blocking=False):
            return self.status(now)
        try:
            snapshot = self.gateway.snapshot(now, self.cfg)
            assessment = select_condor(snapshot, now, self.cfg)
            day, stamp, hhmm = now.date().isoformat(), now.isoformat(), now.strftime("%H:%M")
            proto_h = config_hash(self.cfg)
            scan_id = f"{day}_{now.strftime('%H%M')}_{proto_h[:12]}"
            assessment.update(observed_at=stamp, bar_ts=snapshot.get("bar_ts"), protocol_hash=proto_h, scan_id=scan_id)

            sleeves_assess = assessment.get("sleeves") or {}
            can_open_any = any(
                isinstance(sa, dict) and sa.get("candidate") and sa.get("status") == "READY_PAPER"
                for sa in sleeves_assess.values()
            )
            status_sig = (
                tuple(sorted((k, v.get("status"), v.get("expiry")) for k, v in sleeves_assess.items())),
                bool(snapshot.get("bars_ready")),
            )
            with self.ledger.read() as rconn:
                has_db = rconn is not None
                open_cnt_pre = (
                    rconn.execute("SELECT count(*) FROM ic_packages WHERE status != 'CLOSED'").fetchone()[0]
                    if rconn is not None
                    else 0
                )
                enabled_pre = self.ledger.state(rconn, "entries_enabled", True) if rconn is not None else True
            if (
                has_db
                and open_cnt_pre == 0
                and (not can_open_any or not enabled_pre)
                and self._last_persisted_scan_id == scan_id
                and self._last_persisted_sig == (status_sig, enabled_pre)
            ):
                self._latest_assessment = assessment
                self._last_error = None
                return self.status(now)

            open_after_cycle = []
            with self.ledger.write() as conn:
                open_rows = conn.execute("SELECT payload_json FROM ic_packages WHERE status != 'CLOSED'").fetchall()
                open_pre = [json.loads(r[0]) for r in open_rows]
                all_realized_pre = float(
                    conn.execute("SELECT COALESCE(sum(net_pnl), 0) FROM ic_packages WHERE status = 'CLOSED'").fetchone()[0]
                )
                pre_cycle_reserved = sum(float(p.get("risk_reserve_inr") or 0.0) for p in open_pre)
                had_open_by_sleeve = {str(p.get("sleeve_id") or "LEGACY_V1") for p in open_pre}

                for p in open_pre:
                    sid = str(p.get("sleeve_id") or "INTRADAY_0DTE_EXPIRY")
                    exit_cfg = p.get("protocol") or {}
                    if "sleeves" in exit_cfg:
                        _, exit_cfg = resolve_sleeve_config(exit_cfg, sid)
                    holding_mode = str(
                        exit_cfg.get("holding_mode")
                        or p.get("holding_mode")
                        or ("MULTIDAY" if sid == "MULTIDAY_THETA_HOLD" else "INTRADAY")
                    )
                    exp_s = str(p.get("expiry") or p["entry_day"])[:10]
                    due = (
                        (day > exp_s or (day == exp_s and hhmm >= exit_cfg["squareoff"]))
                        if holding_mode == "MULTIDAY"
                        else (day > p["entry_day"] or hhmm >= exit_cfg["squareoff"])
                    )
                    post_expiry = (day > exp_s) or (day == exp_s and hhmm > "15:30")

                    mark = mark_package(p["legs"], snapshot["quotes"], now, exit_cfg, day)
                    if not mark["ok"]:
                        if post_expiry:
                            spot_exp = self.gateway.read_expiry_close_spot(exp_s)
                            if spot_exp is not None:
                                acc = settle_expired_package(p["legs"], spot_exp, exp_s)
                                p.update(
                                    status="CLOSED",
                                    exited_at=stamp,
                                    exit_reason="CASH_SETTLED_EXPIRY_CLOSE_PROXY",
                                    net_pnl=acc["net_pnl"],
                                    accounting=acc,
                                    mark_status="PRICED",
                                    mark_reason=f"CLOSE_PROXY_SPOT:{spot_exp}",
                                    mark_net_pnl=acc["net_pnl"],
                                    last_mark_at=stamp,
                                    last_accounting=acc,
                                )
                            else:
                                p.update(
                                    status="EXPIRED_SETTLEMENT_REQUIRED",
                                    mark_status="UNPRICED",
                                    mark_reason=mark["reason"],
                                    mark_net_pnl=None,
                                    last_attempt_at=stamp,
                                )
                        else:
                            p.update(
                                mark_status="UNPRICED",
                                mark_reason=mark["reason"],
                                mark_net_pnl=None,
                                last_attempt_at=stamp,
                                status="EXIT_PENDING" if due else p["status"],
                            )
                        self.ledger.save_package(conn, p)
                        continue

                    acc = mark["accounting"]
                    net_now = float(acc["net_pnl"])
                    target_net = p.get("target_net_pnl_inr")
                    stop_net = p.get("stop_net_pnl_inr")
                    if target_net is None or stop_net is None:
                        target_net, stop_net = _net_exit_thresholds(
                            float(p["credit_inr"]),
                            float(p.get("entry_est_friction_inr") or acc.get("total_friction") or 0.0),
                            exit_cfg,
                        )

                    # Close-only monotonic breakeven ratchet (Upgrade 4)
                    act_net = p.get("ratchet_activation_net_pnl_inr")
                    lock_net = p.get("ratchet_lock_net_pnl_inr")
                    if (act_net is None or lock_net is None) and ("ratchet_activation_net_fraction" in exit_cfg):
                        act_net, lock_net = _ratchet_thresholds(
                            float(p["credit_inr"]),
                            float(p.get("entry_est_friction_inr") or acc.get("total_friction") or 0.0),
                            exit_cfg,
                        )
                    prev_best = p.get("best_mark_net_pnl_inr")
                    best_net = net_now if prev_best is None else max(float(prev_best), net_now)
                    ratchet_stop = p.get("ratchet_stop_net_pnl_inr")
                    if act_net is not None and lock_net is not None and best_net >= float(act_net):
                        ratchet_stop = float(lock_net) if ratchet_stop is None else max(float(ratchet_stop), float(lock_net))

                    max_delta_exit = p.get("max_short_abs_delta_exit")
                    if max_delta_exit is None:
                        max_delta_exit = exit_cfg.get("max_short_abs_delta_exit")
                    short_max_delta = mark.get("short_max_abs_delta")

                    reason = None
                    if due:
                        if day > exp_s or (holding_mode == "INTRADAY" and day > p["entry_day"]):
                            reason = "OVERDUE_EXIT"
                        elif holding_mode == "MULTIDAY":
                            reason = "EXPIRY_CUTOFF"
                        else:
                            reason = "EOD_SQUAREOFF"
                    elif net_now <= float(stop_net):
                        reason = "PACKAGE_RISK_STOP"
                    elif (
                        max_delta_exit is not None
                        and short_max_delta is not None
                        and float(short_max_delta) >= float(max_delta_exit)
                    ):
                        reason = "GAMMA_DELTA_BREACH_STOP"
                    elif ratchet_stop is not None and net_now <= float(ratchet_stop):
                        reason = "PROFIT_LOCK_RATCHET_STOP"
                    elif net_now >= float(target_net):
                        reason = "CREDIT_CAPTURE_TARGET"

                    p.update(
                        mark_status="PRICED",
                        mark_reason=None,
                        mark_net_pnl=net_now,
                        best_mark_net_pnl_inr=round(best_net, 2),
                        ratchet_stop_net_pnl_inr=ratchet_stop,
                        last_short_max_abs_delta=short_max_delta,
                        last_mark_at=stamp,
                        last_accounting=acc,
                    )
                    if reason:
                        p.update(
                            status="CLOSED",
                            exited_at=stamp,
                            exit_reason=reason,
                            net_pnl=net_now,
                            accounting=acc,
                        )
                    self.ledger.save_package(conn, p)

                realized_today = float(
                    conn.execute(
                        "SELECT COALESCE(sum(net_pnl), 0) FROM ic_packages WHERE status='CLOSED' AND substr(exited_at,1,10)=?",
                        (day,),
                    ).fetchone()[0]
                )
                remaining_rows = conn.execute("SELECT payload_json FROM ic_packages WHERE status != 'CLOSED'").fetchall()
                remaining_pkgs = [json.loads(r[0]) for r in remaining_rows]
                enabled = self.ledger.state(conn, "entries_enabled", True)
                any_unpriced = any(
                    rp.get("mark_status") != "PRICED" or rp.get("status") == "EXPIRED_SETTLEMENT_REQUIRED"
                    for rp in remaining_pkgs
                )

                order = tuple(self.cfg.get("sleeve_order") or SLEEVE_ORDER)
                opened_this_cycle_reserved = 0.0
                opened_this_cycle_count = 0
                any_sleeve_opened = False
                any_sleeve_blocked = False
                max_total_open = int(self.cfg.get("max_open_packages_total", 2))

                for sid in order:
                    sa = sleeves_assess.get(sid)
                    if sa is None:
                        continue
                    _, sleeve_cfg = resolve_sleeve_config(self.cfg, sid)
                    sleeve_rem = sum(1 for rp in remaining_pkgs if rp.get("sleeve_id") == sid)
                    today_cnt_s = conn.execute(
                        "SELECT count(*) FROM ic_packages WHERE entry_day=? AND sleeve_id=?", (day, sid)
                    ).fetchone()[0]
                    cand = sa.get("candidate")
                    cand_exp = sa.get("expiry") or ""
                    exp_cnt_s = (
                        conn.execute(
                            "SELECT count(*) FROM ic_packages WHERE sleeve_id=? AND expiry=?", (sid, cand_exp)
                        ).fetchone()[0]
                        if cand_exp
                        else 0
                    )

                    reasons = []
                    if not enabled:
                        reasons.append("NEW_PAPER_ENTRIES_PAUSED")
                    if any_unpriced:
                        reasons.append("UNPRICED_OPEN_EXPOSURE")
                    if len(open_pre) + opened_this_cycle_count >= max_total_open or len(remaining_pkgs) + opened_this_cycle_count >= max_total_open:
                        reasons.append("MAX_OPEN_PACKAGES_TOTAL")
                    if sleeve_rem > 0 or sid in had_open_by_sleeve:
                        reasons.append("EXISTING_POSITION_OR_SAME_CYCLE_EXIT")
                    if today_cnt_s >= int(sleeve_cfg.get("max_packages_per_day", 1)):
                        reasons.append("DAILY_PACKAGE_LIMIT")
                    if cand_exp and exp_cnt_s >= int(sleeve_cfg.get("max_packages_per_expiry", 1)):
                        reasons.append("EXPIRY_PACKAGE_LIMIT")
                    if realized_today <= -float(self.cfg["daily_loss_limit_inr"]):
                        reasons.append("DAILY_LOSS_LIMIT")
                    avail_cap = (
                        float(self.cfg["starting_capital_inr"])
                        + all_realized_pre
                        - pre_cycle_reserved
                        - opened_this_cycle_reserved
                    )
                    if cand and float(cand["risk_reserve_inr"]) > avail_cap:
                        reasons.append("INSUFFICIENT_UNRESERVED_PAPER_CAPITAL")
                    sa["portfolio_blocks"] = reasons

                    if cand and not reasons and sa.get("status") == "READY_PAPER":
                        init_mark = mark_package(cand["legs"], snapshot["quotes"], now, sleeve_cfg, day)
                        if init_mark["ok"]:
                            init_net = init_mark["accounting"]["net_pnl"]
                            mark_fields = {
                                "mark_status": "PRICED",
                                "mark_reason": None,
                                "mark_net_pnl": init_net,
                                "best_mark_net_pnl_inr": init_net,
                                "ratchet_stop_net_pnl_inr": None,
                                "last_short_max_abs_delta": init_mark.get("short_max_abs_delta"),
                                "last_mark_at": stamp,
                                "last_accounting": init_mark["accounting"],
                            }
                        else:
                            mark_fields = {
                                "mark_status": "AWAITING_NEXT_OBSERVED_BOOK",
                                "mark_reason": init_mark.get("reason"),
                                "mark_net_pnl": None,
                                "best_mark_net_pnl_inr": None,
                                "ratchet_stop_net_pnl_inr": None,
                                "last_short_max_abs_delta": None,
                            }
                        p_new = {
                            **cand,
                            "package_id": "ic_" + uuid.uuid4().hex[:16],
                            "sleeve_id": sid,
                            "entry_day": day,
                            "status": "OPEN",
                            "entered_at": stamp,
                            "expiry": sa["expiry"],
                            "protocol": sleeve_cfg,
                            "protocol_hash": proto_h,
                            "entry_telemetry": assessment["telemetry"],
                            "entry_ml": assessment["ml"],
                            "net_pnl": None,
                            "simulation_mode": True,
                            **mark_fields,
                        }
                        self.ledger.save_package(conn, p_new)
                        sa.update(status="PAPER_OPENED", package_id=p_new["package_id"])
                        opened_this_cycle_reserved += float(cand["risk_reserve_inr"])
                        opened_this_cycle_count += 1
                        any_sleeve_opened = True
                    elif reasons:
                        sa["status"] = "PORTFOLIO_BLOCKED"
                        any_sleeve_blocked = True

                primary_sid = assessment.get("primary_sleeve")
                primary_sa = sleeves_assess.get(primary_sid) if primary_sid else None
                if any_sleeve_opened:
                    opened_sa = next(sa for sa in sleeves_assess.values() if sa.get("status") == "PAPER_OPENED")
                    assessment.update(
                        status="PAPER_OPENED",
                        package_id=opened_sa["package_id"],
                        expiry=opened_sa.get("expiry"),
                        candidate=opened_sa.get("candidate"),
                        gates=opened_sa.get("gates", []),
                        portfolio_blocks=opened_sa.get("portfolio_blocks", []),
                    )
                elif any_sleeve_blocked and primary_sa and primary_sa.get("portfolio_blocks"):
                    assessment["status"] = "PORTFOLIO_BLOCKED"
                    assessment["portfolio_blocks"] = primary_sa["portfolio_blocks"]
                else:
                    assessment["portfolio_blocks"] = (primary_sa or {}).get("portfolio_blocks", [])

                self.ledger.set_state(conn, "assessment", assessment)
                if self._last_persisted_scan_id != scan_id:
                    conn.execute(
                        "INSERT OR REPLACE INTO ic_evaluations VALUES (?,?,?)",
                        (scan_id, stamp, json.dumps(assessment, allow_nan=False)),
                    )
                    self.ledger.prune_evaluations(conn, keep=500)
                else:
                    conn.execute(
                        "INSERT OR IGNORE INTO ic_evaluations VALUES (?,?,?)",
                        (scan_id, stamp, json.dumps(assessment, allow_nan=False)),
                    )

                open_after_cycle = [
                    json.loads(r[0])
                    for r in conn.execute("SELECT payload_json FROM ic_packages WHERE status != 'CLOSED'").fetchall()
                ]
                self._last_persisted_scan_id = scan_id
                self._last_persisted_sig = (status_sig, enabled)
                self._latest_assessment = assessment

            self._pin_status = self.gateway.sync_open_leg_pins(open_after_cycle, day, self.cfg)
            self._last_error = None
            return self.status(now)
        except Exception as exc:
            self._last_error = {"observed_at": now.isoformat(), "message": str(exc)}
            raise
        finally:
            self._lock.release()


_SERVICE = None
_INSTANCE_LOCK = threading.Lock()


def get_service() -> IronCondorService:
    global _SERVICE
    with _INSTANCE_LOCK:
        if _SERVICE is None:
            _SERVICE = IronCondorService()
        return _SERVICE


def scheduled_paper_cycle():
    now = now_ist()
    if now.weekday() >= 5 or not "09:15" <= now.strftime("%H:%M") <= "15:30":
        return
    try:
        get_service().cycle(now)
    except Exception:
        logger.exception("Iron Condor isolated paper cycle failed")
