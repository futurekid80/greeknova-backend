"""Day High / Day Low break alerts (Dec 12 2026, opt-in per device: signals DAY_HIGH_BREAK / DAY_LOW_BREAK).
After 9:45 IST, the FIRST time a stock's latest price goes above the highest (or below the lowest) of the day's earlier
5-minute readings, one alert is sent; never again for that stock/direction that day. Runs as its own job and only reads
cmp_prices -- the 5-minute capture is untouched. Readings are 5-minute samples, not every tick."""
from datetime import datetime, timezone, timedelta

_STATE = {"day": None, "hi": {}, "lo": {}, "last_ts": None}


def _ist_now():
    return datetime.now(timezone.utc) + timedelta(minutes=330)


def _load_rows(sb, since_iso):
    rows, off = [], 0
    while True:
        b = sb.from_("cmp_prices").select("symbol,cmp,timestamp").gt("timestamp", since_iso).order("timestamp").range(off, off + 999).execute().data or []
        rows.extend(b)
        if len(b) < 1000:
            break
        off += 1000
    return rows


def run_day_break_check(sb=None):
    try:
        if sb is None:
            from utils.db import get_supabase
            sb = get_supabase()
        now = _ist_now()
        day = now.date().isoformat()
        if _STATE["day"] != day:
            _STATE.update({"day": day, "hi": {}, "lo": {}, "last_ts": None})
        # nobody opted in -> nothing to do
        # Dec 16 2026: enabled_signals is jsonb; the old .contains([...]) filter was rejected by the database and this job failed every 3 minutes.
        _subs = sb.from_("push_subscriptions").select("enabled_signals").eq("enabled", True).limit(2000).execute().data or []
        on = any("DAY_HIGH_BREAK" in (r.get("enabled_signals") or []) for r in _subs)
        on2 = any("DAY_LOW_BREAK" in (r.get("enabled_signals") or []) for r in _subs)
        if not on and not on2:
            return 0
        day_start_utc = (datetime.strptime(day, "%Y-%m-%d") - timedelta(minutes=330)).replace(tzinfo=timezone.utc)
        since = _STATE["last_ts"] or day_start_utc.isoformat()
        rows = _load_rows(sb, since)
        if not rows:
            return 0
        from collections import defaultdict
        by_ts = defaultdict(dict)
        for r in rows:
            if r.get("cmp"):
                by_ts[r["timestamp"]][r["symbol"]] = float(r["cmp"])
        sent_keys = {x["event_key"] for x in (sb.from_("stealth_push_sent").select("event_key").like("event_key", f"daybreak|{day}|%").execute().data or [])}
        from api.push_notifications import broadcast_alert
        newest = max(by_ts)
        fired = 0
        minutes_ist = now.hour * 60 + now.minute
        for ts in sorted(by_ts):
            ts_dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            tmin = (ts_dt + timedelta(minutes=330)).hour * 60 + (ts_dt + timedelta(minutes=330)).minute
            for sym, px in by_ts[ts].items():
                hi, lo = _STATE["hi"].get(sym), _STATE["lo"].get(sym)
                if tmin >= 9 * 60 + 45 and minutes_ist <= 15 * 60 + 40 and ts == newest:  # only ever alert on the newest reading
                    for kind, hit, ref, word in (("HIGH", hi is not None and px > hi, hi, "above"), ("LOW", lo is not None and px < lo, lo, "below")):
                        key = f"daybreak|{day}|{sym}|{kind}"
                        if hit and key not in sent_keys:
                            try:
                                sb.from_("stealth_push_sent").insert({"event_key": key}).execute()
                            except Exception:
                                continue
                            sent_keys.add(key)
                            broadcast_alert(sb, {
                                "signal": f"DAY_{kind}_BREAK", "symbol": sym, "ltp": px,
                                "message": f"{sym} moved {word} the day's {'high' if kind == 'HIGH' else 'low'} so far (₹{ref:,.1f})",
                                "url": "/jungle",
                            })
                            fired += 1
                _STATE["hi"][sym] = px if hi is None else max(hi, px)
                _STATE["lo"][sym] = px if lo is None else min(lo, px)
        _STATE["last_ts"] = newest
        if fired:
            print(f"[DayBreak] announced {fired}")
        return fired
    except Exception as e:
        print(f"[DayBreak] check failed: {e}")
        return 0
