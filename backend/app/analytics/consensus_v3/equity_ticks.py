"""Broker instrument ticks; public metadata only, no trading side effects."""
import gzip
import json
import threading
import time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from urllib.request import urlopen

_lock = threading.Lock()
_cache = {}
_loaded = 0.0


def equity_tick(instrument_key):
    global _cache, _loaded
    with _lock:
        if time.time() - _loaded > 3600:
            with urlopen('https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz', timeout=8) as response:
                rows = json.loads(gzip.decompress(response.read()))
            _cache = {r['instrument_key']: float(r['tick_size']) / 100 for r in rows
                      if r.get('segment') == 'NSE_EQ' and float(r.get('tick_size') or 0) > 0}
            _loaded = time.time()
        tick = _cache.get(instrument_key)
        if not tick:
            raise ValueError('Verified instrument tick unavailable')
        return tick


def limit_tick(price, tick, action):
    p, t = Decimal(str(price)), Decimal(str(tick))
    if p <= 0 or t <= 0:
        raise ValueError('Invalid equity price/tick')
    # Preserve the marketable side of the collar.
    mode = ROUND_CEILING if action.upper() == 'BUY' else ROUND_FLOOR
    return float((p / t).to_integral_value(rounding=mode) * t)
