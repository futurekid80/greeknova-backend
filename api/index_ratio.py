"""Index ratio view (Dec 10 2026, TRIAL): how one index is doing against another
(Bank Nifty / Nifty and a few other pairs). Descriptive only -- it shows who is
leading or lagging, not what to trade. Daily closes from spot_daily_bars, today's
5-min path from cmp_prices."""
import time
from datetime import datetime, timedelta, timezone
from utils.db import get_supabase

ALLOWED = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"]
_CACHE: dict = {}


def _num(x):
    try:
        return float(x)
    except Exception:
        return None


def get_index_ratio(a: str = "BANKNIFTY", b: str = "NIFTY", days: int = 120) -> dict:
    a, b = (a or "").upper(), (b or "").upper()
    if a not in ALLOWED or b not in ALLOWED or a == b:
        return {"error": "pick two different indices from " + ", ".join(ALLOWED)}
    days = max(10, min(int(days or 120), 330))
    key = (a, b, days)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    sb = get_supabase()
    since = (datetime.now(timezone.utc) - timedelta(days=int(days * 1.6) + 5)).date().isoformat()
    daily = {}
    for sym in (a, b):
        rows = (sb.from_("spot_daily_bars").select("trade_date,close")
                .eq("symbol", sym).gte("trade_date", since).order("trade_date").limit(1000).execute().data or [])
        for r in rows:
            c = _num(r.get("close"))
            if c:
                daily.setdefault(str(r["trade_date"]), {})[sym] = c
    series = [{"d": d, "a": v[a], "b": v[b], "r": round(v[a] / v[b], 5)}
              for d, v in sorted(daily.items()) if a in v and b in v][-days:]
    # today's path, IST day start
    ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    day_start_utc = (ist.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5, minutes=30)).isoformat()
    intra = {}
    for sym in (a, b):
        rows = (sb.from_("cmp_prices").select("timestamp,cmp").eq("symbol", sym)
                .gte("timestamp", day_start_utc).order("timestamp").limit(500).execute().data or [])
        for r in rows:
            c = _num(r.get("cmp"))
            if c:
                intra.setdefault(str(r["timestamp"])[:19], {})[sym] = c
    today = [{"t": t, "r": round(v[a] / v[b], 5)} for t, v in sorted(intra.items()) if a in v and b in v]
    out = {"a": a, "b": b, "daily": series, "today": today}
    _CACHE[key] = (time.time(), out)
    return out
