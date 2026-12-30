"""Dec 26 2026: what the pages actually SHOW, checked against the final stored numbers and against each other.

services/data_quality.py checks the stored data. Twice in December the stored data was right while a page was not: Pulse kept
an old copy after the final file came in, and Positional's volume column went blank on a silent row limit. So this calls the
same functions the pages call (including their saved copies) and compares:
  Pulse, Positional, CPR (daily, weekly, monthly), Vol+OI Breakout, UOA, 52-week high, index cards.
It flags blanks, empty lists, old dates, impossible values, and any page that disagrees with the final data.
Runs in the evening check (20:45) and at 08:55. Read only; Telegram hears from it only when something is wrong."""
import sys
from datetime import date

MAX_PRICE_MOVE = 20.0    # % in a day; stocks beyond this on a normal day are nearly always an unhandled split or a bad price
MAX_OI_MOVE = 300.0      # % near + next month
MISMATCH_OK = 2          # stocks allowed to differ before a page is reported


def _f(v):
    try:
        return None if v is None else float(v)
    except Exception:
        return None


def _names(rows, n=5):
    return ", ".join(str(r) for r in rows[:n]) + (f" +{len(rows) - n} more" if len(rows) > n else "")


def _page(route):
    """The route function as the site serves it, saved copy included."""
    m = sys.modules.get("main") or sys.modules.get("__main__")
    fn = getattr(m, route, None)
    if fn is None:
        raise RuntimeError(f"page function {route} not found")
    return fn


def stored_day(sb, day):
    """Final stored rows for one day -> {symbol: {price, oi (near + next, real change on expiry day), signal, close}}"""
    from services.data_quality import _rows
    from utils.oi_math import combined_oi_pct, is_real_expiry_day, totals_change_pct
    from utils.market_calendar import get_prev_trading_day
    cols = "symbol,price_chg_pct,close_price,fut_signal,fut_vol,fut_oi_chg_pct,fut_oi_chg_pct_next,fut_oi_close,fut_oi_close_next"
    rows = _rows(sb, "daily_oi_summary", cols, {"trade_date": day})
    d = date.fromisoformat(day)
    prev = {}
    if is_real_expiry_day(d):
        prev = {r["symbol"]: r for r in _rows(sb, "daily_oi_summary", cols, {"trade_date": get_prev_trading_day(d).isoformat()})}
    out = {}
    for r in rows:
        comb = combined_oi_pct(r.get("fut_oi_close"), r.get("fut_oi_chg_pct"), r.get("fut_oi_close_next"), r.get("fut_oi_chg_pct_next"))
        real = totals_change_pct(r, prev[r["symbol"]]) if r["symbol"] in prev else None
        out[r["symbol"]] = {"price": _f(r.get("price_chg_pct")), "near": _f(r.get("fut_oi_chg_pct")), "comb": comb, "real": real,
                            "signal": r.get("fut_signal"), "close": _f(r.get("close_price")), "vol": _f(r.get("fut_vol"))}
    return out


# Each compare_* is pure (page reply + stored rows in, list of problems out) so it can be tested on saved data.
def compare_pulse(reply, stored, day, flagged=frozenset()):
    items, bad = reply.get("items") or [], []
    if len(items) < 0.95 * len(stored):
        bad.append(f"shows {len(items)} stocks, {len(stored)} are stored")
    if str(reply.get("active_date") or "")[:10] != day:
        bad.append(f"is on {str(reply.get('active_date'))[:10]}, the last final day is {day}")
        return bad
    px, oi, sig, wild = [], [], [], []
    for it in items:
        s, st = it["symbol"], stored.get(it["symbol"])
        if not st:
            continue
        p, c = _f(it.get("price_chg_pct")), _f(it.get("fut_oi_chg_pct_combined"))
        if p is not None and st["price"] is not None and abs(p - st["price"]) > 0.05:
            px.append(s)
        if c is not None and st["comb"] is not None and abs(c - st["comb"]) > 0.1:
            oi.append(s)
        if (s, day) not in flagged:
            if (p is not None and abs(p) > MAX_PRICE_MOVE) or (c is not None and abs(c) > MAX_OI_MOVE):
                wild.append(f"{s} (price {p}%, OI {c}%)")
            # the stored tag needs an OI move of 2%+, Pulse tags any move: a stored NEUTRAL says nothing about the page
            if st["real"] is None and st["signal"] not in (None, "", "NEUTRAL") and it.get("signal") and it["signal"] != st["signal"]:
                sig.append(s)
    for label, lst, ok in (("price differs from the final data", px, MISMATCH_OK), ("OI differs from the final data", oi, MISMATCH_OK),
                           ("buildup tag differs from the final data", sig, 10), ("impossible move, maybe a split", wild, 0)):
        if len(lst) > ok:
            bad.append(f"{label}: {_names(lst)}")
    return bad


