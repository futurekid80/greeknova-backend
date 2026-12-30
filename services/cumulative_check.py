"""Dec 30 2026: are the ADDED-UP numbers right? Weekly OI Buildup, Monthly OI Buildup and Positional's series counts.

Each day's futures OI is already matched to NSE, and page_check looks at Positional, but nothing checked the totals members use for
positional trades: one bad day inside the window, or a wrong baseline, changes a 20-day figure while today's row is perfect. This
works the totals out a second time, from NSE's own daily F&O files and nothing of ours, and compares them with what the page returns:
  1. every stored day in the window against NSE (not only the latest one)
  2. every stock's cumulative OI and price change, for both pages, and whether its label points the right way
  3. window dates, and stocks that belong on the page but are missing from it
  4. Positional's day counts, streaks and series OI, counted again from the stored rows
Read only."""
import time
from datetime import date, timedelta

OI_TOL_PTS, OI_TOL_REL = 1.5, 0.05   # a total may differ by 1.5 points or 5% of itself, whichever is larger
PX_TOL = 1.0                         # price change, % points
_NSE: dict = {}                      # {day: {symbol: {...}}}; a published NSE file never changes


def nse_day(day):
    """{symbol: {near, near_chg, next, next_chg, spot}} from NSE's final F&O file, or None when there is no file."""
    if day in _NSE:
        return _NSE[day]
    from services.fut_history_backfill import _f, _fo_rows
    fo = _fo_rows(date.fromisoformat(day), include_index=True)
    if not fo:
        return None
    out = {}
    for s, rows in fo.items():
        a, b = rows[0], rows[1] if len(rows) > 1 else {}
        out[s] = {"near": _f(a.get("OpnIntrst")), "near_chg": _f(a.get("ChngInOpnIntrst")), "next": _f(b.get("OpnIntrst")),
                  "next_chg": _f(b.get("ChngInOpnIntrst")), "spot": _f(a.get("UndrlygPric"))}
    _NSE[day] = out
    for old in sorted(_NSE)[:-40]:
        _NSE.pop(old, None)
    time.sleep(1)
    return out


def trading_days(end, n):
    from utils.market_calendar import is_trading_day
    out, d = [], date.fromisoformat(end)
    while len(out) < n:
        if is_trading_day(d):
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return out[::-1]


def nse_total(nse, sym, days, both):
    """Cumulative OI change % over `days`: each day's OI against the same contracts' OI the day before, multiplied up."""
    f = 1.0
    for d in days:
        r = (nse.get(d) or {}).get(sym)
        if not r or r["near"] is None or r["near_chg"] is None:
            return None
        now, chg = r["near"], r["near_chg"]
        if both:
            if r["next"] is None or r["next_chg"] is None:
                return None
            now, chg = now + r["next"], chg + r["next_chg"]
        if now <= 0 or now - chg <= 0:
            return None
        f *= now / (now - chg)
    return (f - 1) * 100


def nse_price(nse, sym, base_day, end_day):
    a, b = (nse.get(base_day) or {}).get(sym) or {}, (nse.get(end_day) or {}).get(sym) or {}
    return (b["spot"] / a["spot"] - 1) * 100 if a.get("spot") and b.get("spot") else None


def _names(rows, n=5):
    return ", ".join(str(r) for r in rows[:n]) + (f" +{len(rows) - n} more" if len(rows) > n else "")


