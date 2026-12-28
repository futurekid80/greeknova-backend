"""
market_calendar.py - NSE Holiday Calendar 2026
Hardcoded from official NSE circular. Update annually.
"""
from datetime import date, timedelta, datetime

NSE_HOLIDAYS_2026 = {
    date(2026, 1, 15): "Maharashtra Municipal Elections",
    date(2026, 1, 26): "Republic Day",
    date(2026, 3, 3):  "Holi",
    date(2026, 3, 26): "Shri Ram Navami",
    date(2026, 3, 31): "Shri Mahavir Jayanti",
    date(2026, 4, 3):  "Good Friday",
    date(2026, 4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
    date(2026, 5, 1):  "Maharashtra Day",
    date(2026, 5, 28): "Bakri Id",
    date(2026, 6, 26): "Muharram",
    date(2026, 9, 14): "Ganesh Chaturthi",
    date(2026, 10, 2): "Mahatma Gandhi Jayanti",
    date(2026, 10, 20): "Dussehra",
    # Diwali Laxmi Pujan falls on Sun 8 Nov 2026 (Muhurat session only; weekend anyway)
    date(2026, 11, 10): "Diwali Balipratipada",
    date(2026, 11, 24): "Gurunanak Jayanti",
    date(2026, 12, 25): "Christmas",
    # 2027: NSE circular CMTR78111, 22 Dec 2026 (weekday holidays)
    date(2027, 1, 26): "Republic Day",
    date(2027, 3, 10): "Id-Ul-Fitr",
    date(2027, 3, 22): "Holi",
    date(2027, 3, 26): "Good Friday",
    date(2027, 4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
    date(2027, 4, 15): "Shri Ram Navami",
    date(2027, 4, 19): "Shri Mahavir Jayanti",
    date(2027, 5, 17): "Bakri Id",
    date(2027, 6, 16): "Muharram",
    date(2027, 10, 29): "Diwali Laxmi Pujan",  # Muhurat session: add to SPECIAL_SESSIONS once NSE gives the time
}


def today_ist() -> date:
    """IST-aware 'today'. Railway's server clock runs on UTC, so plain
    date.today() is WRONG specifically between 12:00 AM and 5:30 AM IST
    (UTC is still on the previous calendar day during that window).
    Found duplicated as the naive date.today()/datetime.now().date()
    pattern across ~8 files on 29-Jul-2026 (market_calendar.py itself,
    iv_calc.py, max_pain.py, adx_analysis.py, signal_log.py, and three
    CommodityNova/MCX files). This is the single, shared, correct
    version — every trading-day/session-date computation should use
    this instead of calling date.today() directly."""
    import pytz
    return datetime.now(pytz.timezone("Asia/Kolkata")).date()


# Nov 8 2026: special (Muhurat) sessions on days the normal calendar treats as closed. Capture and the
# Stealth job use this so data still flows during the session. (start, end) are IST (hour, minute).
SPECIAL_SESSIONS = {
    date(2026, 11, 8): ((14, 10), (15, 40)),   # Diwali Laxmi Pujan, Muhurat trading
}

def is_special_session(now) -> bool:
    """True if `now` (an IST datetime) falls inside a special session window."""
    w = SPECIAL_SESSIONS.get(now.date())
    return bool(w and w[0] <= (now.hour, now.minute) <= w[1])

def is_trading_day(d: date = None) -> bool:
    if d is None:
        d = today_ist()
    if d.weekday() >= 5:
        return False
    return d not in NSE_HOLIDAYS_2026

def is_nse_weekday_holiday_today() -> bool:
    """Nov 11 2026: True on a weekday NSE holiday (e.g. Diwali Balipratipada). The weekday-only market-hours checks
    used to treat these as live. Never raises: any failure returns False (old behaviour)."""
    try:
        d = today_ist()
        return d.weekday() < 5 and d in NSE_HOLIDAYS_2026
    except Exception:
        return False

def get_next_trading_day(from_date: date = None) -> date:
    if from_date is None:
        from_date = today_ist()
    d = from_date + timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d

def get_prev_trading_day(from_date: date = None) -> date:
    if from_date is None:
        from_date = today_ist()
    d = from_date - timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d

def trading_days_between(d1: date, d2: date) -> int:
    """Count trading days strictly between d1 (exclusive) and d2 (inclusive),
    walking forward. Used for Greeks/IV time-to-expiry (252-trading-day
    convention, matching what Indian options platforms use, e.g. Sensibull)
    instead of raw calendar days/365 -- avoids overstating time value across
    weekends/holidays, which matters most right before a weekly expiry."""
    if d2 <= d1:
        return 0
    n = 0
    d = d1 + timedelta(days=1)
    while d <= d2:
        if is_trading_day(d):
            n += 1
        d += timedelta(days=1)
    return n


def get_market_status() -> dict:
    today = today_ist()
    tomorrow = today + timedelta(days=1)
    
    today_holiday = NSE_HOLIDAYS_2026.get(today)
    tomorrow_holiday = NSE_HOLIDAYS_2026.get(tomorrow)
    
    is_open_today = is_trading_day(today)
    next_trading = get_next_trading_day(today)
    prev_trading = get_prev_trading_day(today)
    
    # Check for long weekend
    days_to_next = (next_trading - today).days
    long_weekend = days_to_next >= 3
    
    # Upcoming holidays (next 30 days)
    upcoming = []
    for d, name in sorted(NSE_HOLIDAYS_2026.items()):
        if today < d <= today + timedelta(days=30):
            upcoming.append({
                "date": d.isoformat(),
                "name": name,
                "days_away": (d - today).days,
                "day_of_week": d.strftime("%A"),
            })
    
    return {
        "today": today.isoformat(),
        "today_holiday": today_holiday,
        "is_trading_day": is_open_today,
        "tomorrow": tomorrow.isoformat(),
        "tomorrow_holiday": tomorrow_holiday,
        "next_trading_day": next_trading.isoformat(),
        "prev_trading_day": prev_trading.isoformat(),
        "long_weekend": long_weekend,
        "days_to_next_trading": days_to_next,
        "upcoming_holidays": upcoming,
    }
