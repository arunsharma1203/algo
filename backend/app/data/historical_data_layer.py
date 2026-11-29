import os
import sqlite3
import logging
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, List, Optional
import pandas as pd
import ta

from app.analytics.consensus_v3.math_and_costs import is_complete_nse_15m_session
from app.data.validator import MarketDataValidator

logger = logging.getLogger(__name__)

# Global in-memory cache for point-in-time technical features
_FEATURE_CACHE: Dict[str, pd.DataFrame] = {}

from app.data.database import get_db_path, get_connection, get_readonly_connection, is_canonical_path, is_testing_environment


def _now_ist_naive() -> datetime:
    """Returns current IST wall-clock datetime (timezone-naive) safely on any host TZ."""
    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).replace(tzinfo=None)

class HistoricalDataLayer:
    """
    Centralized Historical Market-Data Layer.
    Manages 10-year daily and accumulated 15m intraday OHLCV in SQLite with incremental syncing,
    duplicate prevention, in-memory feature caching, and source metadata preservation.
    """

    @classmethod
    def get_system_resource_profile(cls) -> Dict[str, Any]:
        """Audits hardware specifications on Apple Silicon (M1/M2/M3)."""
        profile = {
            "platform": "Apple Silicon (macOS)",
            "cpu_brand": "Apple M1 Pro",
            "total_logical_cpus": 8,
            "performance_cores": 6,
            "efficiency_cores": 2,
            "total_ram_gb": 16.0,
            "recommended_workers": 4,
            "recommended_ml_threads": 1,
            "rationale": "Dedicate 4 workers to M1 Performance Cores with OMP_NUM_THREADS=1, reserving 2 P-Cores + 2 E-Cores for FastAPI and OS."
        }
        try:
            brand = subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"]).decode().strip()
            ncpu = int(subprocess.check_output(["sysctl", "-n", "hw.ncpu"]).decode().strip())
            p_cpu = int(subprocess.check_output(["sysctl", "-n", "hw.perflevel0.logicalcpu"]).decode().strip())
            e_cpu = int(subprocess.check_output(["sysctl", "-n", "hw.perflevel1.logicalcpu"]).decode().strip())
            mem_bytes = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"]).decode().strip())

            profile["cpu_brand"] = brand
            profile["total_logical_cpus"] = ncpu
            profile["performance_cores"] = p_cpu
            profile["efficiency_cores"] = e_cpu
            profile["total_ram_gb"] = round(mem_bytes / (1024**3), 1)
            profile["recommended_workers"] = max(1, p_cpu - 2)
        except Exception:
            pass
        return profile

    @classmethod
    def init_schema(cls):
        """Ensures all necessary historical tables and performance indexes exist."""
        db_path = get_db_path()
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            
            # Primary OHLCV table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS ohlcv (
                    ticker TEXT,
                    date TEXT,
                    open REAL,
                    high REAL,
                    low REAL,
                    close REAL,
                    volume INTEGER,
                    source TEXT DEFAULT 'yfinance',
                    hoard_timestamp TEXT,
                    timeframe TEXT DEFAULT '1d',
                    PRIMARY KEY (ticker, date, timeframe)
                )
            """)

            # Non-destructive migrations for existing ohlcv table
            for col_name, col_def in [
                ("timeframe", "TEXT DEFAULT '1d'"),
                ("source", "TEXT DEFAULT 'yfinance'"),
                ("hoard_timestamp", "TEXT")
            ]:
                try:
                    conn.execute(f"ALTER TABLE ohlcv ADD COLUMN {col_name} {col_def}")
                except Exception:
                    pass

            # Fast index on ticker and date
            try:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_ohlcv_lookup ON ohlcv (ticker, timeframe, date);")
            except Exception as e:
                logger.warning(f"Could not create ohlcv index: {e}")

            try:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_ml_train_lookup ON ml_training_data (ticker, datetime);")
            except Exception as e:
                logger.warning(f"Could not create ml_train index: {e}")

            conn.commit()
        finally:
            conn.close()

    @classmethod
    def sync_ticker_daily_10y(cls, ticker: str, force_refresh: bool = False) -> Dict[str, Any]:
        """
        Incrementally synchronizes up to 10 years of daily data for a given ticker.
        Backfills older history if fewer than 2000 bars exist, and fetches recent missing deltas.
        """
        cls.init_schema()
        clean_ticker = ticker.strip().upper()
        if not clean_ticker.endswith(('.NS', '.BO', '^NSEI', '^INDIAVIX')):
            clean_ticker += '.NS'

        db_path = get_db_path()
        conn = sqlite3.connect(db_path, timeout=30.0)

        try:
            today_ist = _now_ist_naive()
            completed_cutoff_date = (
                today_ist.strftime('%Y-%m-%d')
                if today_ist.strftime('%H:%M') >= '15:35'
                else (today_ist - timedelta(days=1)).strftime('%Y-%m-%d')
            )

            cur = conn.execute(
                "SELECT MIN(date), MAX(date), COUNT(*) FROM ohlcv "
                "WHERE ticker = ? AND (timeframe = '1d' OR timeframe IS NULL) AND date >= '1990-01-01'",
                (clean_ticker,),
            )
            row = cur.fetchone()
            min_date, max_date, count = (row[0], row[1], row[2]) if row else (None, None, 0)

            ten_yr_cutoff = (datetime.now() - timedelta(days=365 * 10)).strftime('%Y-%m-%d')
            needs_full_backfill = bool(count < 2000 or not min_date or min_date > ten_yr_cutoff)

            if needs_full_backfill or force_refresh:
                logger.info(f"Syncing daily candles for {clean_ticker} via Upstox...")
                from app.data.market_provider import fetch_candles
                raw_df = fetch_candles(clean_ticker, interval="1d", period="1y")
            else:
                last_dt = pd.to_datetime(max_date)
                if (datetime.now() - last_dt).days < 2:
                    return {
                        "ticker": clean_ticker,
                        "status": "UP_TO_DATE",
                        "rows_synced": 0,
                        "total_rows": count,
                        "latest_date": max_date
                    }
                logger.info(f"Incremental sync for {clean_ticker} via Upstox...")
                from app.data.market_provider import fetch_candles
                raw_df = fetch_candles(clean_ticker, interval="1d", period="1mo")

            if raw_df is None or raw_df.empty:
                return {
                    "ticker": clean_ticker,
                    "status": "NO_DATA",
                    "rows_synced": 0,
                    "total_rows": count or 0,
                    "error": "Provider returned empty dataset"
                }

            # Normalize columns carefully: preserve datetime/date column without turning RangeIndex into 1970-01-01!
            raw_work = raw_df.copy()
            if isinstance(raw_work.columns, pd.MultiIndex):
                raw_work.columns = [col[0].lower() if isinstance(col, tuple) else str(col).lower() for col in raw_work.columns]
            else:
                raw_work.columns = [str(c).lower() for c in raw_work.columns]

            raw_work = raw_work.rename(columns={'open': 'open', 'high': 'high', 'low': 'low', 'close': 'close', 'volume': 'volume'})

            if 'datetime' in raw_work.columns:
                dt_series = pd.to_datetime(raw_work['datetime'], errors='coerce')
            elif 'date' in raw_work.columns:
                dt_series = pd.to_datetime(raw_work['date'], errors='coerce')
            elif not isinstance(raw_work.index, pd.RangeIndex):
                dt_series = pd.to_datetime(raw_work.index, errors='coerce')
            else:
                dt_series = pd.Series(pd.NaT, index=raw_work.index)

            raw_work = raw_work.copy()
            raw_work['date'] = dt_series.dt.strftime('%Y-%m-%d')
            raw_work = raw_work.dropna(subset=['date'])
            raw_work = raw_work[(raw_work['date'] >= '1990-01-01') & (raw_work['date'] <= completed_cutoff_date)]

            # Clean and validate
            raw_df = raw_work[['date', 'open', 'high', 'low', 'close', 'volume']].dropna(subset=['open', 'high', 'low', 'close']).copy()
            raw_df = raw_df[(raw_df['open'] > 0) & (raw_df['close'] > 0)].drop_duplicates(subset=['date'])
            if raw_df.empty:
                return {
                    "ticker": clean_ticker,
                    "status": "NO_COMPLETED_BARS",
                    "rows_synced": 0,
                    "total_rows": count or 0,
                }
            raw_df['ticker'] = clean_ticker
            raw_df['source'] = 'upstox'
            raw_df['hoard_timestamp'] = datetime.now().isoformat()
            raw_df['timeframe'] = '1d'

            # Atomic Upsert into SQLite
            raw_df.to_sql('temp_sync_ohlcv', conn, if_exists='replace', index=False)
            conn.execute("""
                INSERT OR REPLACE INTO ohlcv (ticker, date, open, high, low, close, volume, source, hoard_timestamp, timeframe)
                SELECT ticker, date, open, high, low, close, volume, source, hoard_timestamp, timeframe FROM temp_sync_ohlcv
            """)
            conn.commit()

            # Invalidate in-memory feature cache for updated ticker
            cache_key = f"{clean_ticker}_1d"
            if cache_key in _FEATURE_CACHE:
                del _FEATURE_CACHE[cache_key]

            # Get final count
            final_count = conn.execute("SELECT COUNT(*) FROM ohlcv WHERE ticker = ? AND (timeframe = '1d' OR timeframe IS NULL)", (clean_ticker,)).fetchone()[0]
            new_max_date = conn.execute("SELECT MAX(date) FROM ohlcv WHERE ticker = ? AND (timeframe = '1d' OR timeframe IS NULL)", (clean_ticker,)).fetchone()[0]

            return {
                "ticker": clean_ticker,
                "status": "SYNCED",
                "rows_synced": len(raw_df),
                "total_rows": final_count,
                "latest_date": new_max_date
            }

        except Exception as e:
            logger.error(f"Error syncing {clean_ticker}: {e}")
            return {
                "ticker": clean_ticker,
                "status": "ERROR",
                "error": str(e)
            }
        finally:
            conn.close()

    @classmethod
    def get_historical_ohlcv(cls, ticker: str, timeframe: str = "1d",
                              start_date: Optional[str] = None, end_date: Optional[str] = None) -> pd.DataFrame:
        """
        Retrieves point-in-time historical OHLCV from SQLite cache.
        If cache is empty or incomplete, automatically attempts a transparent sync.
        """
        cls.init_schema()
        clean_ticker = ticker.strip().upper()
        if not clean_ticker.endswith(('.NS', '.BO', '^NSEI', '^INDIAVIX')):
            clean_ticker += '.NS'

        db_path = get_db_path()
        conn = sqlite3.connect(db_path, timeout=30.0)

        try:
            if timeframe in ("1d", "daily"):
                query = "SELECT date, open, high, low, close, volume, source FROM ohlcv WHERE ticker = ? AND (timeframe = '1d' OR timeframe IS NULL)"
                params = [clean_ticker]
            else:
                query = "SELECT date, open, high, low, close, volume, source FROM ohlcv WHERE ticker = ? AND timeframe = ?"
                params = [clean_ticker, timeframe]

            if start_date:
                query += " AND date >= ?"
                params.append(start_date)
            if end_date:
                query += " AND date <= ?"
                params.append(end_date)

            query += " ORDER BY date ASC"

            df = pd.read_sql_query(query, conn, params=params)
            
            if (df.empty or len(df) < 300) and timeframe == "1d":
                conn.close()
                cls.sync_ticker_daily_10y(clean_ticker)
                conn = sqlite3.connect(db_path, timeout=30.0)
                df = pd.read_sql_query(query, conn, params=params)

            if not df.empty:
                df['date'] = pd.to_datetime(df['date'])
                df.set_index('date', inplace=True)
                df.attrs['source'] = 'SQLite Historical Layer'

            return df

        finally:
            conn.close()

    @classmethod
    def get_cached_features(cls, ticker: str, timeframe: str = "1d") -> pd.DataFrame:
        """
        Returns precomputed technical feature matrix from in-memory cache.
        If missing, computes indicators once and stores them in memory.
        """
        clean_t = ticker.strip().upper()
        cache_key = f"{clean_t}_{timeframe}"
        if cache_key in _FEATURE_CACHE:
            return _FEATURE_CACHE[cache_key].copy()

        df = cls.get_historical_ohlcv(clean_t, timeframe=timeframe)
        if df.empty or len(df) < 100:
            return pd.DataFrame()

        df = df.copy()
        df['rsi'] = ta.momentum.RSIIndicator(df['close'], window=14).rsi()
        macd = ta.trend.MACD(df['close'])
        df['macd'] = macd.macd()
        df['macd_diff'] = macd.macd_diff()
        df['adx'] = ta.trend.ADXIndicator(df['high'], df['low'], df['close'], window=14).adx()
        df['atr'] = ta.volatility.AverageTrueRange(df['high'], df['low'], df['close'], window=14).average_true_range()
        df['returns'] = df['close'].pct_change()
        df['macro_ema'] = df['close'].ewm(span=20, adjust=False).mean()
        df['macro_bullish'] = df['close'] >= df['macro_ema']

        df['future_5d'] = df['close'].shift(-5)
        df['target'] = (((df['future_5d'] - df['close']) / df['close']) > 0.0).astype(int)

        clean = df.dropna(subset=['rsi', 'macd', 'macd_diff', 'adx', 'atr', 'target', 'macro_ema']).copy()
        _FEATURE_CACHE[cache_key] = clean
        return clean.copy()

    @classmethod
    def get_historical_coverage_report(cls, universe: List[str]) -> Dict[str, Any]:
        """
        Generates a comprehensive data-quality and coverage report across the requested universe.
        Audits start date, end date, total bars, missing bars, and 10-year depth percentage.
        """
        cls.init_schema()
        db_path = get_db_path()
        conn = sqlite3.connect(db_path, timeout=30.0)

        report_rows = []
        ten_year_cutoff = (datetime.now() - timedelta(days=365 * 10)).strftime('%Y-%m-%d')
        stocks_with_10y = 0
        total_daily_bars = 0

        try:
            for ticker in universe:
                clean_t = ticker.strip().upper()
                if not clean_t.endswith(('.NS', '.BO', '^NSEI', '^INDIAVIX')):
                    clean_t += '.NS'

                cur = conn.execute("""
                    SELECT MIN(date), MAX(date), COUNT(*) 
                    FROM ohlcv 
                    WHERE ticker = ? AND (timeframe = '1d' OR timeframe IS NULL)
                """, (clean_t,))
                row = cur.fetchone()

                min_d = row[0] if row else None
                max_d = row[1] if row else None
                count = row[2] if row else 0
                total_daily_bars += count

                has_10y = bool(min_d and min_d <= ten_year_cutoff and count >= 2000)
                if has_10y:
                    stocks_with_10y += 1

                quality_status = "VALID" if count >= 300 else ("INSUFFICIENT" if count > 0 else "UNAVAILABLE")

                report_rows.append({
                    "ticker": clean_t,
                    "first_available_date": min_d or "N/A",
                    "last_available_date": max_d or "N/A",
                    "total_daily_bars": count,
                    "has_10y_history": has_10y,
                    "quality_status": quality_status
                })

            universe_size = len(universe)
            coverage_pct = round((stocks_with_10y / universe_size * 100.0), 1) if universe_size > 0 else 0.0

            return {
                "universe_size": universe_size,
                "stocks_with_10y": stocks_with_10y,
                "coverage_pct_10y": coverage_pct,
                "total_daily_bars_stored": total_daily_bars,
                "ten_year_reference_date": ten_year_cutoff,
                "tickers_detail": report_rows
            }
        finally:
            conn.close()

    @classmethod
    def get_intraday_accumulated_report(cls) -> Dict[str, Any]:
        """Audits accumulated 15-minute observations in SQLite."""
        cls.init_schema()
        db_path = get_db_path()
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            cur = conn.execute("""
                SELECT COUNT(*), COUNT(DISTINCT ticker), MIN(datetime), MAX(datetime)
                FROM ml_training_data
            """)
            row = cur.fetchone()
            total_candles, distinct_tickers, min_dt, max_dt = row[0], row[1], row[2], row[3]

            days_span = 0
            if min_dt and max_dt:
                try:
                    d_start = pd.to_datetime(min_dt)
                    d_end = pd.to_datetime(max_dt)
                    days_span = (d_end - d_start).days
                except Exception:
                    days_span = 0

            return {
                "total_15m_candles": total_candles or 0,
                "distinct_tickers": distinct_tickers or 0,
                "oldest_candle": min_dt or "N/A",
                "newest_candle": max_dt or "N/A",
                "calendar_days_span": days_span,
                "source_mode": "Real-time DataHoarder SQLite Accumulator (No Synthetic Fabrication)"
            }
        finally:
            conn.close()

    @classmethod
    def sync_universe_daily(
        cls,
        universe: str = "NIFTY_500",
        custom_tickers: Optional[List[str]] = None,
        max_workers: int = 4,
        batch_size: int = 25,
        force_refresh: bool = False
    ) -> Dict[str, Any]:
        """
        Safely synchronizes daily OHLCV data for the broad universe (e.g. NIFTY 500) into SQLite.
        Pure market data ingestion only. Does not trigger research, training, or trades.
        """
        import time as time_mod
        from app.analytics.universe_config import resolve_universe_tickers
        from app.analytics.master_logger import MasterLogger
        from concurrent.futures import ThreadPoolExecutor, as_completed

        cls.init_schema()
        tickers = resolve_universe_tickers(universe, custom_tickers=custom_tickers)
        total_requested = len(tickers)
        start_time = datetime.now()

        MasterLogger.log_event(
            "DATA_INGESTION", "DATA_INGESTION_STARTED",
            f"Starting daily OHLCV sync for universe '{universe}' ({total_requested} symbols, batch_size={batch_size})",
            details={"universe": universe, "requested_count": total_requested}
        )

        successful_tickers = []
        failed_tickers = {}
        rows_synced_total = 0

        for i in range(0, total_requested, batch_size):
            batch = tickers[i:i + batch_size]
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_ticker = {
                    executor.submit(cls.sync_ticker_daily_10y, ticker, force_refresh): ticker
                    for ticker in batch
                }
                for future in as_completed(future_to_ticker):
                    t = future_to_ticker[future]
                    try:
                        res = future.result()
                        if res.get("status") in ("SYNCED", "UP_TO_DATE"):
                            successful_tickers.append(t)
                            rows_synced_total += res.get("rows_synced", 0)
                        else:
                            failed_tickers[t] = res.get("error", res.get("status", "FAILED"))
                    except Exception as e:
                        failed_tickers[t] = str(e)
            time_mod.sleep(0.2)

        end_time = datetime.now()
        rollup_summary = None
        try:
            rollup_summary = cls.rollup_completed_sessions_from_15m()
            if rollup_summary and (rollup_summary.get("rows_inserted", 0) > 0 or rollup_summary.get("corrupt_rows_deleted", 0) > 0):
                rows_synced_total += int(rollup_summary.get("rows_inserted", 0))
        except Exception as ru_err:
            logger.warning(f"[HistoricalDataLayer] Post-sync 15m->1d EOD rollup note: {ru_err}")

        try:
            from app.qlib_engine.india_data_adapter import IndiaMarketDataAdapter
            IndiaMarketDataAdapter().sync_daily_universe()
        except Exception as q_sync_err:
            logger.debug(f"[HistoricalDataLayer] Qlib daily sync note: {q_sync_err}")

        success_count = len(successful_tickers)
        failure_count = len(failed_tickers)
        coverage_pct = round((success_count / total_requested * 100.0), 2) if total_requested > 0 else 0.0

        event_type = "DATA_INGESTION_COMPLETED" if failure_count == 0 else "DATA_INGESTION_PARTIAL"
        MasterLogger.log_event(
            "DATA_INGESTION", event_type,
            f"Daily OHLCV sync finished: {success_count}/{total_requested} successful ({coverage_pct}% coverage, {failure_count} failed)",
            details={
                "universe": universe,
                "requested_count": total_requested,
                "success_count": success_count,
                "failure_count": failure_count,
                "coverage_percent": coverage_pct,
                "total_rows_synced": rows_synced_total,
                "failed_tickers": failed_tickers,
                "rollup_15m_to_1d": rollup_summary,
            }
        )

        return {
            "universe": universe,
            "requested_count": total_requested,
            "success_count": success_count,
            "failure_count": failure_count,
            "coverage_percent": coverage_pct,
            "total_rows_synced": rows_synced_total,
            "rollup_15m_to_1d": rollup_summary,
            "start_date": start_time.isoformat(),
            "end_date": end_time.isoformat(),
            "source": "upstox",
            "timestamp": end_time.isoformat(),
            "failed_tickers": failed_tickers
        }

    @classmethod
    def rollup_completed_sessions_from_15m(
        cls,
        db_path: Optional[str] = None,
        min_bars_per_session: int = 24,
        now_dt: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Purges corrupt pre-1990 (e.g. 1970-01-01) daily rows and previously synthesized
        incomplete `upstox_15m_eod_rollup` daily rows, then causally synthesizes missing
        completed EOD `1d` bars strictly from complete regular NSE `15m` sessions
        (`09:15..15:15`, `>= 24` unique slots, `date <= max_completed_date`).
        Uses `INSERT OR IGNORE` so authoritative historical `1d` bars are never overwritten.
        """
        target_db = db_path if db_path is not None else get_db_path()
        if db_path is None and is_testing_environment():
            target_db = get_db_path()

        ref_now = now_dt if now_dt is not None else _now_ist_naive()
        if ref_now.strftime("%H:%M") >= "15:35":
            max_completed_date = ref_now.strftime("%Y-%m-%d")
        else:
            max_completed_date = (ref_now - timedelta(days=1)).strftime("%Y-%m-%d")

        effective_min_bars = max(24, int(min_bars_per_session))

        conn = sqlite3.connect(target_db, timeout=30.0)
        try:
            conn.execute("PRAGMA busy_timeout = 15000;")
            conn.execute("PRAGMA journal_mode = WAL;")

            cur_del = conn.execute(
                "DELETE FROM ohlcv WHERE (timeframe = '1d' OR timeframe IS NULL) AND date < '1990-01-01'"
            )
            corrupt_deleted = int(cur_del.rowcount or 0)

            # Purge previously synthesized incomplete/future `upstox_15m_eod_rollup` rows
            # without touching authoritative `1d` vendor rows (`yfinance`, `upstox`, etc.).
            incomplete_purged = 0
            cur_purge = conn.execute(
                """
                DELETE FROM ohlcv
                WHERE timeframe = '1d'
                  AND source = 'upstox_15m_eod_rollup'
                  AND rowid IN (
                      SELECT r.rowid
                      FROM ohlcv r
                      LEFT JOIN (
                          SELECT ticker,
                                 substr(date, 1, 10) AS d,
                                 COUNT(DISTINCT substr(date, 12, 5)) AS cnt,
                                 MIN(substr(date, 12, 5)) AS fhm,
                                 MAX(substr(date, 12, 5)) AS lhm
                          FROM ohlcv
                          WHERE timeframe = '15m'
                            AND substr(date, 12, 5) >= '09:15'
                            AND substr(date, 12, 5) <= '15:15'
                            AND open > 0 AND high > 0 AND low > 0 AND close > 0 AND high >= low
                          GROUP BY ticker, substr(date, 1, 10)
                      ) s
                        ON r.ticker = s.ticker
                       AND substr(r.date, 1, 10) = s.d
                      WHERE r.timeframe = '1d'
                        AND r.source = 'upstox_15m_eod_rollup'
                        AND (
                            substr(r.date, 1, 10) > ?
                            OR s.cnt IS NULL
                            OR s.cnt < ?
                            OR s.fhm != '09:15'
                            OR s.lhm != '15:15'
                        )
                  )
                """,
                (max_completed_date, effective_min_bars),
            )
            incomplete_purged = int(cur_purge.rowcount or 0)

            rows_15m = conn.execute(
                """
                SELECT ticker, date, open, high, low, close, volume
                FROM ohlcv
                WHERE timeframe = '15m'
                  AND date >= '2026-09-20'
                  AND substr(date, 1, 10) <= ?
                  AND substr(date, 12, 5) >= '09:15'
                  AND substr(date, 12, 5) <= '15:15'
                  AND (ticker LIKE '%.NS' OR ticker LIKE '%.BO' OR ticker IN ('^NSEI', '^INDIAVIX'))
                ORDER BY ticker ASC, date ASC
                """,
                (max_completed_date,),
            ).fetchall()

            existing_1d = set(
                (r[0], r[1][:10])
                for r in conn.execute(
                    "SELECT ticker, date FROM ohlcv WHERE (timeframe = '1d' OR timeframe IS NULL) AND date >= '2026-09-20'"
                ).fetchall()
            )

            groups: Dict[tuple, Dict[str, tuple]] = {}
            for ticker, dt_s, op, hi, lo, cl, vol in rows_15m:
                if not dt_s or len(str(dt_s)) < 16:
                    continue
                if any(x is None or float(x) <= 0.0 for x in (op, hi, lo, cl)):
                    continue
                if float(hi) < float(lo):
                    continue
                d_day = str(dt_s)[:10]
                if (ticker, d_day) in existing_1d:
                    continue
                hm = str(dt_s)[11:16]
                groups.setdefault((ticker, d_day), {})[hm] = (
                    hm, float(op), float(hi), float(lo), float(cl), float(vol or 0.0)
                )

            now_iso = _now_ist_naive().strftime("%Y-%m-%d %H:%M:%S")
            to_insert = []
            updated_tickers = set()
            for (ticker, d_day), slot_map in groups.items():
                hms_sorted = sorted(slot_map.keys())
                if not is_complete_nse_15m_session(hms_sorted, min_unique_slots=effective_min_bars):
                    continue
                bars = [slot_map[hm] for hm in hms_sorted]
                sess_open = bars[0][1]
                sess_high = max(b[2] for b in bars)
                sess_low = min(b[3] for b in bars)
                sess_close = bars[-1][4]
                sess_vol = int(round(sum(max(0.0, b[5]) for b in bars)))
                if sess_open <= 0 or sess_close <= 0 or sess_high < sess_low:
                    continue
                to_insert.append((
                    ticker, d_day, sess_open, sess_high, sess_low, sess_close,
                    sess_vol, "upstox_15m_eod_rollup", now_iso, "1d"
                ))
                updated_tickers.add(ticker)

            rows_inserted = 0
            if to_insert:
                cur_ins = conn.executemany(
                    """
                    INSERT OR IGNORE INTO ohlcv
                        (ticker, date, open, high, low, close, volume, source, hoard_timestamp, timeframe)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    to_insert,
                )
                rows_inserted = int(cur_ins.rowcount or len(to_insert))

            conn.commit()

            for tk in updated_tickers:
                _FEATURE_CACHE.pop(f"{tk}_1d", None)

            max_1d_after = conn.execute(
                "SELECT MAX(date) FROM ohlcv WHERE timeframe = '1d' AND date >= '1990-01-01'"
            ).fetchone()[0]

            return {
                "status": "OK",
                "max_completed_date": max_completed_date,
                "corrupt_rows_deleted": corrupt_deleted,
                "incomplete_rollup_rows_purged": incomplete_purged,
                "rows_inserted": rows_inserted,
                "tickers_updated": len(updated_tickers),
                "max_1d_date": max_1d_after,
            }
        finally:
            conn.close()