def compare_period(reply, nse, last_day, name, skip=frozenset(), known=None):
    """Pure: page reply (every stock) + NSE days -> list of problems."""
    from api.oi_buildup_period import classify
    if reply.get("error"):
        return [f"{name}: {str(reply['error'])[:80]}"]
    rows, bad = reply.get("results") or [], []
    if len(rows) < 60:
        bad.append(f"{name}: only {len(rows)} stocks")
    both = bool(reply.get("series_bridge") or reply.get("rollover_week"))
    whole_series = reply.get("period") == "monthly" and not reply.get("series_bridge")
    alldays = sorted(nse)
    old = sorted({r["end_date"][:10] for r in rows} - {last_day})
    if old:
        bad.append(f"{name}: some stocks end on {_names(old)}, not {last_day}")
    oi, px, lab, cl, n, n_px = [], [], [], [], 0, 0
    for r in rows:
        s, st, en = r["symbol"], r["start_date"][:10], r["end_date"][:10]
        days = [d for d in alldays if st <= d <= en]
        if s in skip or len(days) != r["trading_days"] or not days or alldays.index(days[0]) == 0:
            continue
        base = alldays[alldays.index(days[0]) - 1]
        full = (nse_total(nse, s, days, both), nse_price(nse, s, base, en))
        # Counting a whole series, the page may start from the close of the first day (the day before belongs to the expired contract)
        opts = [full] if not whole_series else [full, (nse_total(nse, s, days[1:], both), nse_price(nse, s, days[0], en))]
        opts = [o for o in opts if o[0] is not None]
        if not opts:
            continue
        n += 1

        def miss(o):
            return abs(o[0] - r["cumulative_oi_pct"]) / max(OI_TOL_PTS, OI_TOL_REL * abs(o[0])), \
                0 if o[1] is None else abs(o[1] - r["cumulative_price_pct"]) / PX_TOL
        t, p = min(opts, key=lambda o: max(miss(o)))
        oi_miss, px_miss = miss((t, p))
        n_px += p is not None
        if oi_miss > 1:
            oi.append(f"{s} {r['cumulative_oi_pct']}% (NSE {t:.1f}%)")
        if px_miss > 1:
            px.append(f"{s} {r['cumulative_price_pct']}% (NSE {p:.1f}%)")
        elif p is not None and abs(t) > 3 and abs(p) > 1 and r["signal_type"] != "NEUTRAL" and classify(t, p)[0] != r["signal_type"]:
            lab.append(s)
        spot = ((nse.get(en) or {}).get(s) or {}).get("spot")
        if spot and r.get("close_price") and abs(float(r["close_price"]) - spot) / spot > 0.01:
            cl.append(f"{s} {r['close_price']} (NSE {spot})")
    if n < 0.8 * len(rows):
        bad.append(f"{name}: only {n} of {len(rows)} stocks could be compared")
    if n_px < 0.8 * n:
        bad.append(f"{name}: price could be compared for only {n_px} of {n} stocks")
    for label, lst in (("OI total differs", oi), ("price change differs", px), ("label points the wrong way", lab), ("closing price differs", cl)):
        if lst:
            bad.append(f"{name}: {label} for {_names(lst)}")
    # Stocks NSE says moved clearly, that the page does not show at all
    if rows:
        longest = max(rows, key=lambda r: r["trading_days"])
        days = [d for d in alldays if longest["start_date"][:10] <= d <= last_day]
        have, gone = {r["symbol"] for r in rows}, []
        for s in nse.get(last_day) or {}:
            if s in have or s in skip or (known is not None and s not in known):  # e.g. index futures we do not track
                continue
            base_i = alldays.index(days[0]) - 1 if days else -1
            first = (nse.get(alldays[base_i]) or {}).get(s) if base_i >= 0 else None
            if not first or not first["near"] or (both and not first["next"]):
                continue  # no baseline: left out on purpose
            views = [(nse_total(nse, s, days, both), nse_price(nse, s, alldays[base_i], last_day))]
            if whole_series:
                views.append((nse_total(nse, s, days[1:], both), nse_price(nse, s, days[0], last_day)))
            if all(t is not None and p is not None and abs(t) > 10 and abs(p) > 1 for t, p in views):
                gone.append(s)
        if len(gone) > 3:
            bad.append(f"{name}: not shown although NSE has a clear move: {_names(gone)}")
    return bad


def compare_days(stored, nse, days, skip=frozenset()):
    """stored: {(symbol, day): row}. Every stored day in the window against NSE's file of that day."""
    off = []
    for d in days:
        for s, r in (nse.get(d) or {}).items():
            row = stored.get((s, d))
            if not row or (s, d) in skip or row.get("fut_oi_close") is None or not r["near"]:
                continue
            if abs(float(row["fut_oi_close"]) - r["near"]) / r["near"] > 0.01:
                off.append(f"{s} {d[8:]}/{d[5:7]}")
    return [f"stored OI differs from NSE on {len(off)} stock-days: {_names(off)}"] if off else []


def _nse_label(nse, sym, day, before):
    """The day's label on near + next month OI, straight from NSE. None = too close to a cut-off to argue about, or no data."""
    o, p = nse_total(nse, sym, [day], True), nse_price(nse, sym, before, day)
    if o is None or p is None or abs(abs(o) - 2.0) < 0.2 or abs(abs(p) - 0.3) < 0.15:
        return None
    if abs(o) < 2.0 or abs(p) < 0.3:
        return "NEUTRAL"
    return ("LONG_BUILDUP" if p > 0 else "SHORT_BUILDUP") if o > 0 else ("SHORT_COVERING" if p > 0 else "LONG_UNWINDING")


