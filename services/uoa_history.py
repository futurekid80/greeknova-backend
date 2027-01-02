"""Jan 2 2027: how steady each UOA signal was through the day.

snapshot_count = the day's updates in which the contract showed the same signal as now, persistence_pct = that out of all updates so far.
Updates this server worked out live are remembered. What it did not see (after a restart, or an older date) is worked out again from the
saved 5-minute data, for the listed contracts only, once."""
import threading
from bisect import bisect_right
from datetime import datetime, timedelta, timezone

_lock = threading.Lock()
_days: dict = {}        # day -> {"live": {update: {contract: signal}}, "past": {contract: {update: signal}}, "upto": {contract: last update}}
MISSED_OK = 0.1         # a few updates missed live are ignored; more than this and the contract is worked out from the saved data


def _dt(ts):
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(timezone.utc)


def _pages(make):
    out, i = [], 0
    while True:
        rows = make().range(i, i + 999).execute().data or []
        out += rows
        if len(rows) < 1000:
            return out
        i += 1000


def day_updates(sb, day):
    """Times of the day's 5-minute updates (NIFTY future: one row per expiry each time)."""
    rows = sb.from_("oi_snapshots").select("timestamp").eq("symbol", "NIFTY").eq("option_type", "FUT")\
        .gte("timestamp", f"{day}T00:00:00+00:00").lt("timestamp", f"{day}T23:59:59+00:00").order("timestamp").limit(1000).execute().data or []
    return sorted({_dt(r["timestamp"]) for r in rows})


def _at(times, t):
    """Index of the row that belongs to the update at t: the latest from 4 minutes before to 30 seconds after, else None."""
    i = bisect_right(times, t + timedelta(seconds=30)) - 1
    return i if i >= 0 and times[i] >= t - timedelta(minutes=4) else None


def replay(rows, prices, updates, ts_open):
    """One contract's rows of the day + its stock's prices [(time, price)] -> {update: signal} with the page's own rules."""
    from api.uoa import classify_contract
    rows = sorted(rows, key=lambda r: r["t"])
    times, ptimes = [r["t"] for r in rows], [p[0] for p in prices]
    highs, h = [], 0
    for _, p in prices:
        h = max(h, p)
        highs.append(h)
    o = _at(times, ts_open)
    out = {}
    if o is None:
        return out
    for u in updates:
        n, b = _at(times, u), _at(times, u - timedelta(minutes=30))
        k = bisect_right(ptimes, u + timedelta(seconds=30)) - 1
        if n is None or b is None:
            continue
        r, b, op = rows[n], rows[b], rows[o]
        c = classify_contract(r["option_type"], r["strike"], prices[k][1] if k >= 0 else 0, highs[k] if k >= 0 else 0, r["oi"] or 0,
                              r["volume"] or 0, r["last_price"] or 0, op["last_price"] or 0, op["volume"] or 0, b["oi"] or 0, b["volume"] or 0)
        if c:
            out[u] = c["signal_type"]
    return out


def _from_saved(sb, day, ts_open, sigs, updates):
    """{contract: {update: signal}} for the given signals, from the saved 5-minute rows."""
    lo, hi = f"{day}T00:00:00+00:00", f"{day}T23:59:59+00:00"
    by, px = {}, {}
    for i in range(0, len(sigs), 40):
        part = sigs[i:i + 40]
        names, syms = sorted({s["tradingsymbol"] for s in part}), sorted({s["symbol"] for s in part})
        for r in _pages(lambda: sb.from_("oi_snapshots").select("id,timestamp,tradingsymbol,option_type,strike,oi,volume,last_price")
                        .in_("symbol", syms).in_("tradingsymbol", names).gte("timestamp", lo).lt("timestamp", hi).order("timestamp").order("id")):
            r["t"] = _dt(r["timestamp"])
            by.setdefault(r["tradingsymbol"], []).append(r)
    syms = sorted({s["symbol"] for s in sigs})
    for i in range(0, len(syms), 40):
        for r in _pages(lambda: sb.from_("cmp_prices").select("id,timestamp,symbol,cmp").in_("symbol", syms[i:i + 40])
                        .gte("timestamp", lo).lt("timestamp", hi).order("timestamp").order("id")):
            px.setdefault(r["symbol"], []).append((_dt(r["timestamp"]), float(r["cmp"] or 0)))
    return {s["tradingsymbol"]: replay(by.get(s["tradingsymbol"], []), sorted(px.get(s["symbol"], [])), updates, ts_open) for s in sigs}


