"""
Option Sniffer: Isolated Real-L5 Causal Shadow ML Scorer & Trainer

Hard Invariants:
  - Pure stdlib Python (zero numpy/sklearn/torch dependency, zero OpenMP conflict).
  - Strictly SHADOW_TELEMETRY_ONLY: logs calibrated predictions to `option_sniffer_predictions`
    without altering signal gating, execution thresholds, or existing champion artifacts.
  - Trains exclusively on real observed L5 option chain history (`option_sniffer_advance_s205_l5_chain_1m`
    + `continuous_index_ohlcv` + `option_sniffer_advance_s205_l5_snapshots`) via canonical Upstox
    option accounting (`options_accounting.py`).
  - Zero lookahead leakage:
      * Causal point-in-time indicators only (`bar_close <= decision_ts`).
      * Chronological double-embargoed split: non-overlapping `session_date` AND non-overlapping
        contract `expiry` lifecycles across Train / Validation (Platt) / Holdout.
      * Scaler (`mean`/`std`) and Logistic weights fitted strictly on Train; Platt calibration
        fitted strictly on Validation; frozen evaluation on Holdout.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.analytics.common.options_accounting import OptionLeg, compute_package_accounting

logger = logging.getLogger(__name__)

_IST_TZ = timezone(timedelta(hours=5, minutes=30))


def _to_ist_naive(dt: Optional[datetime] = None) -> datetime:
    if dt is None:
        return datetime.now(_IST_TZ).replace(tzinfo=None)
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(_IST_TZ).replace(tzinfo=None)

REAL_L5_MODEL_VERSION = "v2.0-real-l5-shadow-logreg"
REAL_L5_MODEL_ROLE = "SHADOW_TELEMETRY_ONLY"

REAL_L5_FEATURE_NAMES: Tuple[str, ...] = (
    "is_call",
    "ker20",
    "adx14",
    "atrr",
    "fut_vwap_dist_pts",
    "real_basis_pts",
    "l5_obi",
    "spread_pct",
    "iv",
    "abs_delta",
    "dte_days",
)

DEFAULT_MODEL_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "models", "option_sniffer")
)
DEFAULT_SHADOW_MODEL_PATH = os.path.join(DEFAULT_MODEL_DIR, "real_l5_shadow_model.json")


def compute_ker20_from_closes(closes: List[float], period: int = 20) -> Optional[float]:
    """
    Causal Kaufman Efficiency Ratio ER(20) evaluated strictly at the final completed close.
    Returns None (fail-closed) when fewer than `period + 1` closes exist or inputs are non-finite.
    Formula matches `s205_meta_model.compute_er_series_causal`.
    """
    if not closes or len(closes) < period + 1:
        return None
    window = closes[-(period + 1) :]
    if not all(isinstance(v, (int, float)) and math.isfinite(float(v)) and float(v) > 0.0 for v in window):
        return None
    net = abs(float(window[-1]) - float(window[0]))
    tot = 0.0
    for idx in range(1, len(window)):
        tot += abs(float(window[idx]) - float(window[idx - 1]))
    return round(net / tot, 6) if tot > 1e-9 else 0.0


def compute_adx_series_causal(
    highs: List[float],
    lows: List[float],
    closes: List[float],
    period: int = 14,
) -> List[float]:
    """Causal Wilder ADX(14) series matching `s205_meta_model.compute_adx_series_causal`."""
    n = len(closes)
    adx_out = [0.0] * n
    if n < 2 * period:
        return adx_out

    tr = [0.0] * n
    dmp = [0.0] * n
    dmm = [0.0] * n
    for i in range(1, n):
        h, l = float(highs[i]), float(lows[i])
        hp, lp, cp = float(highs[i - 1]), float(lows[i - 1]), float(closes[i - 1])
        tr[i] = max(h - l, abs(h - cp), abs(l - cp))
        up = h - hp
        dn = lp - l
        dmp[i] = up if (up > dn and up > 0) else 0.0
        dmm[i] = dn if (dn > up and dn > 0) else 0.0

    trs = sum(tr[1 : period + 1])
    ps = sum(dmp[1 : period + 1])
    ms = sum(dmm[1 : period + 1])
    p_di = (100.0 * ps / trs) if trs > 1e-9 else 0.0
    m_di = (100.0 * ms / trs) if trs > 1e-9 else 0.0
    dxs = [(100.0 * abs(p_di - m_di) / (p_di + m_di)) if (p_di + m_di) > 1e-9 else 0.0]

    adx_val = 0.0
    for i in range(period + 1, n):
        trs = trs - (trs / period) + tr[i]
        ps = ps - (ps / period) + dmp[i]
        ms = ms - (ms / period) + dmm[i]
        p_di = (100.0 * ps / trs) if trs > 1e-9 else 0.0
        m_di = (100.0 * ms / trs) if trs > 1e-9 else 0.0
        dx = (100.0 * abs(p_di - m_di) / (p_di + m_di)) if (p_di + m_di) > 1e-9 else 0.0
        dxs.append(dx)
        if len(dxs) == period:
            adx_val = sum(dxs) / period
            adx_out[i] = round(adx_val, 2)
        elif len(dxs) > period:
            adx_val = (adx_val * (period - 1) + dx) / period
            adx_out[i] = round(adx_val, 2)
    return adx_out


def compute_atrr_series_causal(
    highs: List[float],
    lows: List[float],
    closes: List[float],
    sp: int = 5,
    lp: int = 20,
) -> List[float]:
    """Causal ATR(5)/ATR(20) expansion ratio matching `s205_meta_model.compute_atrr_series_causal`."""
    n = len(closes)
    out = [1.0] * n
    if n <= lp:
        return out
    trs = [0.0] * n
    for i in range(1, n):
        trs[i] = max(
            float(highs[i]) - float(lows[i]),
            abs(float(highs[i]) - float(closes[i - 1])),
            abs(float(lows[i]) - float(closes[i - 1])),
        )
    for i in range(lp, n):
        as_ = sum(trs[i - sp + 1 : i + 1]) / sp
        al_ = sum(trs[i - lp + 1 : i + 1]) / lp
        out[i] = round(as_ / al_, 3) if al_ > 1e-9 else 1.0
    return out


def _sigmoid(z: float) -> float:
    if z >= 35.0:
        return 1.0 - 1e-15
    if z <= -35.0:
        return 1e-15
    return 1.0 / (1.0 + math.exp(-z))


def _fit_logistic_l2(
    X: List[List[float]],
    y: List[int],
    l2_reg: float = 1.0,
    lr: float = 0.08,
    epochs: int = 350,
) -> Tuple[List[float], float]:
    """Deterministic batch gradient descent L2-regularized logistic regression."""
    n = len(X)
    d = len(X[0]) if n > 0 else len(REAL_L5_FEATURE_NAMES)
    w = [0.0] * d
    b = 0.0
    if n == 0:
        return w, b

    pos_cnt = sum(y)
    if 0 < pos_cnt < n:
        p0 = max(0.01, min(0.99, pos_cnt / float(n)))
        b = math.log(p0 / (1.0 - p0))

    inv_n = 1.0 / float(n)
    for _ in range(epochs):
        grad_w = [l2_reg * inv_n * w[j] for j in range(d)]
        grad_b = 0.0
        for row, yi in zip(X, y):
            z = b + sum(w[j] * row[j] for j in range(d))
            err = _sigmoid(z) - float(yi)
            grad_b += err * inv_n
            for j in range(d):
                grad_w[j] += err * row[j] * inv_n
        b -= lr * grad_b
        for j in range(d):
            w[j] -= lr * grad_w[j]
    return w, b


def _fit_platt_calibrator(logits: List[float], y: List[int], epochs: int = 250) -> Tuple[float, float]:
    """Fits 1D Platt scaling sigmoid(a * logit + b) strictly on Validation logits."""
    n = len(logits)
    if n < 10 or sum(y) in (0, n):
        return 1.0, 0.0
    a, b = 1.0, 0.0
    lr = 0.05
    inv_n = 1.0 / float(n)
    for _ in range(epochs):
        ga = 0.01 * inv_n * (a - 1.0)
        gb = 0.0
        for lg, yi in zip(logits, y):
            err = _sigmoid(a * lg + b) - float(yi)
            ga += err * lg * inv_n
            gb += err * inv_n
        a = max(0.05, min(5.0, a - lr * ga))
        b -= lr * gb
    return a, b


def _compute_roc_auc(probs: List[float], y: List[int]) -> Optional[float]:
    """O(N log N) exact Mann-Whitney ROC-AUC with average ranks for ties."""
    n = len(probs)
    n_pos = sum(1 for yi in y if yi == 1)
    n_neg = n - n_pos
    if n_pos == 0 or n_neg == 0:
        return None
    paired = sorted(zip(probs, y), key=lambda t: t[0])
    rank_sum_pos = 0.0
    i = 0
    while i < n:
        j = i + 1
        while j < n and paired[j][0] == paired[i][0]:
            j += 1
        avg_rank = 0.5 * ((i + 1) + j)  # 1-based inclusive average rank
        for k in range(i, j):
            if paired[k][1] == 1:
                rank_sum_pos += avg_rank
        i = j
    u = rank_sum_pos - (n_pos * (n_pos + 1)) / 2.0
    return round(u / (n_pos * n_neg), 4)


def _compute_brier(probs: List[float], y: List[int]) -> Optional[float]:
    if not probs:
        return None
    return round(sum((p - yi) ** 2 for p, yi in zip(probs, y)) / len(probs), 5)


def extract_real_l5_feature_vector(features: Dict[str, Any]) -> Optional[List[float]]:
    """Extracts ordered float vector strictly fail-closed on missing/non-finite required fields."""
    vec: List[float] = []
    for name in REAL_L5_FEATURE_NAMES:
        val = features.get(name)
        if val is None:
            return None
        try:
            fv = float(val)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fv):
            return None
        vec.append(fv)
    return vec


def build_causal_shadow_features(
    *,
    option_type: str,
    ker20: Optional[float],
    adx14: Optional[float],
    atrr: Optional[float],
    fut_ltp: Optional[float],
    fut_atp_vwap: Optional[float],
    spot_ltp: Optional[float],
    l5_obi: Optional[float],
    spread_pct: Optional[float],
    iv: Optional[float],
    delta: Optional[float],
    expiry: Optional[str],
    now_dt: datetime,
) -> Optional[Dict[str, float]]:
    """Builds point-in-time feature dictionary using only strictly observed inputs (fail-closed)."""
    if any(v is None for v in (ker20, adx14, atrr, spot_ltp, l5_obi, spread_pct, iv, delta)):
        return None
    try:
        spot_v = float(spot_ltp)
        if spot_v <= 0.0:
            return None
        opt_u = str(option_type or "").upper().strip()
        if opt_u not in ("CE", "PE"):
            return None

        # Futures VWAP distance & real basis: allow 0.0 fallback only when futures is unavailable,
        # OR fail closed cleanly if futures is non-finite.
        if fut_ltp is not None and float(fut_ltp) > 0.0:
            fut_v = float(fut_ltp)
            real_basis = fut_v - spot_v
            if fut_atp_vwap is not None and float(fut_atp_vwap) > 0.0:
                fut_vwap_dist = fut_v - float(fut_atp_vwap)
            else:
                fut_vwap_dist = 0.0
        else:
            fut_vwap_dist = 0.0
            real_basis = 0.0

        iv_val = float(iv)
        if 0.0 < iv_val < 1.5:
            iv_val *= 100.0

        dte_days = 1.0
        if expiry:
            try:
                exp_d = datetime.strptime(str(expiry)[:10], "%Y-%m-%d").date()
                dte_days = float(max(0, (exp_d - now_dt.date()).days))
            except Exception:
                dte_days = 1.0

        feats = {
            "is_call": 1.0 if opt_u == "CE" else 0.0,
            "ker20": float(ker20),
            "adx14": float(adx14),
            "atrr": float(atrr),
            "fut_vwap_dist_pts": round(fut_vwap_dist, 4),
            "real_basis_pts": round(real_basis, 4),
            "l5_obi": float(l5_obi),
            "spread_pct": float(spread_pct),
            "iv": round(iv_val, 4),
            "abs_delta": abs(float(delta)),
            "dte_days": dte_days,
        }
        for v in feats.values():
            if not math.isfinite(v):
                return None
        return feats
    except (TypeError, ValueError):
        return None


def _load_real_l5_dataset(
    db_path: str,
    horizon_bars: int = 15,
    max_quote_age_ms: int = 5000,
) -> List[Dict[str, Any]]:
    """
    Loads strictly causal real-L5 training samples via read-only SQLite connection (`query_only=ON`)
    labeled with canonical Upstox option accounting (`compute_package_accounting`).
    """
    abs_db = os.path.abspath(db_path)
    if not os.path.exists(abs_db):
        raise FileNotFoundError(f"Database not found: {abs_db}")

    conn = sqlite3.connect(f"file:{abs_db}?mode=ro", uri=True, timeout=5.0)
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    try:
        # 1. Load NIFTY 1m index bars per session and compute causal ER(20), ADX(14), ATRR strictly <= bar_ts
        bar_rows = conn.execute(
            """
            SELECT timestamp, open, high, low, close
            FROM continuous_index_ohlcv
            WHERE ticker = 'NIFTY'
              AND (is_complete IS NULL OR is_complete = 1)
              AND (is_synthetic IS NULL OR is_synthetic = 0)
              AND (is_gap IS NULL OR is_gap = 0)
            ORDER BY timestamp ASC
            """
        ).fetchall()
        bars_by_day: Dict[str, List[Dict[str, Any]]] = {}
        for r in bar_rows:
            ts_s = str(r["timestamp"])[:19].replace("T", " ")
            bars_by_day.setdefault(ts_s[:10], []).append(
                {
                    "ts": ts_s,
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                }
            )

        ind_by_bar: Dict[str, Tuple[float, float, float]] = {}
        for sd, day_bars in bars_by_day.items():
            if len(day_bars) < 30:
                continue
            closes = [b["close"] for b in day_bars]
            highs = [b["high"] for b in day_bars]
            lows = [b["low"] for b in day_bars]
            adx_s = compute_adx_series_causal(highs, lows, closes)
            atrr_s = compute_atrr_series_causal(highs, lows, closes)
            for idx in range(29, len(day_bars)):
                ker = compute_ker20_from_closes(closes[: idx + 1], period=20)
                if ker is not None and adx_s[idx] > 0.0:
                    ind_by_bar[day_bars[idx]["ts"]] = (ker, float(adx_s[idx]), float(atrr_s[idx]))

        # 2. Load causal Futures ATP/VWAP snapshots keyed by bar_ts
        snap_by_bar: Dict[str, Tuple[float, float]] = {}
        has_snaps = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='option_sniffer_advance_s205_l5_snapshots'"
        ).fetchone()
        if has_snaps:
            for r in conn.execute(
                "SELECT bar_ts, fut_ltp, fut_atp_vwap FROM option_sniffer_advance_s205_l5_snapshots"
            ).fetchall():
                bt = str(r["bar_ts"])[:19].replace("T", " ")
                snap_by_bar[bt] = (float(r["fut_ltp"] or 0.0), float(r["fut_atp_vwap"] or 0.0))

        # 3. Load observed near-ATM L5 option quotes keyed by (session_date, instrument_key)
        chain_rows = conn.execute(
            """
            SELECT session_date, bar_ts, instrument_key, expiry, strike, option_type,
                   raw_bid, raw_ask, l5_bid_qty, l5_ask_qty, book_obi_l5, iv, delta,
                   spot_ltp, fut_ltp, l1_book_age_ms
            FROM option_sniffer_advance_s205_l5_chain_1m
            WHERE is_observed_l1_book = 1
              AND raw_bid > 0 AND raw_ask >= raw_bid
              AND l1_book_age_ms IS NOT NULL AND l1_book_age_ms >= 0 AND l1_book_age_ms <= ?
              AND ABS(delta) BETWEEN 0.25 AND 0.70
            ORDER BY session_date ASC, instrument_key ASC, bar_ts ASC
            """,
            (max_quote_age_ms,),
        ).fetchall()
    finally:
        conn.close()

    by_contract_day: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = {}
    for r in chain_rows:
        bt = str(r["bar_ts"])[:19].replace("T", " ")
        by_contract_day.setdefault((str(r["session_date"]), str(r["instrument_key"])), {})[bt] = dict(r)

    samples: List[Dict[str, Any]] = []
    for (sd, ikey), bar_map in sorted(by_contract_day.items()):
        for bt, row in sorted(bar_map.items()):
            hhmm = bt[11:16]
            if not ("09:45" <= hhmm <= "14:30"):
                continue
            ind = ind_by_bar.get(bt)
            if ind is None:
                continue
            try:
                entry_dt = datetime.strptime(bt, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            exit_bt = (entry_dt + timedelta(minutes=horizon_bars)).strftime("%Y-%m-%d %H:%M:%S")
            exit_row = bar_map.get(exit_bt)
            if exit_row is None:
                continue

            entry_ask = float(row["raw_ask"])
            entry_bid = float(row["raw_bid"])
            exit_bid = float(exit_row["raw_bid"])
            exit_ask = float(exit_row["raw_ask"])
            spot_px = float(row["spot_ltp"] or 0.0)
            if entry_ask <= 0.0 or exit_bid <= 0.0 or spot_px <= 0.0:
                continue

            spread_pct = ((entry_ask - entry_bid) / entry_ask) * 100.0
            if spread_pct > 4.0:
                continue

            snap = snap_by_bar.get(bt)
            fut_ltp = float(row["fut_ltp"] or 0.0) or (snap[0] if snap else 0.0)
            fut_vwap = snap[1] if snap else 0.0

            feats = build_causal_shadow_features(
                option_type=str(row["option_type"]),
                ker20=ind[0],
                adx14=ind[1],
                atrr=ind[2],
                fut_ltp=fut_ltp if fut_ltp > 0 else None,
                fut_atp_vwap=fut_vwap if fut_vwap > 0 else None,
                spot_ltp=spot_px,
                l5_obi=float(row["book_obi_l5"] or 0.0),
                spread_pct=round(spread_pct, 4),
                iv=float(row["iv"] or 0.0),
                delta=float(row["delta"] or 0.0),
                expiry=str(row["expiry"]),
                now_dt=entry_dt,
            )
            if feats is None or feats["iv"] <= 0.0:
                continue
            vec = extract_real_l5_feature_vector(feats)
            if vec is None:
                continue

            acc = compute_package_accounting(
                legs=[
                    OptionLeg(
                        option_type=str(row["option_type"]),
                        strike=float(row["strike"]),
                        qty=65,
                        entry_price=entry_ask,
                        exit_price=exit_bid,
                    )
                ],
                trade_date=sd,
                reference_spot=spot_px,
            )
            net_pnl = float(acc["net_pnl"])
            samples.append(
                {
                    "session_date": sd,
                    "expiry": str(row["expiry"])[:10],
                    "bar_ts": bt,
                    "instrument_key": ikey,
                    "vec": vec,
                    "net_pnl": net_pnl,
                    "y": 1 if net_pnl > 0.0 else 0,
                }
            )
    return samples


def split_chronological_expiry_embargo(
    samples: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """
    Assigns observations into strictly chronological, non-overlapping Train / Val / Holdout
    splits with zero contract-expiry overlap across boundaries.
    """
    expiries = sorted({s["expiry"] for s in samples if s.get("expiry")})
    if len(expiries) >= 3:
        k = len(expiries)
        n_train = max(1, (k * 3) // 5)
        n_val = max(1, (k - n_train) // 2)
        if n_train + n_val >= k:
            n_train = max(1, k - 2)
            n_val = 1
        train_end_exp = expiries[n_train - 1]
        val_end_exp = expiries[n_train + n_val - 1]

        train_s = [s for s in samples if s["session_date"] <= train_end_exp and s["expiry"] <= train_end_exp]
        val_s = [
            s
            for s in samples
            if s["session_date"] > train_end_exp
            and s["session_date"] <= val_end_exp
            and s["expiry"] > train_end_exp
            and s["expiry"] <= val_end_exp
        ]
        hold_s = [
            s
            for s in samples
            if s["session_date"] > val_end_exp and s["expiry"] > val_end_exp
        ]
        meta = {
            "scheme": "DOUBLE_EMBARGO_EXPIRY_AND_SESSION_DATE",
            "train_end_expiry": train_end_exp,
            "val_end_expiry": val_end_exp,
            "expiries": expiries,
        }
        if train_s and val_s and hold_s:
            return train_s, val_s, hold_s, meta

    # Fallback when fewer than 3 expiries exist (e.g. minimal unit test): split strictly by session_date
    dates = sorted({s["session_date"] for s in samples})
    if len(dates) < 3:
        raise ValueError(f"Need at least 3 distinct session dates for chronological split, got {len(dates)}")
    t_idx = max(1, (len(dates) * 3) // 5)
    v_idx = max(t_idx + 1, t_idx + max(1, (len(dates) - t_idx) // 2))
    if v_idx >= len(dates):
        v_idx = len(dates) - 1
        t_idx = max(1, v_idx - 1)
    train_dates = set(dates[:t_idx])
    val_dates = set(dates[t_idx:v_idx])
    hold_dates = set(dates[v_idx:])
    return (
        [s for s in samples if s["session_date"] in train_dates],
        [s for s in samples if s["session_date"] in val_dates],
        [s for s in samples if s["session_date"] in hold_dates],
        {"scheme": "CHRONOLOGICAL_DATE_SPLIT", "dates": dates},
    )


def train_real_l5_shadow_model(
    db_path: Optional[str] = None,
    artifact_path: Optional[str] = None,
    horizon_bars: int = 15,
) -> Dict[str, Any]:
    """
    Trains the real-L5 L2 Logistic + Platt shadow model with strict Train/Val/Holdout hygiene
    and writes the JSON artifact to `artifact_path`.
    """
    if db_path is None:
        from app.data.database import DB_PATH
        db_path = DB_PATH
    out_path = os.path.abspath(artifact_path or DEFAULT_SHADOW_MODEL_PATH)

    samples = _load_real_l5_dataset(db_path, horizon_bars=horizon_bars)
    if len(samples) < 30:
        raise ValueError(f"Insufficient observed real-L5 samples for training: {len(samples)}")

    train_s, val_s, hold_s, split_meta = split_chronological_expiry_embargo(samples)
    if not train_s or not val_s or not hold_s:
        raise ValueError(
            f"Empty chronological split (train={len(train_s)}, val={len(val_s)}, holdout={len(hold_s)})"
        )

    # Fit scaler strictly on Train
    d = len(REAL_L5_FEATURE_NAMES)
    n_tr = len(train_s)
    means = [sum(s["vec"][j] for s in train_s) / n_tr for j in range(d)]
    stds = []
    for j in range(d):
        var = sum((s["vec"][j] - means[j]) ** 2 for s in train_s) / max(1, n_tr)
        stds.append(math.sqrt(var) if var > 1e-12 else 1.0)

    def _transform(rows: List[Dict[str, Any]]) -> List[List[float]]:
        return [[(r["vec"][j] - means[j]) / stds[j] for j in range(d)] for r in rows]

    X_tr = _transform(train_s)
    y_tr = [s["y"] for s in train_s]
    X_va = _transform(val_s)
    y_va = [s["y"] for s in val_s]
    X_ho = _transform(hold_s)
    y_ho = [s["y"] for s in hold_s]

    weights, bias = _fit_logistic_l2(X_tr, y_tr, l2_reg=2.0, lr=0.08, epochs=350)

    def _logits(X: List[List[float]]) -> List[float]:
        return [bias + sum(weights[j] * r[j] for j in range(d)) for r in X]

    val_logits = _logits(X_va)
    platt_a, platt_b = _fit_platt_calibrator(val_logits, y_va)

    hold_logits = _logits(X_ho)
    hold_probs = [max(0.01, min(0.99, _sigmoid(platt_a * lg + platt_b))) for lg in hold_logits]
    oos_auc = _compute_roc_auc(hold_probs, y_ho)
    oos_brier = _compute_brier(hold_probs, y_ho)

    # Expected net return benchmark from Train positive/negative averages (strictly Train-fitted)
    pos_nets = [s["net_pnl"] for s in train_s if s["y"] == 1]
    neg_nets = [s["net_pnl"] for s in train_s if s["y"] == 0]
    avg_win_inr = (sum(pos_nets) / len(pos_nets)) if pos_nets else 0.0
    avg_loss_inr = (sum(neg_nets) / len(neg_nets)) if neg_nets else 0.0

    payload_core = {
        "model_version": REAL_L5_MODEL_VERSION,
        "role": REAL_L5_MODEL_ROLE,
        "horizon_bars_1m": int(horizon_bars),
        "created_at": _to_ist_naive().isoformat(),
        "feature_names": list(REAL_L5_FEATURE_NAMES),
        "scaler_mean": [round(m, 6) for m in means],
        "scaler_std": [round(s, 6) for s in stds],
        "weights": [round(w, 6) for w in weights],
        "bias": round(bias, 6),
        "platt_a": round(platt_a, 6),
        "platt_b": round(platt_b, 6),
        "train_avg_win_inr": round(avg_win_inr, 2),
        "train_avg_loss_inr": round(avg_loss_inr, 2),
        "split_summary": {
            **split_meta,
            "n_total": len(samples),
            "n_train": len(train_s),
            "n_val": len(val_s),
            "n_holdout": len(hold_s),
            "train_win_rate": round(sum(y_tr) / len(y_tr), 4),
            "val_win_rate": round(sum(y_va) / len(y_va), 4),
            "holdout_win_rate": round(sum(y_ho) / len(y_ho), 4),
        },
        "oos_metrics": {
            "holdout_roc_auc": oos_auc,
            "holdout_brier_score": oos_brier,
            "holdout_base_rate": round(sum(y_ho) / len(y_ho), 4),
            "holdout_n": len(hold_s),
        },
    }
    raw_bytes = json.dumps(payload_core, sort_keys=True).encode("utf-8")
    payload_core["sha256"] = hashlib.sha256(raw_bytes).hexdigest()

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload_core, f, indent=2)
    return payload_core


class RealL5ShadowPredictor:
    """Thread-safe non-blocking shadow scorer loading `real_l5_shadow_model.json`."""

    def __init__(self, artifact_path: Optional[str] = None):
        self.artifact_path = os.path.abspath(artifact_path or DEFAULT_SHADOW_MODEL_PATH)
        self._lock = threading.Lock()
        self._artifact: Optional[Dict[str, Any]] = None
        self._load_attempted: bool = False

    def _ensure_loaded(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if self._load_attempted:
                return self._artifact
            self._load_attempted = True
            if not os.path.exists(self.artifact_path):
                return None
            try:
                with open(self.artifact_path, "r", encoding="utf-8") as f:
                    art = json.load(f)
                if list(art.get("feature_names") or []) != list(REAL_L5_FEATURE_NAMES):
                    logger.warning("[RealL5ShadowML] Artifact feature_names mismatch; failing closed.")
                    return None
                self._artifact = art
            except Exception as err:
                logger.warning(f"[RealL5ShadowML] Failed loading shadow artifact: {err}")
                self._artifact = None
            return self._artifact

    def score_candidate(self, features: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Scores a single causal candidate dict; returns None fail-closed on missing artifact/inputs."""
        art = self._ensure_loaded()
        if art is None:
            return None
        vec = extract_real_l5_feature_vector(features)
        if vec is None:
            return None
        try:
            means = art["scaler_mean"]
            stds = art["scaler_std"]
            weights = art["weights"]
            bias = float(art["bias"])
            pa = float(art["platt_a"])
            pb = float(art["platt_b"])
            z = bias + sum(float(weights[i]) * ((vec[i] - float(means[i])) / max(1e-9, float(stds[i]))) for i in range(len(vec)))
            raw_prob = max(0.01, min(0.99, _sigmoid(z)))
            cal_prob = max(0.01, min(0.99, _sigmoid(pa * z + pb)))
            avg_win = float(art.get("train_avg_win_inr") or 0.0)
            avg_loss = float(art.get("train_avg_loss_inr") or 0.0)
            exp_inr = round(cal_prob * avg_win + (1.0 - cal_prob) * avg_loss, 2)
            return {
                "raw_score": round(raw_prob, 4),
                "calibrated_prob": round(cal_prob, 4),
                "expected_net_return": exp_inr,
                "model_version": str(art.get("model_version") or REAL_L5_MODEL_VERSION),
                "role": REAL_L5_MODEL_ROLE,
                "artifact_sha256": str(art.get("sha256") or "")[:12],
            }
        except Exception as err:
            logger.debug(f"[RealL5ShadowML] Score note: {err}")
            return None

    def log_shadow_prediction(
        self,
        *,
        contract: Dict[str, Any],
        quote: Dict[str, Any],
        underlying_quote: Dict[str, Any],
        futures_quote: Optional[Dict[str, Any]],
        ker20: Optional[float],
        adx14: Optional[float],
        atrr: Optional[float],
        direction: str,
        now_dt: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        """Computes causal shadow prediction and persists to `option_sniffer_predictions`."""
        ts_dt = _to_ist_naive(now_dt)
        feats = build_causal_shadow_features(
            option_type=str(contract.get("option_type") or ""),
            ker20=ker20,
            adx14=adx14,
            atrr=atrr,
            fut_ltp=(futures_quote or {}).get("fut_ltp"),
            fut_atp_vwap=(futures_quote or {}).get("fut_atp_vwap"),
            spot_ltp=underlying_quote.get("spot_ltp"),
            l5_obi=quote.get("book_obi_l5"),
            spread_pct=quote.get("spread_pct"),
            iv=quote.get("iv"),
            delta=quote.get("delta"),
            expiry=contract.get("expiry"),
            now_dt=ts_dt,
        )
        if feats is None:
            return None
        pred = self.score_candidate(feats)
        if pred is None:
            return None

        from app.analytics.option_sniffer.option_db import OptionDB

        rec = {
            "prediction_id": f"shadow_l5_{uuid.uuid4().hex[:12]}",
            "timestamp": ts_dt.isoformat(),
            "instrument_key": contract.get("instrument_key") or quote.get("instrument_key") or "",
            "trading_symbol": contract.get("trading_symbol") or "",
            "underlying": str(contract.get("underlying") or "NIFTY").upper(),
            "strike": float(contract.get("strike") or 0.0),
            "option_type": str(contract.get("option_type") or "").upper(),
            "expiry": str(contract.get("expiry") or ""),
            "spot_price": float(underlying_quote.get("spot_ltp") or 0.0),
            "option_ltp": float(quote.get("ltp") or 0.0),
            "bid": float(quote.get("bid") or 0.0),
            "ask": float(quote.get("ask") or 0.0),
            "spread_pct": float(quote.get("spread_pct") or 0.0),
            "delta": float(quote.get("delta") or 0.0),
            "gamma": float(quote.get("gamma") or 0.0),
            "theta": float(quote.get("theta") or 0.0),
            "vega": float(quote.get("vega") or 0.0),
            "iv": float(feats["iv"]),
            "raw_score": pred["raw_score"],
            "calibrated_prob": pred["calibrated_prob"],
            "expected_net_return": pred["expected_net_return"],
            "direction": str(direction or "NO_TRADE"),
            "features": {**feats, "role": REAL_L5_MODEL_ROLE, "artifact_sha256": pred["artifact_sha256"]},
            "model_version": pred["model_version"],
        }
        OptionDB.log_prediction(rec)
        return rec


_SHADOW_LOCK = threading.Lock()
_SHADOW_INSTANCE: Optional[RealL5ShadowPredictor] = None


def get_real_l5_shadow_predictor(artifact_path: Optional[str] = None) -> RealL5ShadowPredictor:
    global _SHADOW_INSTANCE
    with _SHADOW_LOCK:
        if _SHADOW_INSTANCE is None or (
            artifact_path is not None
            and os.path.abspath(artifact_path) != _SHADOW_INSTANCE.artifact_path
        ):
            _SHADOW_INSTANCE = RealL5ShadowPredictor(artifact_path=artifact_path)
        return _SHADOW_INSTANCE


def reset_real_l5_shadow_predictor() -> None:
    global _SHADOW_INSTANCE
    with _SHADOW_LOCK:
        _SHADOW_INSTANCE = None