def compare_counts(reply, stored, nse, day):
    """Positional's streaks and series OI, counted again: from the stored rows, or in the rollover week (when the page counts on
    near + next month OI) from NSE's files."""
    from datetime import datetime
    from utils.oi_math import is_real_expiry_day
    start, bad = str(reply.get("series_start") or "")[:10], []
    roll = bool(reply.get("rollover_week") or reply.get("expiry_hold"))
    by = {}
    for (s, d), r in stored.items():
        if start <= d <= day and r.get("fut_signal"):
            by.setdefault(s, []).append((d, r["fut_signal"], float(r.get("fut_oi_chg_pct") or 0)))
    alldays, off = sorted(nse), []
    for r in reply.get("active_conviction") or []:
        rows = sorted(by.get(r["symbol"], []), reverse=True)
        if not rows:
            continue
        if roll:
            # every day the page counts must really carry that label; the day before the streak must not
            for d, _s, _o in rows[:r["consec_days"]]:
                i = alldays.index(d) if d in nse else 0
                if i == 0 or is_real_expiry_day(datetime.strptime(d, "%Y-%m-%d").date()):
                    continue
                k = _nse_label(nse, r["symbol"], d, alldays[i - 1])
                if k and k != r["signal"]:
                    off.append(f"{r['symbol']} {r['consec_days']} days ({d[8:]}/{d[5:7]} is {k.replace('_', ' ').lower()})")
                    break
            continue
        k = next((i for i, x in enumerate(rows) if x[1] != r["signal"]), len(rows))
        if k != r["consec_days"]:
            off.append(f"{r['symbol']} {r['consec_days']} days (stored {k})")
    if off:
        bad.append(f"Positional: streak differs for {_names(off)}")
    off = []
    for r in [] if roll else reply.get("series_buildup") or []:
        rows = by.get(r["symbol"], [])
        t = sum(o for _, sig, o in rows if sig == r["signal"])
        if rows and r.get("series_oi_pct") is not None and abs(t - r["series_oi_pct"]) > 0.6:
            off.append(f"{r['symbol']} {r['series_oi_pct']}% (stored {t:.1f}%)")
    if off:
        bad.append(f"Positional: series OI differs for {_names(off)}")
    return bad


def _stored(sb, first, last):
    out, i = {}, 0
    while True:
        rows = sb.from_("daily_oi_summary").select("symbol,trade_date,fut_oi_close,fut_oi_chg_pct,fut_signal").gte("trade_date", first)\
            .lte("trade_date", last).order("trade_date").order("symbol").range(i, i + 999).execute().data or []
        out.update({(r["symbol"].upper(), str(r["trade_date"])[:10]): r for r in rows})
        if len(rows) < 1000:
            return out
        i += 1000


def run_cumulative_check(sb, last, warm_only=False):
    """last: the final trading day (date). -> (status, detail) in data_quality's format. The first run after a restart reads about
    24 NSE files (a minute or two); warm_only skips instead of doing that close to the open."""
    from api.oi_buildup_period import get_oi_buildup_period
    from api.positional_intelligence import get_positional_intelligence
    from services.data_quality import FAIL, OK, WARN
    from utils.corp_action import flagged_days
    day = last.isoformat()
    days = trading_days(day, 28)  # the longest series is about 25 days, plus the day before it
    if warm_only and sum(d in _NSE for d in days) < len(days):
        return OK, "totals check skipped before the open: NSE files not read yet since the last restart"
    nse, missing = {}, []
    for d in days:
        r = nse_day(d) or nse_day(d)
        if r:
            nse[d] = r
        else:
            missing.append(d)
    if day in missing:
        return WARN, f"NSE F&O file for {last:%d %b} is not out yet, totals could not be checked"
    if missing:
        return WARN, f"NSE F&O file missing for {_names(missing)}, totals could not be checked"
    flags = flagged_days(sb)
    ca = frozenset(s for s, d in flags if d in nse)
    stored = _stored(sb, days[0], day)
    # Stored figures before a split or bonus were rescaled to the new share count; NSE's old files were not
    rescaled = frozenset((s, d) for s, ex in flags for d in days if d <= ex)
    bad = compare_days(stored, nse, days[1:], rescaled)
    known = {s for s, d in stored if d == day}
    for name in ("weekly", "monthly"):
        bad += compare_period(get_oi_buildup_period(sb, name, everything=True), nse, day, name.capitalize(), ca, known)
    pos = get_positional_intelligence()
    if str(pos.get("date") or "")[:10] <= day:
        bad += compare_counts(pos, stored, nse, str(pos["date"])[:10])
    if bad:
        return FAIL, " | ".join(bad)
    return OK, f"weekly, monthly and positional totals match NSE for {last:%d %b} ({len(days) - 1} days, {len(nse[day])} names)"
