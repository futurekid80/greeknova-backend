"""Dec 28 2026: a look ahead at the next expiry week, run every evening from 7 days before its rollover window opens.

November went wrong because the last Tuesday was a holiday and pages disagreed about the expiry date; December because one setting and
one row limit only mattered in that week. This checks those things while there is still time to fix them. Read only."""
import os
from datetime import date, timedelta

LOOK_AHEAD_DAYS = 7


def check_plan(expiry, page_dates, trading, final_mode, days_stored, bench_need):
    """Pure. expiry: from the live contracts; page_dates: {page: date it would use}; trading: is that date a trading day."""
    bad = []
    if not trading:
        bad.append(f"the contracts expire on {expiry}, which our calendar has as a holiday")
    wrong = [f"{k} uses {v}" for k, v in page_dates.items() if str(v)[:10] != expiry]
    if wrong:
        bad.append(f"expiry is {expiry} but " + ", ".join(wrong))
    if final_mode != "write":
        bad.append("final futures OI is not switched on for expiry week")
    if days_stored < bench_need:
        bad.append(f"only {days_stored} stored days before the last expiry, {bench_need} needed for 'vs last series'")
    return bad


def _expiry_day_by_calendar(d):
    """The day utils.oi_math treats as expiry day in that month."""
    from utils.oi_math import is_real_expiry_day
    x = date(d.year, d.month, 28)
    x = (x + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    while x.month == d.month:
        if is_real_expiry_day(x):
            return x.isoformat()
        x -= timedelta(days=1)
    return "none"


def run_expiry_rehearsal(sb, today):
    from services.data_quality import FAIL, OK
    from services.fut_oi_final import ROLLOVER_DAYS
    from api.positional_intelligence import _get_expiry_and_series
    from api.rollover import _get_rollover_expiries
    from utils.market_calendar import is_trading_day
    last = sb.from_("oi_snapshots").select("timestamp").eq("symbol", "NIFTY").eq("option_type", "FUT").order("timestamp", desc=True).limit(1).execute().data
    rows = sb.from_("oi_snapshots").select("expiry").eq("symbol", "NIFTY").eq("option_type", "FUT").eq("timestamp", last[0]["timestamp"]).limit(20).execute().data or []
    exps = sorted({str(r["expiry"])[:10] for r in rows})
    nxt = next((e for e in exps if date.fromisoformat(e) - timedelta(days=ROLLOVER_DAYS) > today), None)
    if not nxt:
        return OK, "next expiry week not in the contract list yet"
    d = date.fromisoformat(nxt)
    opens = d - timedelta(days=ROLLOVER_DAYS)
    if (opens - today).days > LOOK_AHEAD_DAYS:
        return OK, f"next expiry week opens {opens:%d %b} (expiry {d:%d %b}); checked from 7 days before"
    prev_exp = _get_rollover_expiries(d)[2]
    stored = sb.from_("daily_oi_summary").select("trade_date").eq("symbol", "NIFTY").lte("trade_date", prev_exp).order("trade_date", desc=True).limit(8).execute().data or []
    pages = {"Positional": _get_expiry_and_series(d)[0], "the expiry-day rule": _expiry_day_by_calendar(d)}
    bad = check_plan(nxt, pages, is_trading_day(d), os.getenv("FUT_OI_FINAL_ROLLOVER", "").strip().lower(), len(stored), 6)
    if bad:
        return FAIL, f"expiry week from {opens:%d %b}: " + " | ".join(bad)
    return OK, f"ready for the expiry week from {opens:%d %b} (expiry {d:%d %b})"
