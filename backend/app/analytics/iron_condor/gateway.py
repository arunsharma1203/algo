"""Read-only snapshots from already-loaded feeds, causal canonical SQLite records, and bounded open-leg pinning.

No old orchestrator is instantiated, no subscriptions are changed on unentered contracts,
no network/REST calls are made, and existing quote dictionaries are never mutated.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import sqlite3
import statistics
import sys
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

from .strategy import IST, finite, ist_time

BACKEND = Path(__file__).resolve().parents[3]


def parse_time(value) -> datetime | None:
    try:
        return ist_time(datetime.fromisoformat(str(value)))
    except (ValueError, TypeError):
        return None


@lru_cache(maxsize=1)
def causal_math():
    """Load only the existing pure math file, bypassing service package __init__."""
    path = BACKEND / "app/analytics/option_sniffer_advance_s205/s205_meta_model.py"
    spec = importlib.util.spec_from_file_location("_iron_condor_causal_indicators", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stream_manager_instance():
    module = sys.modules.get("app.analytics.option_sniffer.option_stream_manager")
    cls = getattr(module, "OptionStreamManager", None) if module else None
    return getattr(cls, "_instance", None) if cls else None


def _prior_complete_daily_rvs(bars: list[dict], now: datetime) -> list[float]:
    """Annualized close-to-close realized volatility (%) per complete 375-bar prior session."""
    grouped: dict = {}
    today_d = now.date()
    for b in bars:
        dt_b = b["dt"]
        if dt_b.date() < today_d and "09:15" <= dt_b.strftime("%H:%M") <= "15:29":
            grouped.setdefault(dt_b.date(), []).append(b)
    daily: list[float] = []
    for day in sorted(grouped):
        rows = grouped[day]
        if len(rows) != 375 or rows[0]["dt"].strftime("%H:%M") != "09:15" or rows[-1]["dt"].strftime("%H:%M") != "15:29":
            continue
        daily.append(math.sqrt(252 * sum(math.log(b["close"] / a["close"]) ** 2 for a, b in zip(rows, rows[1:]))) * 100)
    return daily


class CondorDataGateway:
    def __init__(self, market_path: str | None = None, v2_db_path: str | None = None):
        self.market_path = Path(market_path) if market_path else BACKEND / "market_data.db"
        self.v2_db_path = Path(v2_db_path) if v2_db_path else BACKEND / "data/option_sniffer_advance_v2.db"
        self._prior_bars = []
        self._prior_asof = None

    def _read_bars(self, now: datetime) -> list[dict]:
        if not self.market_path.exists():
            return []
        # URI read-only prevents migrations, WAL-mode changes, creation or ingestion.
        with sqlite3.connect(f"file:{self.market_path.resolve()}?mode=ro", uri=True, timeout=2) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.row_factory = sqlite3.Row
            cached = self._prior_asof is not None and self._prior_asof.date() == now.date() and self._prior_asof <= now
            lower = now.date().isoformat() if cached else (now - timedelta(days=75)).date().isoformat()
            rows = conn.execute("""
                SELECT timestamp, open, high, low, close, volume, available_at,
                       received_at, version, is_complete, is_synthetic, is_gap, is_point_in_time
                FROM continuous_index_ohlcv
                WHERE ticker IN ('NIFTY','Nifty 50','NIFTY 50') AND timestamp >= ? AND timestamp < ?
                ORDER BY timestamp, version
            """, (lower, (now + timedelta(days=1)).date().isoformat())).fetchall()
        unique = {}
        for row in rows:
            r = dict(row)
            ts, available = parse_time(r["timestamp"]), parse_time(r["available_at"] or r["received_at"])
            if ts is None or available is None or available > now or ts + timedelta(minutes=1) > now:
                continue
            if not r["is_complete"] or r["is_synthetic"] or r["is_gap"] or not r["is_point_in_time"]:
                continue
            if not all(finite(r[k]) and r[k] > 0 for k in ("open", "high", "low", "close")) or r["high"] < r["low"]:
                continue
            r["dt"] = ts
            unique[ts] = r
        result = [unique[k] for k in sorted(unique)]
        if cached:
            return self._prior_bars + result
        self._prior_bars = [r for r in result if r["dt"].date() < now.date()]
        self._prior_asof = now
        return result

    def read_expiry_close_spot(self, expiry_date: str) -> float | None:
        """Read-only verified 15:25..15:29 NIFTY close on `expiry_date` for overdue post-expiry settlement."""
        if not self.market_path.exists() or not expiry_date:
            return None
        try:
            exp_dt = datetime.strptime(str(expiry_date)[:10], "%Y-%m-%d").date()
        except ValueError:
            return None
        next_day = (exp_dt + timedelta(days=1)).isoformat()
        exp_iso = exp_dt.isoformat()
        with sqlite3.connect(f"file:{self.market_path.resolve()}?mode=ro", uri=True, timeout=2) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.row_factory = sqlite3.Row
            rows = conn.execute("""
                SELECT timestamp, close, version, is_complete, is_synthetic, is_gap, is_point_in_time
                FROM continuous_index_ohlcv
                WHERE ticker IN ('NIFTY','Nifty 50','NIFTY 50')
                  AND timestamp >= ? AND timestamp < ?
                ORDER BY timestamp, version
            """, (exp_iso, next_day)).fetchall()
        latest_valid = None
        for row in rows:
            r = dict(row)
            ts = parse_time(r["timestamp"])
            if ts is None or ts.date() != exp_dt:
                continue
            hm = ts.strftime("%H:%M")
            if not ("15:25" <= hm <= "15:29"):
                continue
            if not r["is_complete"] or r["is_synthetic"] or r["is_gap"] or not r["is_point_in_time"]:
                continue
            if finite(r["close"]) and r["close"] > 0:
                latest_valid = (ts, float(r["close"]))
        return latest_valid[1] if latest_valid else None

    def _read_v2_short_vol_overlap(self) -> int | None:
        """Strictly read-only count of open forward V2 Book A short-vol spreads for overlap awareness."""
        try:
            if not self.v2_db_path.exists():
                return None
            with sqlite3.connect(f"file:{self.v2_db_path.resolve()}?mode=ro", uri=True, timeout=1) as conn:
                conn.execute("PRAGMA query_only=ON")
                has_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='osv2_packages'"
                ).fetchone()
                if not has_tbl:
                    return 0
                cnt = conn.execute("""
                    SELECT count(*) FROM osv2_packages
                    WHERE book_id LIKE 'V2_BOOK_A%'
                      AND run_mode LIKE 'FORWARD%'
                      AND state IN ('OPEN', 'PENDING_LEG2', 'UNWIND_PENDING')
                """).fetchone()[0]
                return int(cnt or 0)
        except Exception:
            return None

    @staticmethod
    def _loaded_feed(now: datetime) -> tuple[list[dict], dict]:
        manager = _stream_manager_instance()
        if manager is None:
            return [], {}
        # Copy only NIFTY-relevant shallow dicts + depth_levels list inside `_lock` (microseconds, thread-safe).
        nifty_items: list[tuple[str, dict, dict]] = []
        indices_copy: dict[str, dict] = {}
        futures_copy: dict[str, dict] = {}
        with manager._lock:
            raw_options = getattr(manager, "_option_quotes", {}) or {}
            raw_contracts = getattr(manager, "_key_to_contract", {}) or {}
            raw_indices = getattr(manager, "_underlying_quotes", {}) or {}
            raw_futures = getattr(manager, "_futures_quotes", {}) or {}
            for key, raw in raw_options.items():
                if not isinstance(raw, dict):
                    continue
                meta = raw_contracts.get(key) or {}
                if meta.get("underlying") != "NIFTY" and raw.get("underlying") != "NIFTY":
                    continue
                raw_copy = dict(raw)
                levels = raw.get("depth_levels")
                if isinstance(levels, list):
                    raw_copy["depth_levels"] = [dict(lv) for lv in levels[:5] if isinstance(lv, dict)]
                nifty_items.append((key, dict(meta) if isinstance(meta, dict) else {}, raw_copy))
            for k in ("INDIAVIX", "INDIA_VIX", "INDIA VIX"):
                v = raw_indices.get(k)
                if isinstance(v, dict):
                    indices_copy[k] = dict(v)
            f_nifty = raw_futures.get("NIFTY")
            if isinstance(f_nifty, dict):
                futures_copy["NIFTY"] = dict(f_nifty)
        quotes = []
        for key, meta, raw in nifty_items:
            q = {**meta, **raw, "instrument_key": key}
            if q.get("underlying") != "NIFTY":
                continue
            # Only a timestamp bound to observed depth may refresh book liquidity.
            q["depth_timestamp_ms"] = raw.get("depth_timestamp_ms") or raw.get("l1_book_timestamp_ms")
            q["availability_ts_ms"] = raw.get("availability_ts_ms") or raw.get("local_receipt_ts_ms") or raw.get("timestamp_ms")
            quotes.append(q)
        return quotes, {"indices": indices_copy, "futures": futures_copy}

    @staticmethod
    def sync_open_leg_pins(open_packages: list[dict], today_str: str, cfg: dict) -> dict:
        """Pins legs of active non-expired open packages under owner='IRON_CONDOR' and releases closed/expired pins."""
        manager = _stream_manager_instance()
        if manager is None or not hasattr(manager, "acquire_owned_pins") or not hasattr(manager, "release_owned_pins"):
            return {
                "feed_attached": False,
                "active_pins_count": 0,
                "pinned_exclusively": [],
                "reused_existing_keys": [],
                "released_from_stream": [],
                "skipped_due_to_headroom": [],
            }
        active_by_key: dict[str, dict] = {}
        for p in open_packages or []:
            if p.get("status") in ("CLOSED", "EXPIRED_SETTLEMENT_REQUIRED"):
                continue
            exp_s = str(p.get("expiry") or "")[:10]
            if exp_s and today_str > exp_s:
                continue
            for leg in p.get("legs") or []:
                ik = str(leg.get("instrument_key") or "").strip()
                if not ik or ik in active_by_key:
                    continue
                stk = leg.get("strike")
                ot = str(leg.get("option_type") or "CE").upper()
                leg_exp = str(leg.get("expiry") or exp_s)[:10]
                active_by_key[ik] = {
                    "instrument_key": ik,
                    "underlying": str(leg.get("underlying") or cfg.get("underlying") or "NIFTY").upper(),
                    "trading_symbol": str(leg.get("trading_symbol") or f"NIFTY {int(stk or 0)} {ot} {leg_exp}"),
                    "expiry": leg_exp,
                    "strike": float(stk) if stk is not None else 0.0,
                    "option_type": ot,
                    "lot_size": int(leg.get("lot_size") or 65),
                    "is_pinned_active_leg": True,
                }
        contracts = list(active_by_key.values())
        acq = (
            manager.acquire_owned_pins(
                owner="IRON_CONDOR",
                contracts=contracts,
                max_owner_pins=int(cfg.get("max_owner_pins", 8)),
                soft_cap=int(cfg.get("ws_soft_cap", 1400)),
                v1_headroom=int(cfg.get("v1_ws_headroom", 100)),
            )
            if contracts
            else {"pinned_exclusively": [], "reused_existing_keys": [], "skipped_due_to_headroom": []}
        )
        with manager._lock:
            manager._ensure_pin_registry_locked()
            currently_owned = [
                ik for ik, owners in manager._pin_owners_by_key.items()
                if "IRON_CONDOR" in owners and ik not in active_by_key
            ]
        rel = manager.release_owned_pins("IRON_CONDOR", currently_owned) if currently_owned else {
            "released_from_stream": [], "retained_for_other_owner": []
        }
        return {
            "feed_attached": True,
            "active_pins_count": len(contracts) - len(acq.get("skipped_due_to_headroom") or []),
            "pinned_exclusively": acq.get("pinned_exclusively") or [],
            "reused_existing_keys": acq.get("reused_existing_keys") or [],
            "released_from_stream": rel.get("released_from_stream") or [],
            "skipped_due_to_headroom": acq.get("skipped_due_to_headroom") or [],
        }

    def _archive_quotes(self, now: datetime) -> list[dict]:
        if not self.market_path.exists():
            return []
        with sqlite3.connect(f"file:{self.market_path.resolve()}?mode=ro", uri=True, timeout=2) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.row_factory = sqlite3.Row
            rows = conn.execute("""
                SELECT * FROM option_sniffer_advance_s205_l5_chain_1m
                WHERE session_date=? AND recorded_at>=? AND recorded_at<=?
                ORDER BY recorded_at,id
            """, (now.date().isoformat(), (now - timedelta(seconds=6)).replace(tzinfo=None).isoformat(), now.replace(tzinfo=None).isoformat())).fetchall()
            has_catalog = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='option_sniffer_candidates'").fetchone()
            lot_map = {}
            if has_catalog:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(option_sniffer_candidates)")}
                if {"instrument_key", "lot_size"}.issubset(cols):
                    lot_map = dict(conn.execute("SELECT instrument_key,lot_size FROM option_sniffer_candidates WHERE underlying='NIFTY'"))
        quotes = {}
        for r in rows:
            r = dict(r)
            available = parse_time(r["recorded_at"])
            age = r["l1_book_age_ms"]
            if available is None or available > now or age is None or age < 0 or age >= 999999:
                continue
            # The archive stores observed age at recorded_at, not a new source timestamp.
            available_ms = int(available.timestamp() * 1000)
            q = {**r, "underlying": "NIFTY", "depth_levels": json.loads(r["depth_json"] or "[]"),
                 "depth_timestamp_ms": available_ms - age, "availability_ts_ms": available_ms,
                 "lot_size": lot_map.get(r["instrument_key"]), "source": "OBSERVED_ARCHIVE"}
            # Read actual lot metadata; never assume historical/current lot sizes.
            quotes[r["instrument_key"]] = q
        if quotes:
            metadata_path = BACKEND / "data/upstox_nse_instruments.json"
            # The archive has no lot-size column. Without observed catalog metadata it
            # remains ineligible for entry rather than inventing a 65-unit lot.
            if metadata_path.exists():
                raw = json.loads(metadata_path.read_text())
                entries = raw if isinstance(raw, list) else []
                lot_map = {r.get("instrument_key"): r.get("lot_size") for r in entries if isinstance(r, dict)}
                for key, q in quotes.items():
                    q["lot_size"] = q.get("lot_size") or lot_map.get(key)
        return list(quotes.values())

    def snapshot(self, now: datetime, cfg: dict) -> dict:
        now = ist_time(now)
        bars = self._read_bars(now)
        today = [r for r in bars if r["dt"].date() == now.date() and "09:15" <= r["dt"].strftime("%H:%M") <= "15:29"]
        quotes, feed = self._loaded_feed(now)
        if not quotes:
            quotes = self._archive_quotes(now)
        telemetry = {k: None for k in (
            "spot", "adx14", "er20", "atr_ratio", "rsi14", "vwap",
            "remaining_move_pts", "daily_1d_sigma_pts",
            "morning_rv_ann_pct", "rv_20d_prior_ann_pct", "causal_ref_rv_ann_pct", "vrp_rv_basis",
            "india_vix", "india_vix_open", "vix_intraday_chg_pct",
            "futures_basis_pts", "futures_oi", "chain_obi", "pcr_oi",
            "chain_net_gex_cr", "gex_regime_advisory", "feed_upstream_lag_ms",
            "v2_short_vol_open_count",
        )}
        out = {"quotes": quotes, "telemetry": telemetry, "bars_ready": False,
               "data_reason": "Waiting for completed current-session bars", "bar_ts": None,
               "ml": {"status": "INSUFFICIENT_HISTORY", "role": "ADVISORY_ONLY", "condor_calibrated": False},
               "source": "READ_ONLY_SHARED_UPSTOX", "observed_at": now.isoformat()}
        if len(today) < 40:
            return out
        contiguous = all((b["dt"] - a["dt"]).total_seconds() == 60 for a, b in zip(today, today[1:]))
        fresh = 0 <= (now - today[-1]["dt"] - timedelta(minutes=1)).total_seconds() <= 90
        if not contiguous or not fresh or today[0]["dt"].strftime("%H:%M") != "09:15":
            out["data_reason"] = "Gaps, missing opening history, or stale completed bars"
            return out
        cm = causal_math()
        closes, highs, lows = ([b[k] for b in today] for k in ("close", "high", "low"))
        adx = cm.compute_adx_series_causal(highs, lows, closes)[0][-1]
        er = cm.compute_er_series_causal(closes)[-1]
        atr_ratio = cm.compute_atrr_series_causal(highs, lows, closes)[-1]
        rsi = cm.compute_rsi14_series_causal(closes)[-1]
        spot = closes[-1]
        # Index volume is often absent; label the causal TP mean as a benchmark,
        # instead of inventing a volume-weighted number from zero index volume.
        vols = [b["volume"] or 0 for b in today]
        total_volume = sum(vols)
        tp = [(b["high"] + b["low"] + b["close"]) / 3 for b in today]
        benchmark = sum(p * v for p, v in zip(tp, vols)) / total_volume if total_volume > 0 else sum(tp) / len(tp)
        r2 = sum(math.log(b / a) ** 2 for a, b in zip(closes, closes[1:]))
        rv_morning = math.sqrt(252 * 374 / max(1, len(today) - 1) * r2) * 100
        daily_prior_rvs = _prior_complete_daily_rvs(bars, now)
        rv_20d_prior = round(sum(daily_prior_rvs[-20:]) / 20.0, 4) if len(daily_prior_rvs) >= 20 else None
        if rv_20d_prior is not None:
            causal_ref_rv = round(0.5 * rv_20d_prior + 0.5 * rv_morning, 4)
            vrp_basis = "BLENDED_20D_MORNING_RV"
        else:
            causal_ref_rv = round(rv_morning, 4)
            vrp_basis = "MORNING_RV_FALLBACK"

        end = now.replace(hour=15, minute=15, second=0, microsecond=0)
        remaining_minutes = max(0, (end - now).total_seconds() / 60)
        remaining_move = spot * rv_morning / 100 * math.sqrt(remaining_minutes / (252 * 375))
        daily_1d_sigma = spot * rv_morning / 100 / math.sqrt(252.0)
        indices, futures = feed.get("indices", {}), feed.get("futures", {})
        vix = indices.get("INDIAVIX") or indices.get("INDIA_VIX") or indices.get("INDIA VIX") or {}
        fut = futures.get("NIFTY") or {}
        now_ms = int(now.timestamp() * 1000)

        def fresh_value(q, key):
            ts = q.get("source_timestamp_ms") or q.get("timestamp_ms")
            return q.get(key) if finite(ts) and 0 <= now_ms - ts <= cfg["max_quote_age_ms"] and finite(q.get(key)) else None

        vix_now = fresh_value(vix, "spot_ltp")
        vix_open = fresh_value(vix, "open")
        vix_chg = (
            round(((float(vix_now) - float(vix_open)) / float(vix_open)) * 100.0, 2)
            if finite(vix_now) and finite(vix_open) and float(vix_now) > 0 and float(vix_open) > 0
            else None
        )
        fpx = fresh_value(fut, "fut_ltp")

        fresh_quotes = [
            q for q in quotes
            if finite(q.get("depth_timestamp_ms")) and 0 <= now_ms - q["depth_timestamp_ms"] <= cfg["max_quote_age_ms"]
        ]
        valid_obis = [q["book_obi_l5"] for q in fresh_quotes if finite(q.get("book_obi_l5"))]
        ce_oi = sum(float(q["oi"]) for q in fresh_quotes if q.get("option_type") == "CE" and finite(q.get("oi")) and q["oi"] >= 0)
        pe_oi = sum(float(q["oi"]) for q in fresh_quotes if q.get("option_type") == "PE" and finite(q.get("oi")) and q["oi"] >= 0)
        pcr_oi = round(pe_oi / ce_oi, 3) if ce_oi > 0 and (ce_oi + pe_oi) > 0 else None

        gex_sum_inr = 0.0
        gex_legs = 0
        for q in fresh_quotes:
            if (
                q.get("option_type") in ("CE", "PE")
                and finite(q.get("gamma"))
                and finite(q.get("oi")) and q["oi"] > 0
                and finite(q.get("lot_size")) and q["lot_size"] > 0
            ):
                sign = 1.0 if q["option_type"] == "CE" else -1.0
                gex_sum_inr += sign * float(q["gamma"]) * float(q["oi"]) * float(q["lot_size"]) * (spot ** 2) * 0.01
                gex_legs += 1
        gex_cr = round(gex_sum_inr / 1e7, 2) if gex_legs > 0 else None
        gex_regime = ("POSITIVE_NET_GEX" if gex_cr >= 0 else "NEGATIVE_NET_GEX") if gex_cr is not None else None

        upstream_lags = [
            q["local_receipt_ts_ms"] - q["depth_exchange_ts_ms"]
            for q in fresh_quotes
            if finite(q.get("local_receipt_ts_ms")) and finite(q.get("depth_exchange_ts_ms"))
            and q["depth_exchange_ts_ms"] > 0 and q["local_receipt_ts_ms"] >= q["depth_exchange_ts_ms"]
        ]
        telemetry.update(
            spot=spot, adx14=adx, er20=er, atr_ratio=atr_ratio, rsi14=rsi,
            vwap=round(benchmark, 3), benchmark_kind="VWAP" if total_volume > 0 else "COMPLETED_TP_MEAN",
            morning_rv_ann_pct=round(rv_morning, 4),
            rv_20d_prior_ann_pct=rv_20d_prior,
            causal_ref_rv_ann_pct=causal_ref_rv,
            vrp_rv_basis=vrp_basis,
            remaining_move_pts=round(remaining_move, 3),
            daily_1d_sigma_pts=round(daily_1d_sigma, 3),
            india_vix=vix_now,
            india_vix_open=vix_open,
            vix_intraday_chg_pct=vix_chg,
            futures_basis_pts=round(fpx - spot, 3) if fpx is not None else None,
            futures_oi=fresh_value(fut, "oi") or fresh_value(fut, "fut_oi"),
            chain_obi=round(sum(valid_obis) / len(valid_obis), 4) if valid_obis else None,
            pcr_oi=pcr_oi,
            chain_net_gex_cr=gex_cr,
            gex_regime_advisory=gex_regime,
            feed_upstream_lag_ms=round(statistics.median(upstream_lags), 1) if upstream_lags else None,
            v2_short_vol_open_count=self._read_v2_short_vol_overlap(),
        )
        out.update(bars_ready=True, data_reason=f"{len(today)} completed causal 1m bars", bar_ts=today[-1]["timestamp"])
        out["ml"] = self._ml_advisory(daily_prior_rvs, now, rv_morning, cfg)
        return out

    @staticmethod
    def _ml_advisory(daily: list[float], now: datetime, rv_morning: float, cfg: dict):
        path = BACKEND / "app/analytics/option_sniffer_v2/v2_har_breach_weights_v1.json"
        try:
            raw = path.read_bytes()
        except OSError:
            return {"role": "ADVISORY_ONLY", "condor_calibrated": False,
                    "forecast_ann_pct": None, "status": "FROZEN_WEIGHTS_UNAVAILABLE"}
        digest = hashlib.sha256(raw).hexdigest()
        result = {"role": "ADVISORY_ONLY", "condor_calibrated": False, "weights_sha256": digest,
                  "source": "Existing frozen HAR volatility model", "forecast_ann_pct": None}
        if digest != cfg["har_weights_sha256"]:
            return {**result, "status": "WEIGHT_HASH_MISMATCH"}
        weights = json.loads(raw)
        cutoff = weights.get("frozen_train_cutoff_excl", "9999-12-31")
        if now.date().isoformat() < cutoff:
            return {**result, "status": "MODEL_NOT_POINT_IN_TIME"}
        if len(daily) < 20:
            return {**result, "status": "INSUFFICIENT_COMPLETE_PRIOR_SESSIONS", "prior_sessions": len(daily)}
        beta = weights["har_vrp_beta"]
        forecast = max(4.0, beta[0] + beta[1] * rv_morning + beta[2] * daily[-1] + beta[3] * sum(daily[-5:]) / 5 + beta[4] * sum(daily[-20:]) / 20)
        return {**result, "status": "AVAILABLE_NOT_CONDOR_CALIBRATED", "forecast_ann_pct": round(forecast, 4),
                "prior_sessions": len(daily), "training_cutoff_exclusive": cutoff}
