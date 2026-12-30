"""Dec 30 2026: the official close, for screens people read after the market shuts.

Our last 5-minute price is taken around 15:37, before NSE's closing auction sets the official close (30 Dec 2026: Nifty 25148
against 25078.65). In the evening the CPR page compared that older price with levels built from the official close, so Nifty
showed "Inside CPR" although it had closed below it.

official_closes() gives {symbol: close} once the night's official closes are in, and {} at every other time: while the market
is open, and between the close and the evening file. It never touches cmp_prices. Pages that solve IV or gamma from option
premiums must keep the 15:37 price, because the premiums were taken at that moment."""
import time
from datetime import datetime

import pytz

_TTL = 60
_cache = {"t": 0.0, "key": None, "v": {}}


def session_on_screen(now=None):
    """The finished session the screens are showing, or None while a session is running (or about to)."""
    from utils.market_calendar import get_prev_trading_day, is_trading_day
    now = now or datetime.now(pytz.timezone("Asia/Kolkata"))
    d, hm = now.date(), (now.hour, now.minute)
    if not is_trading_day(d) or hm < (9, 15):
        return get_prev_trading_day(d)
    return d if hm >= (15, 45) else None


def official_closes(supabase, now=None) -> dict:
    day = session_on_screen(now)
    if day is None:
        return {}
    key = day.isoformat()
    if _cache["key"] == key and time.time() - _cache["t"] < _TTL:
        return _cache["v"]
    v = {}
    try:
        done = supabase.from_("job_status").select("detail").eq("job_name", "bars_final").limit(1).execute().data or []
        if done and str(done[0].get("detail") or "")[:10] >= key:
            for r in supabase.from_("daily_oi_summary").select("symbol,close_price").eq("trade_date", key).limit(1000).execute().data or []:
                if r.get("close_price") and float(r["close_price"]) > 0:
                    v[r["symbol"]] = float(r["close_price"])
    except Exception as e:
        print(f"[final_price] official closes not read, last price kept: {e}")
        return {}
    _cache.update(t=time.time(), key=key, v=v)
    return v


def clear_final_price_cache():
    _cache.update(t=0.0, key=None, v={})