def _series_age(start, day):
    """Trading days from the series start to `day`, both counted, by the calendar (not by what is stored)."""
    from datetime import date, timedelta
    from utils.market_calendar import is_trading_day
    try:
        a, b = date.fromisoformat(str(start)[:10]), date.fromisoformat(str(day)[:10])
    except Exception:
        return 99
    return sum(1 for i in range((b - a).days + 1) if is_trading_day(a + timedelta(days=i)))


def compare_positional(reply, stored, day, window):
    bad = []
    lists = {k: reply.get(k) or [] for k in ("active_conviction", "stealth_buildup", "stealth_all", "series_buildup", "vol_breakout", "volume_breakout")}
    rows = {r["symbol"]: r for l in lists.values() for r in l}
    if not rows:
        return ["every list is empty"]
    # Dec 30 2026: both lists need 3 trading days, so they are empty by design at the start of a series
    young = reply.get("series_days") is not None and reply["series_days"] < 3 and _series_age(reply.get("series_start"), day) < 3
    if not lists["active_conviction"] and not lists["series_buildup"] and not young:
        bad.append("Active Conviction and Series Buildup are both empty")
    if reply.get("date") and str(reply["date"])[:10] != day:
        bad.append(f"is on {str(reply['date'])[:10]}, expected {day}")
    novol = [s for s, r in rows.items() if r.get("vol_ratio") is None]
    if len(novol) > max(3, 0.1 * len(rows)):
        bad.append(f"volume is blank for {len(novol)} of {len(rows)} stocks")
    px, oi = [], []
    for s, r in rows.items():
        st = stored.get(s)
        if not st:
            continue
        p, o = _f(r.get("latest_price_chg")), _f(r.get("latest_fut_oi_chg"))
        if p is not None and st["price"] is not None and abs(p - st["price"]) > 0.05:
            px.append(s)
        good = [v for v in (st["near"], st["comb"], st["real"]) if v is not None]
        if window and st["comb"] is not None:
            good = [v for v in (st["comb"], st["real"]) if v is not None]
        if o is not None and good and min(abs(o - v) for v in good) > 0.1:
            oi.append(s)
    if len(px) > MISMATCH_OK:
        bad.append(f"price differs from the final data: {_names(px)}")
    if len(oi) > MISMATCH_OK:
        bad.append(f"OI differs from the final data: {_names(oi)}")
    return bad


def compare_cpr(reply, stored, want_day, name, tol_close=True):
    rows, bad = reply.get("data") or [], []
    if len(rows) < 0.9 * len(stored):
        bad.append(f"{name} shows {len(rows)} stocks, {len(stored)} are stored")
    if rows and str(reply.get("trade_date") or "")[:10] != want_day:
        bad.append(f"{name} is for {str(reply.get('trade_date'))[:10]}, expected {want_day}")
    off, wild = [], []
    for r in rows:
        st = stored.get(r["symbol"])
        pc, pv = _f(r.get("prev_close")), _f(r.get("pivot"))
        if not pv or pv <= 0 or not _f(r.get("tc")) or not _f(r.get("bc")):
            wild.append(r["symbol"])
        elif st and st["close"]:
            if tol_close and pc and abs(pc - st["close"]) / st["close"] > 0.005:
                off.append(r["symbol"])
            if abs(pv - st["close"]) / st["close"] > (0.25 if name == "daily CPR" else 0.45):
                wild.append(r["symbol"])
    if len(off) > MISMATCH_OK:
        bad.append(f"{name} uses a different close for {_names(off)}")
    if wild:
        bad.append(f"{name} levels far from the price or blank: {_names(wild)}")
    return bad


def compare_breakout(reply, stored, day, window):
    bad = []
    if str(reply.get("date") or "")[:10] != day:
        return [f"is on {str(reply.get('date'))[:10]}, the last final day is {day}"]
    if window and (reply.get("signals") or []) and reply.get("oi_basis") != "near_next":
        bad.append("is judged on the near month only in expiry week")
    off = []
    for r in reply.get("signals") or []:
        st, o = stored.get(r["symbol"]), _f(r.get("oi_chg_pct"))
        good = [v for v in ((st or {}).get("near"), (st or {}).get("comb"), (st or {}).get("real")) if v is not None]
        if good and o is not None and min(abs(o - v) for v in good) > 0.1:
            off.append(r["symbol"])
    if off:
        bad.append(f"OI differs from the final data: {_names(off)}")
    return bad


