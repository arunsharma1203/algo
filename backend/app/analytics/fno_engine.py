import json
import sqlite3
import time
import logging
import random
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Optional, List

try:
    from curl_cffi import requests as cffi_requests
    HAS_CURL_CFFI = True
except ImportError:
    import requests as cffi_requests
    HAS_CURL_CFFI = False

logger = logging.getLogger(__name__)

_FNO_CACHE = {
    'data': {},
    'timestamps': {},
    'timestamp': 0,
}
_FNO_CONTRACT_EXPIRY_CACHE: Dict[str, Any] = {}
_FNO_CACHE_TTL = 180  # 3 minutes fresh cache
_FNO_MAX_DELAYED_TTL = 900  # 15 minutes max delayed fallback; never masquerade as live


def _now_ist_naive() -> datetime:
    """Returns current IST wall-clock datetime (timezone-naive) safely on any host TZ."""
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).replace(tzinfo=None)


def normalize_ist_ts(val: Any) -> str:
    """Normalizes ISO/SQLite IST timestamp strings (`T`, TZ offsets, fractional secs) to `YYYY-MM-DD HH:MM:SS`."""
    if val is None:
        return ""
    s = str(val).strip()
    if not s:
        return ""
    # Strip trailing timezone offset or Z if present
    if "+" in s[10:]:
        s = s[: s.find("+", 10)]
    elif "Z" in s[10:]:
        s = s[: s.find("Z", 10)]
    s = s.replace("T", " ").split(".")[0].strip()
    if len(s) == 10:
        return f"{s} 00:00:00"
    if len(s) == 16:
        return f"{s}:00"
    if len(s) >= 19:
        cand = s[:19]
        try:
            datetime.strptime(cand, "%Y-%m-%d %H:%M:%S")
            return cand
        except ValueError:
            return ""
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ""


def is_fno_cache_row_fresh(
    fetched_at: Any,
    decision_ts: Any,
    max_age_seconds: int = 1800,
    freshness_state: Optional[str] = None,
) -> bool:
    """Validates canonical normalized dual timestamp bounds (`decision_ts - max_age <= fetched_at <= decision_ts`)."""
    if freshness_state is not None:
        st = str(freshness_state).strip().upper()
        if st in ("UNAVAILABLE", "STALE", "ERROR"):
            return False
    f_norm = normalize_ist_ts(fetched_at)
    d_norm = normalize_ist_ts(decision_ts)
    if not f_norm or not d_norm:
        return False
    try:
        f_dt = datetime.strptime(f_norm, "%Y-%m-%d %H:%M:%S")
        d_dt = datetime.strptime(d_norm, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    min_dt = d_dt - timedelta(seconds=max(0, int(max_age_seconds)))
    return min_dt <= f_dt <= d_dt

_UPSTOX_INDEX_KEY_MAP = {
    "NIFTY": "NSE_INDEX|Nifty 50",
    "BANKNIFTY": "NSE_INDEX|Nifty Bank",
    "FINNIFTY": "NSE_INDEX|Nifty Fin Service",
    "MIDCPNIFTY": "NSE_INDEX|NIFTY MID SELECT",
    "NIFTYNXT50": "NSE_INDEX|Nifty Next 50",
}

USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_3_1) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Safari/605.1.15"
]


