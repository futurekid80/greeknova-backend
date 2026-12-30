"""Dec 30 2026: the two inputs every index IV needs - the level the options are priced on, and the time left.

Level: a weekly expiry has no futures contract. Using spot instead (about 0.2% too low) made calls look rich and puts look
cheap: on 30 Dec the Nifty 25350 call read 13.9% and the 25300 put 10.0%, both are really about 11-12%. Call/put parity on the
strikes nearest the money gives the level the market itself is using; on monthly expiries it matches the real futures price
within about 0.01% (median, 10 days of Nifty / Bank Nifty / Sensex).

Time: whole days only meant 11 am and 3 pm had the same time left, so morning IV read about 10% too high (16% in the last two
days before expiry). SESSION_SHARE is how much of a day's movement happens in market hours; 0.7 keeps 11 am, 2:30 pm and the
close level with each other on the same 10 days."""
import math
from datetime import datetime, timedelta, timezone
from statistics import median

from utils.market_calendar import trading_days_between

SESSION_SHARE = 0.7
_OPEN, _CLOSE = 9 * 60 + 15, 15 * 60 + 30
_IST = timezone(timedelta(hours=5, minutes=30))
MAX_BASIS = 0.05  # a level further than this from spot means broken prices, not a real premium


def _ist(ts):
    dt = ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(_IST)


def session_left(ts) -> float:
    """Share of the 9:15-15:30 session still to come at `ts`, 0 to 1."""
    t = _ist(ts)
    return min(1.0, max(0.0, (_CLOSE - (t.hour * 60 + t.minute)) / (_CLOSE - _OPEN)))


def days_left(ts, expiry_date) -> float:
    """Trading days to expiry including the part of today still to come (never 0, so expiry-day maths stays finite)."""
    today = _ist(ts).date()
    return max(trading_days_between(today, expiry_date) + SESSION_SHARE * session_left(ts), 0.01)


def years_left(ts, expiry_date) -> float:
    return days_left(ts, expiry_date) / 252.0


def implied_level(rows, T, rate, spot=None, n=5):
    """Level the options are priced on, from call/put parity (median of the n strikes where call and put cost most alike)."""
    by_k = {}
    for r in rows:
        p = float(r.get("last_price") or 0)
        if p > 0 and r.get("option_type") in ("CE", "PE") and r.get("strike") is not None:
            by_k.setdefault(float(r["strike"]), {})[r["option_type"]] = p
    both = sorted(((abs(d["CE"] - d["PE"]), k, d) for k, d in by_k.items() if len(d) == 2), key=lambda x: x[:2])[:n]
    if len(both) < 3:
        return None
    level = median(k + (d["CE"] - d["PE"]) * math.exp(rate * T) for _, k, d in both)
    if spot and abs(level / spot - 1) > MAX_BASIS:
        return None
    return level


def option_level(rows, T, rate, spot):
    """(level, 'implied' | 'futures' | 'spot') for one expiry's rows. Option prices first: index futures outside Nifty and Bank
    Nifty trade thinly, so their last price can be old (Sensex was up to 68 points off) and would tilt call IV against put IV."""
    lvl = implied_level(rows, T, rate, spot)
    if lvl:
        return lvl, "implied"
    fut = next((float(r["last_price"]) for r in rows if r.get("option_type") == "FUT" and float(r.get("last_price") or 0) > 0), None)
    return (fut, "futures") if fut else (spot, "spot")