def compare_rollover(reply):
    rows, bad = reply.get("symbols") or [], []
    if len(rows) < 150:
        return [f"shows {len(rows)} stocks"]
    blank = [r["symbol"] for r in rows if r.get("price_chg_pct") is None]
    if len(blank) > max(5, 0.05 * len(rows)):
        bad.append(f"price change is blank for {len(blank)} stocks")
    if sum(1 for r in rows if not r.get("price_chg_pct")) > 0.8 * len(rows) and len(blank) < 0.8 * len(rows):
        bad.append("price change is 0% for nearly every stock")
    if not any(r.get("fut_signal") for r in rows):
        bad.append("no futures signal on any stock")
    return bad


def compare_52w(reply, stored):
    rows, bad = reply.get("rows") or [], []
    if reply.get("error"):
        bad.append(f"error: {str(reply['error'])[:80]}")
    if len(rows) < 0.5 * len(stored):  # stocks with under 200 days of bars are left out on purpose (137 of 223 on 28 Dec)
        bad.append(f"shows {len(rows)} stocks of {len(stored)}")
    noprice = [r["symbol"] for r in rows if not r.get("cmp")]
    if len(noprice) > max(3, 0.1 * len(rows)):
        bad.append(f"price is blank for {len(noprice)} stocks")
    wild = [r["symbol"] for r in rows if _f(r.get("pct_from_52w_high")) is not None and (_f(r["pct_from_52w_high"]) > 5 or _f(r["pct_from_52w_high"]) < -85)]
    if wild:
        bad.append(f"impossible distance from the high: {_names(wild)}")
    return bad


def compare_index(reply, day):
    ts = str(reply.get("timestamp") or "")[:10]
    have = {r.get("symbol") for r in reply.get("rows") or []}
    miss = [s for s in ("NIFTY", "BANKNIFTY", "SENSEX") if s not in have]
    bad = [f"no data for {_names(miss)}"] if miss else []
    if ts != day:
        bad.append(f"are from {ts or 'no day'}, expected {day}")
    return bad


def run_page_check(sb, today, when="evening"):
    """-> (status, detail) in data_quality's format. today: the trading day being checked from."""
    from services.data_quality import FAIL, OK, WARN
    from utils.corp_action import flagged_days
    from utils.expiry_week import expiry_week_state
    from utils.market_calendar import get_next_trading_day, get_prev_trading_day
    st = expiry_week_state(sb, use_cache=False)
    last = today if when == "evening" else get_prev_trading_day(today)
    want_cpr = get_next_trading_day(today).isoformat() if when == "evening" else today.isoformat()
    pulse_day = last.isoformat()
    held_day = st["data_date"] if st.get("window") and st.get("data_date") else pulse_day
    s_pulse = stored_day(sb, pulse_day)
    s_held = s_pulse if held_day == pulse_day else stored_day(sb, held_day)
    if len(s_pulse) < 150:
        return FAIL, f"only {len(s_pulse)} stored rows for {pulse_day}, pages could not be checked"
    flags, window = flagged_days(sb), bool(st.get("window"))
    jobs = [
        ("Pulse", lambda: compare_pulse(_page("oi_pulse")(), s_pulse, pulse_day, flags)),
        ("Positional", lambda: compare_positional(_page("positional_intelligence")(), s_held, held_day, window)),
        ("CPR", lambda: compare_cpr(_page("cpr_scanner")(), s_pulse, want_cpr, "daily CPR")),
        ("CPR", lambda: compare_cpr(_page("cpr_scanner_timeframe")("weekly"), s_pulse, want_cpr, "weekly CPR", tol_close=False)),
        ("CPR", lambda: compare_cpr(_page("cpr_scanner_timeframe")("monthly"), s_pulse, want_cpr, "monthly CPR", tol_close=False)),
        ("Vol+OI Breakout", lambda: compare_breakout(_page("vol_oi_breakout_endpoint")(), s_held, held_day, window)),
        ("Rollover", lambda: compare_rollover(_page("rollover")())),
        ("52-week high", lambda: compare_52w(_page("week52_high")(), s_pulse)),
        ("Index cards", lambda: compare_index(_page("index_data")(), pulse_day)),
    ]
    if when == "evening":
        jobs.append(("UOA", lambda: [] if (_page("uoa")().get("signals") or []) else ["list is empty"]))
    problems, broken = [], 0
    for name, job in jobs:
        try:
            problems += [f"{name}: {p}" for p in job()]
        except Exception as e:
            broken += 1
            problems.append(f"{name}: could not be checked ({str(e)[:80]})")
    if not problems:
        return OK, f"{len(jobs)} page checks match the final data for {pulse_day}" + (f" (Positional held on {held_day})" if held_day != pulse_day else "")
    return (WARN if broken == len(problems) else FAIL), " | ".join(problems)