def _persist_fno_cache_row(parsed: Dict[str, Any], source: str = "upstox") -> None:
    """Best-effort causal cache write to fno_option_chain_cache without interfering with tests."""
    try:
        from app.data.database import get_db_path, is_testing_environment
        if is_testing_environment():
            return
        db_p = get_db_path()
        conn = sqlite3.connect(db_p, timeout=8.0)
        try:
            tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fno_option_chain_cache'"
            ).fetchone()
            if not tbl:
                return
            now_str = _now_ist_naive().strftime("%Y-%m-%d %H:%M:%S")
            epoch_now = time.time()
            is_fresh = str(parsed.get("status") or "").lower() == "live" and parsed.get("pcr") is not None
            fresh_state = "FRESH" if is_fresh else "UNAVAILABLE"
            conn.execute(
                """
                INSERT OR REPLACE INTO fno_option_chain_cache (
                    symbol, spot_price, pcr, pcr_sentiment, bias, max_pain,
                    selected_expiry, expiry_dates, atm_strike, call_walls, put_walls,
                    buildup, fetched_at, epoch_fetched, freshness_state, source,
                    http_error, is_live_nse, raw_payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL)
                """,
                (
                    parsed.get("symbol"),
                    parsed.get("underlying_price"),
                    parsed.get("pcr"),
                    parsed.get("pcr_sentiment"),
                    parsed.get("bias"),
                    parsed.get("max_pain"),
                    parsed.get("selected_expiry"),
                    json.dumps(parsed.get("expiry_dates") or []),
                    parsed.get("atm_strike"),
                    json.dumps(parsed.get("call_walls") or []),
                    json.dumps(parsed.get("put_walls") or []),
                    parsed.get("buildup"),
                    now_str,
                    epoch_now,
                    fresh_state,
                    source,
                    1 if parsed.get("is_live_nse") else 0,
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


def _parse_upstox_option_chain(
    raw_items: List[Dict[str, Any]],
    clean_sym: str,
    all_expiries: List[str],
    selected_expiry: Optional[str],
) -> Optional[Dict[str, Any]]:
    if not raw_items:
        return None
    underlying_price = 0.0
    total_ce_oi = 0
    total_pe_oi = 0
    net_ce_oi_chg = 0
    net_pe_oi_chg = 0
    ce_strikes = []
    pe_strikes = []
    all_strikes = []
    strikes_dict: Dict[float, Dict[str, Any]] = {}
    atm_candidates = []

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        strike = float(item.get("strike_price") or 0.0)
        if strike <= 0.0:
            continue
        spot = float(item.get("underlying_spot_price") or 0.0)
        if spot > 0.0:
            underlying_price = spot
        all_strikes.append(strike)
        s_entry: Dict[str, Any] = {}

        ce = item.get("call_options") or {}
        if isinstance(ce, dict) and ce:
            md = ce.get("market_data") or {}
            gk = ce.get("option_greeks") or {}
            ce_oi = int(float(md.get("oi") or 0))
            ce_prev = int(float(md.get("prev_oi") or ce_oi))
            ce_chg = ce_oi - ce_prev
            ce_iv = float(gk.get("iv") or 0.0)
            total_ce_oi += ce_oi
            net_ce_oi_chg += ce_chg
            ce_strikes.append((strike, ce_oi, ce_chg))
            s_entry["CE"] = {
                "lastPrice": float(md.get("ltp") or 0.0),
                "bid": float(md.get("bid_price") or 0.0),
                "ask": float(md.get("ask_price") or 0.0),
                "oi": ce_oi,
                "iv": ce_iv,
                "identifier": ce.get("instrument_key"),
            }

        pe = item.get("put_options") or {}
        if isinstance(pe, dict) and pe:
            md = pe.get("market_data") or {}
            gk = pe.get("option_greeks") or {}
            pe_oi = int(float(md.get("oi") or 0))
            pe_prev = int(float(md.get("prev_oi") or pe_oi))
            pe_chg = pe_oi - pe_prev
            pe_iv = float(gk.get("iv") or 0.0)
            total_pe_oi += pe_oi
            net_pe_oi_chg += pe_chg
            pe_strikes.append((strike, pe_oi, pe_chg))
            s_entry["PE"] = {
                "lastPrice": float(md.get("ltp") or 0.0),
                "bid": float(md.get("bid_price") or 0.0),
                "ask": float(md.get("ask_price") or 0.0),
                "oi": pe_oi,
                "iv": pe_iv,
                "identifier": pe.get("instrument_key"),
            }

        if s_entry:
            strikes_dict[strike] = s_entry
            if underlying_price > 0.0:
                atm_candidates.append((abs(strike - underlying_price), strike, s_entry))

    if not strikes_dict:
        return None

    pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 1.0
    if pcr >= 1.25:
        pcr_sentiment = "STRONG BULLISH FLOOR (Heavy Put Writing)"
        bias = "BULLISH"
    elif pcr <= 0.80:
        pcr_sentiment = "BEARISH CEILING (Heavy Call Writing)"
        bias = "BEARISH"
    else:
        pcr_sentiment = "NEUTRAL / BALANCED"
        bias = "NEUTRAL"

    atm_strike = None
    atm_iv = None
    if atm_candidates:
        atm_candidates.sort(key=lambda x: x[0])
        atm_strike = atm_candidates[0][1]
        atm_entry = atm_candidates[0][2]
        ivs = [
            float(atm_entry[side]["iv"])
            for side in ("CE", "PE")
            if side in atm_entry and float(atm_entry[side].get("iv") or 0.0) > 0.0
        ]
        if ivs:
            atm_iv = round(sum(ivs) / len(ivs), 2)

    max_pain = compute_max_pain(ce_strikes, pe_strikes, all_strikes, underlying_price)
    ce_strikes.sort(key=lambda x: x[1], reverse=True)
    pe_strikes.sort(key=lambda x: x[1], reverse=True)
    call_walls = [{"strike": s[0], "oi": s[1], "oi_change": s[2]} for s in ce_strikes[:3]]
    put_walls = [{"strike": s[0], "oi": s[1], "oi_change": s[2]} for s in pe_strikes[:3]]

    # 4-way microstructure buildup signature from PE vs CE OI change asymmetry
    if net_pe_oi_chg > 0 and net_pe_oi_chg > net_ce_oi_chg * 1.15:
        buildup = "LONG BUILDUP"
    elif net_ce_oi_chg > 0 and net_ce_oi_chg > net_pe_oi_chg * 1.15:
        buildup = "SHORT BUILDUP"
    elif net_ce_oi_chg < 0 and net_pe_oi_chg >= 0:
        buildup = "SHORT COVERING"
    elif net_pe_oi_chg < 0 and net_ce_oi_chg >= 0:
        buildup = "LONG UNWINDING"
    else:
        buildup = "LONG BUILDUP" if bias == "BULLISH" else ("SHORT BUILDUP" if bias == "BEARISH" else "CONSOLIDATION")

    return {
        "symbol": clean_sym,
        "status": "live",
        "underlying_price": round(underlying_price, 2),
        "pcr": pcr,
        "pcr_sentiment": pcr_sentiment,
        "bias": bias,
        "max_pain": max_pain,
        "atm_strike": atm_strike,
        "atm_iv": atm_iv,
        "net_ce_oi_chg": net_ce_oi_chg,
        "net_pe_oi_chg": net_pe_oi_chg,
        "total_ce_oi": total_ce_oi,
        "total_pe_oi": total_pe_oi,
        "call_walls": call_walls,
        "put_walls": put_walls,
        "buildup": buildup,
        "expiry_dates": all_expiries[:8],
        "selected_expiry": selected_expiry,
        "strikes_data": strikes_dict,
        "source": "UPSTOX_OPTION_CHAIN",
        "is_live_nse": True,
    }


def _fetch_upstox_option_chain(clean_sym: str, expiry: Optional[str] = None) -> Optional[Dict[str, Any]]:
    try:
        from app.data.upstox_provider import (
            UPSTOX_BASE_URL,
            _GLOBAL_UPSTOX_LIMITER,
            get_instrument_key,
            get_upstox_token,
            upstox_request,
        )

        if _GLOBAL_UPSTOX_LIMITER.is_circuit_open():
            return None
        token = get_upstox_token()
        if not token or len(token) < 15:
            return None

        inst_key = _UPSTOX_INDEX_KEY_MAP.get(clean_sym)
        if not inst_key:
            inst_key = get_instrument_key(clean_sym)
        if not inst_key:
            return None

        headers = {"Accept": "application/json", "Authorization": f"Bearer {token.strip()}"}
        epoch_now = time.time()
        all_expiries: List[str] = []
        cached_exp = _FNO_CONTRACT_EXPIRY_CACHE.get(inst_key)
        if cached_exp and (epoch_now - cached_exp[1]) < 3600.0:
            all_expiries = list(cached_exp[0])
        else:
            res_exp = upstox_request(
                "GET",
                f"{UPSTOX_BASE_URL}/option/contract",
                headers=headers,
                params={"instrument_key": inst_key},
                timeout=5.0,
            )
            if res_exp.status_code == 200:
                contracts = res_exp.json().get("data") or []
                exp_set = sorted({
                    str(c.get("expiry"))[:10]
                    for c in contracts
                    if isinstance(c, dict) and c.get("expiry")
                })
                all_expiries = exp_set
                if all_expiries:
                    _FNO_CONTRACT_EXPIRY_CACHE[inst_key] = (all_expiries, epoch_now)

        target_expiry = expiry or (all_expiries[0] if all_expiries else None)
        if not target_expiry:
            return None

        res_chain = upstox_request(
            "GET",
            f"{UPSTOX_BASE_URL}/option/chain",
            headers=headers,
            params={"instrument_key": inst_key, "expiry_date": target_expiry},
            timeout=6.0,
        )
        if res_chain.status_code != 200:
            return None

        raw_items = res_chain.json().get("data") or []
        parsed = _parse_upstox_option_chain(raw_items, clean_sym, all_expiries, target_expiry)
        if parsed:
            _persist_fno_cache_row(parsed, source="upstox")
        return parsed
    except Exception as e:
        logger.debug(f"[FnOEngine] Upstox option chain probe note for {clean_sym}: {e}")
        return None

def _create_nse_session():
    """Initializes a browser-impersonating session for NSE India."""
    if HAS_CURL_CFFI:
        session = cffi_requests.Session(impersonate="chrome120")
    else:
        session = cffi_requests.Session()

    session.headers.update({
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return session

def fetch_nse_option_chain(symbol: str = "NIFTY", expiry: Optional[str] = None) -> Dict[str, Any]:
    """
    Fetches official live NSE India Option Chain using option-chain-v3 API.
    
    CRITICAL RULE:
    If NSE data is unreachable or fails, returns a clean 'unavailable' payload.
    NEVER fabricates mock PCR or fictitious Open Interest levels.
    """
    global _FNO_CACHE
    epoch_now = time.time()
    clean_sym = symbol.replace(".NS", "").replace(".BO", "").strip().upper()
    cache_key = f"{clean_sym}_{expiry or 'nearest'}"
    ts_map = _FNO_CACHE.setdefault('timestamps', {})
    if not _FNO_CACHE.get('data') or _FNO_CACHE.get('timestamp', 0) == 0:
        ts_map.clear()

    # 1. Check per-symbol TTL cache
    cached_payload = _FNO_CACHE['data'].get(cache_key)
    cached_ts = float(ts_map.get(cache_key, 0.0) or 0.0)
    if cached_payload and cached_ts > 0.0 and (epoch_now - cached_ts) < _FNO_CACHE_TTL:
        return dict(cached_payload)

    # 1b. Primary live source: Upstox authenticated /option/chain API
    upstox_parsed = _fetch_upstox_option_chain(clean_sym, expiry=expiry)
    if upstox_parsed:
        _FNO_CACHE['data'][cache_key] = upstox_parsed
        ts_map[cache_key] = epoch_now
        _FNO_CACHE['timestamp'] = epoch_now
        return upstox_parsed

    is_index = clean_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50")
    type_param = "Indices" if is_index else "Equity"

    headers = {
        "Referer": "https://www.nseindia.com/option-chain",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin"
    }

    try:
        session = _create_nse_session()

        # Warmup session with landing pages to establish valid Akamai/Cloudflare cookies
        session.get("https://www.nseindia.com", timeout=5.0)
        session.get("https://www.nseindia.com/option-chain", timeout=5.0)

        # 2. Fetch contract info to obtain available expiry dates
        info_url = f"https://www.nseindia.com/api/option-chain-contract-info?symbol={clean_sym}"
        info_res = session.get(info_url, headers=headers, timeout=5.0)

        expiry_dates = []
        if info_res.status_code == 200 and len(info_res.content) > 10:
            try:
                info_data = info_res.json()
                expiry_dates = info_data.get("expiryDates", [])
            except Exception:
                expiry_dates = []

        target_expiry = expiry
        if not target_expiry and expiry_dates:
            target_expiry = expiry_dates[0]

        # 3. Query option-chain-v3 API
        if target_expiry:
            url = f"https://www.nseindia.com/api/option-chain-v3?type={type_param}&symbol={clean_sym}&expiry={target_expiry}"
        else:
            url = f"https://www.nseindia.com/api/option-chain-v3?type={type_param}&symbol={clean_sym}"

        res = session.get(url, headers=headers, timeout=6.0)
        
        if res.status_code == 200 and len(res.content) > 50:
            raw_data = res.json()
            parsed = parse_option_chain_data(raw_data, clean_sym, expiry_dates, target_expiry)
            _FNO_CACHE['data'][cache_key] = parsed
            ts_map[cache_key] = epoch_now
            _FNO_CACHE['timestamp'] = epoch_now
            if str(parsed.get("status") or "").lower() == "live" and parsed.get("pcr") is not None:
                _persist_fno_cache_row(parsed, source="nse")
            return parsed

    except Exception as e:
        logger.warning(f"NSE Option Chain live fetch note for {clean_sym}: {e}")

    # Honest delayed fallback strictly bounded by `_FNO_MAX_DELAYED_TTL` (never masquerading as live)
    if cached_payload and cached_ts > 0.0 and (epoch_now - cached_ts) <= _FNO_MAX_DELAYED_TTL:
        delayed = dict(cached_payload)
        delayed["status"] = "delayed"
        delayed["freshness_state"] = "DELAYED"
        delayed["is_live_nse"] = False
        delayed["cache_age_sec"] = round(epoch_now - cached_ts, 1)
        return delayed

    # Evict stale in-memory entry beyond `_FNO_MAX_DELAYED_TTL` and fail closed
    _FNO_CACHE['data'].pop(cache_key, None)
    ts_map.pop(cache_key, None)

    # Clean fail-closed payload without fabricated values
    return {
        "symbol": clean_sym,
        "status": "unavailable",
        "freshness_state": "STALE" if cached_payload else "UNAVAILABLE",
        "underlying_price": None,
        "pcr": None,
        "pcr_sentiment": "Option Chain Offline / Unavailable",
        "bias": "NEUTRAL",
        "max_pain": None,
        "total_ce_oi": 0,
        "total_pe_oi": 0,
        "call_walls": [],
        "put_walls": [],
        "buildup": "UNAVAILABLE",
        "expiry_dates": [],
        "selected_expiry": None,
        "is_live_nse": False
    }

def parse_option_chain_data(
    raw_data: dict,
    symbol: str,
    expiry_dates: Optional[List[str]] = None,
    selected_expiry: Optional[str] = None
) -> Dict[str, Any]:
    records = raw_data.get('records', {})
    data_list = records.get('data', [])
    underlying_price = float(records.get('underlyingValue', 0.0))
    all_expiries = expiry_dates or records.get('expiryDates', [])

    total_ce_oi = 0
    total_pe_oi = 0
    ce_strikes = []
    pe_strikes = []
    all_strikes = []

    strikes_dict = {}
    for item in data_list:
        strike = item.get('strikePrice', 0)
        all_strikes.append(strike)
        s_entry = {}

        if 'CE' in item:
            ce = item['CE']
            ce_oi = ce.get('openInterest', 0)
            total_ce_oi += ce_oi
            ce_strikes.append((strike, ce_oi, ce.get('changeinOpenInterest', 0)))
            s_entry['CE'] = {
                'lastPrice': float(ce.get('lastPrice', 0.0) or 0.0),
                'bid': float(ce.get('bidprice', 0.0) or 0.0),
                'ask': float(ce.get('askPrice', 0.0) or 0.0),
                'oi': int(ce_oi or 0),
                'iv': float(ce.get('impliedVolatility', 0.0) or 0.0),
                'identifier': ce.get('identifier')
            }

        if 'PE' in item:
            pe = item['PE']
            pe_oi = pe.get('openInterest', 0)
            total_pe_oi += pe_oi
            pe_strikes.append((strike, pe_oi, pe.get('changeinOpenInterest', 0)))
            s_entry['PE'] = {
                'lastPrice': float(pe.get('lastPrice', 0.0) or 0.0),
                'bid': float(pe.get('bidprice', 0.0) or 0.0),
                'ask': float(pe.get('askPrice', 0.0) or 0.0),
                'oi': int(pe_oi or 0),
                'iv': float(pe.get('impliedVolatility', 0.0) or 0.0),
                'identifier': pe.get('identifier')
            }

        if s_entry:
            strikes_dict[strike] = s_entry

    # 1. Put-Call Ratio
    pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 1.0
    if pcr >= 1.25:
        pcr_sentiment = "STRONG BULLISH FLOOR (Heavy Put Writing)"
        bias = "BULLISH"
    elif pcr <= 0.80:
        pcr_sentiment = "BEARISH CEILING (Heavy Call Writing)"
        bias = "BEARISH"
    else:
        pcr_sentiment = "NEUTRAL / BALANCED"
        bias = "NEUTRAL"

    # 2. Max Pain Strike
    max_pain = compute_max_pain(ce_strikes, pe_strikes, all_strikes, underlying_price)

    # 3. Top 3 OI Walls
    ce_strikes.sort(key=lambda x: x[1], reverse=True)
    pe_strikes.sort(key=lambda x: x[1], reverse=True)

    call_walls = [{"strike": s[0], "oi": s[1], "oi_change": s[2]} for s in ce_strikes[:3]]
    put_walls = [{"strike": s[0], "oi": s[1], "oi_change": s[2]} for s in pe_strikes[:3]]

    # 4. Buildup Classification
    buildup = "LONG BUILDUP" if bias == "BULLISH" else ("SHORT BUILDUP" if bias == "BEARISH" else "CONSOLIDATION")

    return {
        "symbol": symbol,
        "status": "live",
        "underlying_price": round(underlying_price, 2),
        "pcr": pcr,
        "pcr_sentiment": pcr_sentiment,
        "bias": bias,
        "max_pain": max_pain,
        "total_ce_oi": total_ce_oi,
        "total_pe_oi": total_pe_oi,
        "call_walls": call_walls,
        "put_walls": put_walls,
        "buildup": buildup,
        "expiry_dates": all_expiries[:8],
        "selected_expiry": selected_expiry,
        "strikes_data": strikes_dict,
        "is_live_nse": True
    }

def compute_max_pain(ce_data, pe_data, strikes, underlying) -> float:
    if not strikes:
        return underlying

    unique_strikes = sorted(list(set(strikes)))
    ce_dict = {s[0]: s[1] for s in ce_data}
    pe_dict = {s[0]: s[1] for s in pe_data}

    min_loss = float('inf')
    max_pain_strike = unique_strikes[len(unique_strikes)//2] if unique_strikes else underlying

    for S in unique_strikes:
        total_buyer_payout = 0
        for K, oi in ce_dict.items():
            if S > K:
                total_buyer_payout += oi * (S - K)
        for K, oi in pe_dict.items():
            if S < K:
                total_buyer_payout += oi * (K - S)

        if total_buyer_payout < min_loss:
            min_loss = total_buyer_payout
            max_pain_strike = S

    return float(max_pain_strike)
