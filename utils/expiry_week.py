"""Dec 23 2026: which day's futures OI can be trusted during rollover week.

In the last days before expiry the live near-month OI does not come down until NSE's evening F&O file, while next-month OI
rises live, so near + next is counted twice all day (22 Dec: 78 stocks were up 2%+ at midday, only 26 of them in the final
data). Until both of NSE's final files are in, pages that judge near + next must stay on the last confirmed day."""
import time
from datetime import date, datetime

import pytz

_IST = pytz.timezone("Asia/Kolkata")
_c = {"t": 0.0, "v": None}


def _marker(sb, job):
    r = sb.from_("job_status").select("detail").eq("job_name", job).limit(1).execute().data or []
    try:
        return date.fromisoformat((r[0].get("detail") or "")[:10])
    except Exception:
        return None


def expiry_week_state(sb, use_cache=True) -> dict:
    """{'window': in rollover window, 'hold': today's OI is not final yet, 'data_date': day to show, 'closes_final': last day with NSE closes}"""
    if use_cache and _c["v"] and time.time() - _c["t"] < 60 and _c["v"]["today"] == datetime.now(_IST).date().isoformat():
        return _c["v"]
    from services.fut_oi_final import ROLLOVER_DAYS
    from api.positional_intelligence import _get_expiry_and_series
    from utils.market_calendar import get_prev_trading_day, is_trading_day
    today = datetime.now(_IST).date()
    expiry, _ = _get_expiry_and_series(today)
    window = 0 <= (datetime.strptime(str(expiry)[:10], "%Y-%m-%d").date() - today).days <= ROLLOVER_DAYS
    fut, bars = _marker(sb, "fut_oi_final"), _marker(sb, "bars_final")
    hold, day = False, None
    if window:
        last = today if is_trading_day(today) else get_prev_trading_day(today)
        done = min(d for d in (fut, bars) if d) if (fut or bars) else None
        if done and done < last:
            hold, day = True, done
        else:
            day = last
    v = {"today": today.isoformat(), "window": window, "hold": hold, "data_date": day.isoformat() if day else None,
         "closes_final": bars.isoformat() if bars else None}
    _c.update(t=time.time(), v=v)
    return v
