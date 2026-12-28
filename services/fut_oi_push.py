"""Futures OI build alerts (Dec 12 2026, opt-in per device: signal FUT_OI_BUILD, own minimum % per device).
For every stock/index future, compares today's live futures OI with the previous session's last live reading (same
source on both sides, so no bias), summing the two nearest expiries present on both days so a roll doesn't distort it.
When OI has moved by a level (3 / 5 / 10 / 15 / 20 / 30 %) one alert goes out, once per level per stock per day, to the devices whose
minimum is at or below that level. Tagged by the four quadrants: Long build-up / Short build-up (OI up), Short covering / Long unwinding (OI down). Reads saved data only;
the 5-minute capture and Stealth jobs are untouched. Newly listed F&O stocks are left out for their first month."""
from datetime import datetime, timezone, timedelta

LEVELS = [3, 5, 10, 15, 20, 30]
_S = {"day": None, "base": None, "prev_px": None}


def _fut_rows_at(sb, ts):
    rows, off = [], 0
    while True:
        b = sb.from_("oi_snapshots").select("symbol,expiry,oi").eq("option_type", "FUT").eq("timestamp", ts).range(off, off + 999).execute().data or []
        rows.extend(b)
        if len(b) < 1000:
            break
        off += 1000
    out = {}
    for r in rows:
        if r.get("oi") is not None:
            out.setdefault(r["symbol"], {})[str(r["expiry"])] = float(r["oi"])
    return out


def _latest_fut_ts(sb, before=None):
    q = sb.from_("oi_snapshots").select("timestamp").eq("option_type", "FUT")
    if before:
        q = q.lt("timestamp", before)
    d = q.order("timestamp", desc=True).limit(1).execute().data
    return d[0]["timestamp"] if d else None


def run_fut_oi_check(sb=None):
    try:
        if sb is None:
            from utils.db import get_supabase
            sb = get_supabase()
        now_ist = datetime.now(timezone.utc) + timedelta(minutes=330)
        day = now_ist.date().isoformat()
        if _S["day"] != day:
            _S.update({"day": day, "base": None, "prev_px": None})
        # Dec 16 2026: enabled_signals is a jsonb column, so the old .contains([...]) filter sent an array literal the database rejected
        # ("Token FUT_OI_BUILD is invalid") and this job failed silently every 3 minutes. Check the saved lists here instead.
        _subs = sb.from_("push_subscriptions").select("enabled_signals").eq("enabled", True).limit(2000).execute().data or []
        if not any("FUT_OI_BUILD" in (r.get("enabled_signals") or []) for r in _subs):
            return 0
        day_start_utc = (datetime.strptime(day, "%Y-%m-%d") - timedelta(minutes=330)).replace(tzinfo=timezone.utc)
        if _S["base"] is None:
            bts = _latest_fut_ts(sb, before=day_start_utc.isoformat())
            if not bts:
                return 0
            _S["base"] = _fut_rows_at(sb, bts)
            from services.corp_actions import day_factors
            for _s, _f in day_factors(sb, day).items():  # yesterday's OI in today's share size
                if _s in _S["base"]:
                    _S["base"][_s] = {e: v * _f for e, v in _S["base"][_s].items()}
            pxs = {}
            last = sb.from_("daily_oi_summary").select("trade_date").lt("trade_date", day).order("trade_date", desc=True).limit(1).execute().data
            if last:
                for r in sb.from_("daily_oi_summary").select("symbol,close_price").eq("trade_date", last[0]["trade_date"]).limit(1000).execute().data or []:
                    if r.get("close_price"):
                        pxs[r["symbol"]] = float(r["close_price"])
            _S["prev_px"] = pxs
        nts = _latest_fut_ts(sb)
        if not nts or datetime.fromisoformat(str(nts).replace("Z", "+00:00")) < day_start_utc:
            return 0
        now_rows = _fut_rows_at(sb, nts)
        cmp = {}
        for r in sb.from_("cmp_prices").select("symbol,cmp,timestamp").gte("timestamp", (datetime.fromisoformat(str(nts).replace("Z", "+00:00")) - timedelta(minutes=12)).isoformat()).order("timestamp", desc=True).limit(1500).execute().data or []:
            cmp.setdefault(r["symbol"], float(r["cmp"]) if r.get("cmp") else None)
        try:
            from utils.new_listing import young_symbols
            young = young_symbols(sb)
        except Exception:
            young = frozenset()
        sent = {x["event_key"] for x in (sb.from_("stealth_push_sent").select("event_key").like("event_key", f"futoi|{day}|%").limit(5000).execute().data or [])}
        from api.push_notifications import broadcast_alert
        fired = 0
        for sym, cur in now_rows.items():
            base = _S["base"].get(sym)
            if not base or sym in young:
                continue
            common = sorted(set(cur) & set(base))[:2]
            if not common:
                continue
            b = sum(base[e] for e in common)
            c = sum(cur[e] for e in common)
            if b <= 0:
                continue
            pct = (c / b - 1) * 100
            up = pct >= 0
            crossed = [L for L in LEVELS if abs(pct) >= L]
            if not crossed:
                continue
            top = crossed[-1]
            tag = "U" if up else "D"
            if f"futoi|{day}|{sym}|{tag}{top}" in sent:
                continue
            for L in crossed:   # mark every level up to the top, so a jump from 2% to 12% sends one alert, not three
                k = f"futoi|{day}|{sym}|{tag}{L}"
                if k not in sent:
                    try:
                        sb.from_("stealth_push_sent").insert({"event_key": k}).execute()
                    except Exception:
                        pass
                    sent.add(k)
            px, ppx = cmp.get(sym), _S["prev_px"].get(sym)
            pchg = (px / ppx - 1) * 100 if px and ppx else None
            if pchg is None:
                quad, label = None, ""
            elif abs(pchg) <= 0.2:
                quad, label = None, "OI up, price flat" if up else "OI down, price flat"
            elif up:
                quad, label = ("LB", "Long build-up") if pchg > 0 else ("SB", "Short build-up")
            else:
                quad, label = ("SC", "Short covering") if pchg > 0 else ("LU", "Long unwinding")
            broadcast_alert(sb, {"symbol": sym, "signal": "FUT_OI_BUILD", "oiPct": round(pct, 1), "tier": top,
                                 "ltp": px, "priceChg": pchg, "label": label, "quad": quad,
                                 "message": f"{sym} futures OI {'up' if up else 'down'} {abs(pct):.1f}% today", "url": "/positional"})
            fired += 1
        if fired:
            print(f"[FutOI] announced {fired}")
        return fired
    except Exception as e:
        print(f"[FutOI] check failed: {e}")
        return 0