def add_persistence(sb, day, ts_open, ts_new, sigs):
    """Fills snapshot_count, persistence_pct and first_seen on every signal. Returns the number of updates in the day so far."""
    try:
        updates = [u for u in day_updates(sb, day) if u <= _dt(ts_new) + timedelta(seconds=60)]
    except Exception as e:
        print(f"[UOA] day's updates could not be read: {e}")
        updates = []
    now = _dt(ts_new)
    if not updates or abs(updates[-1] - now) > timedelta(seconds=60):
        updates.append(now)
    now = updates[-1]
    with _lock:
        for old in sorted(_days)[:-4]:
            if old != day:
                del _days[old]
        st = _days.setdefault(day, {"live": {}, "past": {}, "upto": {}})
        st["live"][now] = {s["tradingsymbol"]: s["signal_type"] for s in sigs}
        unseen = [u for u in updates if u not in st["live"]]
        need = [s for s in sigs if sum(u > st["upto"].get(s["tradingsymbol"], datetime.min.replace(tzinfo=timezone.utc)) for u in unseen)
                > MISSED_OK * len(updates)]
        if need:
            try:
                st["past"].update(_from_saved(sb, day, _dt(ts_open), need, updates))
                st["upto"].update({s["tradingsymbol"]: now for s in need})
                print(f"[UOA] persistence worked out from saved data for {len(need)} contracts on {day}")
            except Exception as e:
                print(f"[UOA] persistence could not be worked out: {e}")
        for s in sigs:
            k, past = s["tradingsymbol"], st["past"].get(s["tradingsymbol"], {})
            hit = [u for u in updates if (st["live"][u].get(k) if u in st["live"] else past.get(u)) == s["signal_type"]]
            s["snapshot_count"] = len(hit)
            s["persistence_pct"] = round(len(hit) / len(updates) * 100)
            s["first_seen"] = (hit[0] if hit else now).isoformat()
    return len(updates)


_usual: dict = {}       # (day, update minute) -> {contract: average volume by this time on past days, or None}
WEEKLY = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"}   # volume grows with every day of an index expiry, so "usual" means little


def _past_days(day):
    """Up to 5 trading days before `day`, all in the same monthly series (older volume belongs to a far-month contract)."""
    from utils.market_calendar import get_prev_trading_day
    from utils.oi_math import is_real_expiry_day
    d, out = datetime.fromisoformat(day).date(), []
    for _ in range(5):
        d = get_prev_trading_day(d)
        if is_real_expiry_day(d):
            break
        out.append(d)
    return out


def add_usual_volume(sb, day, ts_new, sigs):
    """Jan 2 2027: vol_x_usual = the contract's volume today against its own average by the same time on the past days of this series
    (2 to 5 days). Stocks only, for information: it is not in the score (tested on 39 updates: it did not make the signals any better)."""
    for s in sigs:
        s["vol_x_usual"], s["usual_days"] = None, None
    try:
        days, now = _past_days(day), _dt(ts_new)
        want = [s for s in sigs if s["symbol"] not in WEEKLY]
        if len(days) < 2 or not want:
            return
        key = (day, now.strftime("%H:%M"))
        known = _usual.setdefault(key, {})
        names = sorted({(s["symbol"], s["tradingsymbol"]) for s in want if s["tradingsymbol"] not in known})
        got: dict = {}
        for d in days if names else []:
            end = datetime.combine(d, now.time(), tzinfo=timezone.utc)
            for i in range(0, len(names), 80):
                part = names[i:i + 80]
                rows = sb.from_("oi_snapshots").select("timestamp,tradingsymbol,volume").in_("symbol", sorted({a for a, _ in part}))\
                    .in_("tradingsymbol", [b for _, b in part]).gt("timestamp", (end - timedelta(minutes=5)).isoformat())\
                    .lte("timestamp", (end + timedelta(seconds=30)).isoformat()).order("timestamp").limit(1000).execute().data or []
                for r in rows:
                    got.setdefault(r["tradingsymbol"], {})[d] = r["volume"] or 0
        for _, n in names:
            v = list(got.get(n, {}).values())
            known[n] = (sum(v) / len(v), len(v)) if len(v) >= 2 and sum(v) > 0 else None
        for s in want:
            u = known.get(s["tradingsymbol"])
            if u:
                s["vol_x_usual"], s["usual_days"] = round((s["volume"] or 0) / u[0], 1), u[1]
        for k in sorted(_usual)[:-6]:
            _usual.pop(k, None)
    except Exception as e:
        print(f"[UOA] usual volume could not be worked out: {e}")
