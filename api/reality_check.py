"""Reality check (Jan 1 2027, PREVIEW, owner only until its wording is approved).
For one option contract: how far the stock has to move just to hold the premium, what waiting can cost, and what the
stored data says around it. Facts and arithmetic on data already stored -- no forecast, no suggestion, no Kite calls.
Reads only: oi_snapshots (3 snapshots of one symbol), spot_daily_bars, iv_history, wolves_fresh_events."""
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from services.stealth_baseline import (_b76, _expiry_dt, _ts, _years_to, activity_v2, forward_map, implied_vol_fwd,
                                       iv_change_fwd)
from utils.db import get_supabase

router = APIRouter()
IST = timedelta(hours=5, minutes=30)
INDICES = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX"}
WAIT_DAYS = 3
THIN_VALUE = 1e7            # a contract that traded under Rs 1 crore on both days: its price may be old
USUAL_IV_MIN_DAYS = 10
RECORD_AS_OF = "2026-12-30"
# Next-day result of each Wolves event against the average F&O stock of the same day, 16 Oct - 30 Dec 2026 (closing
# prices). None of them stood clear of chance, so the card says "about the same"; only the number of cases is shown.
RECORD = {
    ("Bullish", "ADX Cross 25", "Hourly"): 740, ("Bullish", "ADX Cross 25", "Daily"): 147,
    ("Bullish", "ADX Cross 25", "Weekly"): 103, ("Bullish", "ADX Cross 25", "Monthly"): 46,
    ("Bullish", "RSI 60 Breakout", "Hourly"): 2990, ("Bullish", "RSI 60 Breakout", "Daily"): 580,
    ("Bullish", "RSI 60 Breakout", "Weekly"): 410, ("Bullish", "RSI 60 Breakout", "Monthly"): 514,
    ("Bullish", "BB Upper Breakout", "Hourly"): 879, ("Bullish", "BB Upper Breakout", "Daily"): 272,
    ("Bullish", "BB Upper Breakout", "Weekly"): 113, ("Bullish", "BB Upper Breakout", "Monthly"): 57,
    ("Bullish", "BB Compression Breakout", "Hourly"): 1519, ("Bullish", "BB Compression Breakout", "Daily"): 130,
    ("Bullish", "BB Compression Breakout", "Weekly"): 150, ("Bullish", "BB Compression Breakout", "Monthly"): 224,
    ("Bullish", "Grandfather-Father-Son Exit", "Daily"): 147,
    ("Bearish", "ADX Cross 25", "Hourly"): 497, ("Bearish", "ADX Cross 25", "Daily"): 93,
    ("Bearish", "ADX Cross 25", "Weekly"): 137,
    ("Bearish", "RSI 40 Breakdown", "Hourly"): 2726, ("Bearish", "RSI 40 Breakdown", "Daily"): 429,
    ("Bearish", "RSI 40 Breakdown", "Weekly"): 334, ("Bearish", "RSI 40 Breakdown", "Monthly"): 212,
    ("Bearish", "BB Lower Breakdown", "Hourly"): 484, ("Bearish", "BB Lower Breakdown", "Daily"): 147,
    ("Bearish", "BB Lower Breakdown", "Weekly"): 56,
    ("Bearish", "BB Compression Breakdown", "Hourly"): 1444, ("Bearish", "BB Compression Breakdown", "Daily"): 163,
    ("Bearish", "BB Compression Breakdown", "Weekly"): 126, ("Bearish", "BB Compression Breakdown", "Monthly"): 73,
}
WRITER_INDICES = {"NIFTY": 65, "BANKNIFTY": 30}      # lot size if Zerodha's list has not been read yet
HEDGE_GAP = 0.02            # the bought option sits about 2% of the index beyond the sold one
# Jan 2 2027: recorded option prices, 26 May 2026 - 1 Jan 2027, after costs, % of the index. weeks: at-the-money call and put sold on
# the first day of each weekly expiry and held to it, alone and with a call and put about 2.5% away bought. day: sold at the open,
# bought back at 3:15 pm.
INDEX_RECORD = {
    "NIFTY": {"from": "2026-05-26", "to": "2027-01-01", "day": {"n": 138, "won": 62, "avg": -0.03, "worst": -1.1},
              "weeks": {"n": 31, "naked": {"avg": -0.08, "worst": -4.1}, "hedged": {"avg": -0.07, "worst": -1.6}, "helped": 4}},
    "BANKNIFTY": {"from": "2026-05-26", "to": "2027-01-01", "day": {"n": 136, "won": 62, "avg": -0.03, "worst": -1.6}},
}
_CACHE: dict = {}


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _snapshot_times(sb):
    """(latest, about an hour earlier, last one of the previous session). NIFTY rows are saved last, so a time that
    has them is a complete update."""
    def one(before=None):
        q = sb.from_("oi_snapshots").select("timestamp").eq("symbol", "NIFTY").eq("option_type", "FUT")
        if before:
            q = q.lt("timestamp", before)
        d = q.order("timestamp", desc=True).limit(1).execute().data or []
        return d[0]["timestamp"] if d else None
    now = one()
    if not now:
        return None, None, None
    day = (_ts(now) + IST).date()
    start = (datetime(day.year, day.month, day.day) - IST).isoformat() + "+00:00"
    prev = one(start)
    hour = one((_ts(now) - timedelta(minutes=58)).isoformat())
    if hour and hour < start:
        hour = None                  # under an hour into the session
    return now, hour, prev


def _rows(sb, symbol, ts):
    if not ts:
        return []
    return (sb.from_("oi_snapshots").select("symbol,tradingsymbol,strike,option_type,expiry,oi,volume,last_price")
            .eq("symbol", symbol).eq("timestamp", ts).limit(1000).execute().data or [])


def _move_needed(is_call, fwd, k, t_later, iv, prem):
    """Points the stock has to go the option's way for it to be worth `prem` again at t_later. 0 = none."""
    sign = 1 if is_call else -1
    if _b76(fwd, k, t_later, iv, is_call) >= prem:
        return 0.0
    lo, hi = 0.0, fwd * 0.5
    if _b76(fwd + sign * hi, k, t_later, iv, is_call) < prem:
        return None
    for _ in range(50):
        m = (lo + hi) / 2
        if _b76(fwd + sign * m, k, t_later, iv, is_call) < prem:
            lo = m
        else:
            hi = m
    return hi


def _levels(is_call, spot, path, bars, signal):
    """Which highs (calls) or lows (puts) has the price crossed? path: today's [(datetime IST, price)], 5-minute prices.
    With a signal today, the hour and day levels are those standing when it came, so 'crossed' means crossed after it."""
    beyond = (lambda p, l: p > l) if is_call else (lambda p, l: p < l)
    best = max if is_call else min
    word = "high" if is_call else "low"
    out = []
    if path:
        cut = None
        if signal:
            try:
                h, m = int(str(signal["first_seen"])[:2]), int(str(signal["first_seen"])[3:5])
                cut = path[0][0].replace(hour=h, minute=m, second=59)
            except (ValueError, TypeError):
                cut = None
            if cut and (not [1 for t, _ in path if t <= cut] or (h, m) < (9, 20)):
                cut = None
        if cut:
            bef, aft = [x for x in path if x[0] <= cut], [x for x in path if x[0] > cut]
            hour = [p for t, p in bef if t > cut - timedelta(minutes=61)]
            sets = [(f"Hour {word}", best(hour) if hour else None, aft), (f"Day {word}", best(p for _, p in bef), aft)]
        else:
            last = path[-1][0]
            mins = last.hour * 60 + last.minute - 555
            start = 555 + 60 * (mins // 60 - 1)                 # the last full hour, counted from 9:15
            hour = [(t, p) for t, p in path if start <= t.hour * 60 + t.minute < start + 60] if mins >= 60 else []
            sets = [(f"Last hour's {word}", best(p for _, p in hour) if hour else None, [x for x in path if hour and x[0] > hour[-1][0]]),
                    (f"Day {word}", best(p for _, p in path[:-1]) if len(path) > 1 else None, path[-1:])]
        for name, lv, aft in sets:
            if lv is None:
                continue
            t = next((t for t, p in aft if beyond(p, lv)), None)
            out.append({"name": name, "level": lv, "crossed_at": t.strftime("%H:%M") if t else None,
                        "beyond": beyond(spot, lv), "points": abs(spot - lv)})
        since = cut.strftime("%H:%M") if cut else None
    else:
        since = None
    col = "high" if is_call else "low"
    if bars:
        lv = _f(bars[0].get(col))
        if lv:
            out.append({"name": f"Previous day {word}", "level": lv, "crossed_at": None, "beyond": beyond(spot, lv), "points": abs(spot - lv)})
        wk = lambda d: datetime.fromisoformat(str(d)[:10]).isocalendar()[:2]
        cur = (path[-1][0] if path else datetime.fromisoformat(str(bars[0]["trade_date"])[:10])).isocalendar()[:2]
        older = [b for b in bars if wk(b["trade_date"]) < cur]
        pw = [_f(b[col]) for b in older if wk(b["trade_date"]) == wk(older[0]["trade_date"]) and _f(b.get(col))]
        if pw:
            lv = best(pw)
            out.append({"name": f"Previous week {word}", "level": lv, "crossed_at": None, "beyond": beyond(spot, lv), "points": abs(spot - lv)})
    return {"since": since, "rows": out, "beyond": sum(1 for x in out if x["beyond"])} if out else None


def _writer(is_call, spot, k, prem, F, T, iv, bars, rng, results, n):
    """The same option seen by someone who sold it: room to the strike, what standing still earns, what goes wrong.
    bars: completed daily bars, newest first (up to a year)."""
    sign = 1 if is_call else -1
    room = sign * (k - spot)
    w = {"room_points": room, "room_pct": room / spot * 100, "room_days": room / rng if rng else None, "results": results}
    val = lambda f: _b76(f, k, T, iv, is_call)
    if iv:
        wait = WAIT_DAYS if T * 365 > WAIT_DAYS + 1 else 1
        w["wait_days"] = wait
        w["still_1d"] = prem - _b76(F, k, T - 1 / 365, iv, is_call)
        w["still_wait"] = prem - _b76(F, k, T - wait / 365, iv, is_call)
        if rng:
            w["normal_day_against"] = prem - val(F + sign * rng)
    b = [x for x in reversed(bars) if _f(x.get("high")) and _f(x.get("low")) and _f(x.get("close"))]
    c = [_f(x["close"]) for x in b]
    if len(c) >= 21:
        # priced-in daily move against what the stock has really done, both as an average close-to-close move
        if iv:
            w["priced_move"] = spot * iv * (1 / 252) ** 0.5 * 0.798
        w["actual_move"] = sum(abs(c[i] / c[i - 1] - 1) for i in range(len(c) - 20, len(c))) / 20 * spot
    if len(c) >= 60:
        moves = [sign * (c[i] / c[i - 1] - 1) for i in range(1, len(c))]
        worst = max(moves)
        w["worst_day_pct"] = sign * worst * 100
        if iv and worst > 0:
            w["worst_day_against"] = prem - val(F * (1 + sign * worst))
        if room > 0 and len(c) >= n + 60:
            need = room / spot
            hit = tot = 0
            for i in range(len(c) - n):
                nxt = b[i + 1:i + 1 + n]
                far = max(_f(x["high"]) / c[i] - 1 for x in nxt) if is_call else max(1 - _f(x["low"]) / c[i] for x in nxt)
                tot += 1
                hit += far >= need
            w["reach"] = {"hit": hit, "of": tot, "days": n}
    return w


def _hedge(symbol, is_call, spot, k, prem, F, T, iv, chain, bars, rng, n):
    """The sold index option alone, and with one further out bought against it. Everything in points per unit; `lot` units in a lot.
    chain: {strike: price} of the same expiry and type."""
    from services.fno_universe import LOT_SIZES
    sign = 1 if is_call else -1
    beyond = [x for x, p in chain.items() if p and sign * (x - k) >= 0.005 * spot and p < prem]
    if not beyond or not iv:
        return None
    hk = min(beyond, key=lambda x: abs(sign * (x - k) - HEDGE_GAP * spot))
    hp = chain[hk]
    hiv = implied_vol_fwd(hp, F, hk, T, is_call) or iv
    width = abs(hk - k)
    short = lambda f, t: prem - _b76(f, k, t, iv, is_call)
    both = lambda f, t: short(f, t) + _b76(f, hk, t, hiv, is_call) - hp
    rows = [{"key": "still", "naked": short(F, T - 1 / 365), "hedged": both(F, T - 1 / 365)}]
    if rng:
        rows.append({"key": "normal_day", "points": rng, "naked": short(F + sign * rng, T), "hedged": both(F + sign * rng, T)})
    c = [_f(x["close"]) for x in reversed(bars) if _f(x.get("close"))]
    if len(c) >= n + 60:
        move = max(sign * (c[i + n] / c[i] - 1) for i in range(len(c) - n))
        i = max(range(len(c) - n), key=lambda i: sign * (c[i + n] / c[i] - 1))
        d = [str(x["trade_date"])[:10] for x in reversed(bars) if _f(x.get("close"))]
        if move > 0:
            past = max(0.0, sign * (spot * (1 + sign * move) - k))
            rows.append({"key": "worst_hold", "days": n, "pct": sign * move * 100, "from": d[i], "to": d[i + n],
                         "naked": prem - past, "hedged": prem - hp - min(width, past)})
    return {"strike": hk, "premium": hp, "net": prem - hp, "max_loss": width - (prem - hp),
            "lot": LOT_SIZES.get(symbol) or WRITER_INDICES[symbol], "rows": rows}


def build(symbol, opt_type="CE", strike=None, sb=None, view="buyer"):
    sb = sb or get_supabase()
    symbol = symbol.upper().strip()
    opt_type = "PE" if str(opt_type).upper() == "PE" else "CE"
    index = symbol in INDICES
    if index and (view != "writer" or symbol not in WRITER_INDICES):
        return {"error": "Nifty and Bank Nifty are in the option writer view only." if symbol in WRITER_INDICES else "Stocks, Nifty and Bank Nifty only for now."}
    now, hour, prev = _snapshot_times(sb)
    if not now:
        return {"error": "No market data yet."}
    writer = view == "writer"
    key = (now, symbol, opt_type, strike, writer)
    if key in _CACHE:
        return _CACHE[key]
    R = {"now": _rows(sb, symbol, now), "hour": _rows(sb, symbol, hour), "prev": _rows(sb, symbol, prev)}
    is_call = opt_type == "CE"
    exps = sorted({str(r["expiry"])[:10] for r in R["now"] if r["option_type"] in ("CE", "PE") and r.get("last_price")})
    exps = [e for e in exps if _years_to(e, now) * 365 > 1.5]
    if not exps:
        return {"error": f"No option prices stored for {symbol}."}
    exp = exps[0]
    fut = lambda rows: {str(r["expiry"])[:10]: r for r in rows if r["option_type"] == "FUT" and _f(r.get("last_price"))}
    fn, fp = fut(R["now"]), fut(R["prev"])
    cmp_row = (sb.from_("cmp_prices").select("cmp,timestamp").eq("symbol", symbol).order("timestamp", desc=True)
               .limit(1).execute().data or [{}])[0]
    spot = _f(cmp_row.get("cmp"))
    if not spot:
        return {"error": f"No price stored for {symbol}."}

    def fwd_of(rows, ts):
        """Forward from call/put parity near the money; the month's future when a pair is missing."""
        f = fut(rows).get(exp)
        base = _f(f["last_price"]) if f else spot
        return forward_map(rows, {symbol: base}, ts).get((symbol, exp)) or base
    F = fwd_of(R["now"], now)
    pick = lambda rows: {_f(r["strike"]): r for r in rows if r["option_type"] == opt_type and str(r["expiry"])[:10] == exp}
    cn, ch, cp = pick(R["now"]), pick(R["hour"]), pick(R["prev"])
    priced = [k for k, r in cn.items() if _f(r.get("last_price"))]
    near = sorted(priced, key=lambda k: abs(k - spot))[:11]
    if not near:
        return {"error": f"No option prices stored for {symbol}."}
    if strike is not None and _f(strike) not in priced:
        return {"error": "That strike has no price stored."}
    added = lambda k: (cn[k].get("oi") or 0) - ((cp.get(k) or {}).get("oi") or 0)
    # no strike asked for: the near strike where most open interest was added today, else the nearest one
    k = _f(strike) if strike is not None else max(near[:9], key=added)
    if strike is None and added(k) <= 0:
        k = near[0]
    if strike is None and writer:
        # seller's view opens on the out-of-the-money strike holding the most open interest
        otm = [x for x in priced if (x > spot if is_call else x < spot) and abs(x / spot - 1) < (0.025 if index else 0.15)]
        if otm:
            k = max(otm, key=lambda x: cn[x].get("oi") or 0)
            near = sorted(otm, key=lambda x: abs(x - spot))[:12 if not index else None]
    row = cn[k]
    prem = _f(row["last_price"])
    T = _years_to(exp, now)
    iv = implied_vol_fwd(prem, F, k, T, is_call)
    out = {"symbol": symbol, "strike": k, "option_type": opt_type, "expiry": exp, "as_of": now, "spot": spot,
           "premium": prem, "days_left": round(T * 365, 1), "strikes": sorted(near), "preview": True}

    # what it takes
    if iv:
        wait = WAIT_DAYS if T * 365 > WAIT_DAYS + 1 else 1
        t1, tw = T - 1 / 365, T - wait / 365
        usual = None
        hist = (sb.from_("iv_history").select("trade_date,expiry,atm_iv").eq("symbol", symbol)
                .lt("trade_date", (_ts(now) + IST).date().isoformat()).order("trade_date", desc=True).limit(26).execute().data or [])
        vals = [_f(h["atm_iv"]) for h in hist if _f(h.get("atm_iv")) and
                (_expiry_dt(h["expiry"]) - _expiry_dt(h["trade_date"])).days >= 7][:20]
        if len(vals) >= USUAL_IV_MIN_DAYS:
            usual = sum(vals) / len(vals)
        sign = 1 if is_call else -1
        need = _move_needed(is_call, F, k, tw, iv, prem)
        out["cost"] = {
            "wait_days": wait, "need_points": need, "need_pct": need / spot * 100 if need is not None else None,
            "still_1d": _b76(F, k, t1, iv, is_call) - prem, "still_wait": _b76(F, k, tw, iv, is_call) - prem,
            "against_1pct": _b76(F * (1 - sign * 0.01), k, T, iv, is_call) - prem,
            "iv": iv * 100, "iv_usual": usual,
            "iv_to_usual": _b76(F, k, T, usual / 100, is_call) - prem if usual else None,
        }
    bars = (sb.from_("spot_daily_bars").select("trade_date,high,low,close").eq("symbol", symbol)
            .lt("trade_date", (_ts(now) + IST).date().isoformat()).order("trade_date", desc=True).limit(250 if writer else 14).execute().data or [])
    rng = [_f(b["high"]) - _f(b["low"]) for b in bars[:14] if _f(b.get("high")) and _f(b.get("low"))]
    if len(rng) >= 10:
        out["normal_range"] = sum(rng) / len(rng)
        out["normal_range_pct"] = out["normal_range"] / spot * 100
    out["thin"] = max((r.get("volume") or 0) * (_f(r.get("last_price")) or 0) for r in (row, cp.get(k) or {})) < THIN_VALUE

    # what the data shows
    side = "Call" if is_call else "Put"
    names = {"BUYING": f"{side} buying", "WRITING": f"{side} writing", "MIXED": "Mixed", "NEUTRAL": "Quiet"}
    facts = {}
    p = cp.get(k)
    if p and p.get("oi") and _f(p.get("last_price")):
        pp = _f(p["last_price"])
        d = {"oi_change": (row.get("oi") or 0) - p["oi"], "oi_pct": ((row.get("oi") or 0) / p["oi"] - 1) * 100,
             "from": pp, "to": prem, "tag": None}
        if d["oi_change"] > 0:
            v = iv_change_fwd(opt_type, k, exp, fwd_of(R["prev"], prev), pp, prev, F, prem, now)
            if v:
                d["tag"] = names[activity_v2(v[0], v[1], (prem / pp - 1) * 100)[0]]
        else:
            d["tag"] = "Positions closing" if d["oi_change"] < 0 else "No change"
        facts["day"] = d
    h = ch.get(k)
    if h and h.get("oi") and _f(h.get("last_price")):
        hp = _f(h["last_price"])
        chg = (prem / hp - 1) * 100
        d = {"oi_change": (row.get("oi") or 0) - h["oi"], "from": hp, "to": prem}
        # same rule as the "Last hour" line on Strike Stealth
        d["tag"] = ("Positions closing" if d["oi_change"] < 0 else "No change" if d["oi_change"] == 0 else
                    names["WRITING"] if chg <= -1 else names["BUYING"] if chg >= 1 else "Quiet")
        facts["hour"] = d
    both = [e for e in fn if e in fp]
    if both and sum(fp[e]["oi"] or 0 for e in both):
        m = exp if exp in both else min(both)
        facts["futures"] = {"oi_pct": (sum(fn[e]["oi"] or 0 for e in both) / sum(fp[e]["oi"] or 0 for e in both) - 1) * 100,
                            "price_pct": (_f(fn[m]["last_price"]) / _f(fp[m]["last_price"]) - 1) * 100}
    out["facts"] = facts

    ev = (sb.from_("wolves_fresh_events").select("direction,event_type,timeframe,first_seen,close").eq("symbol", symbol)
          .eq("scan_date", (_ts(now) + IST).date().isoformat()).order("first_seen").limit(30).execute().data or [])
    out["signals"] = [{"direction": e["direction"], "event": e["event_type"], "timeframe": e["timeframe"],
                       "time": str(e["first_seen"])[:5], "price": _f(e.get("close")),
                       "cases": RECORD.get((e["direction"], e["event_type"], e["timeframe"]))} for e in ev]
    out["record_as_of"] = RECORD_AS_OF
    day0 = (_ts(now) + IST).date()
    px = (sb.from_("cmp_prices").select("cmp,timestamp").eq("symbol", symbol)
          .gte("timestamp", (datetime(day0.year, day0.month, day0.day) - IST).isoformat() + "+00:00")
          .order("timestamp").limit(200).execute().data or [])
    path = [(_ts(x["timestamp"]) + IST, _f(x["cmp"])) for x in px if _f(x.get("cmp"))]
    path = [(t, p) for t, p in path if 555 <= t.hour * 60 + t.minute <= 942]
    up = is_call != writer          # a sold call is helped by a fall, a sold put by a rise
    want = "Bullish" if up else "Bearish"
    sig = next((e for e in ev if e["direction"] == want and str(e["first_seen"])[:5] >= "09:20"), None)
    out["levels"] = _levels(up, spot, path, bars[:14], sig)
    out["view"] = "writer" if writer else "buyer"
    if writer:
        from utils.market_calendar import is_trading_day
        end = datetime.fromisoformat(exp).date()
        left = max(1, sum(is_trading_day(day0 + timedelta(days=i)) for i in range(1, (end - day0).days + 1)))   # sessions to expiry
        res = (sb.from_("earnings_calendar").select("result_date").eq("symbol", symbol).gte("result_date", day0.isoformat())
               .lte("result_date", exp).order("result_date").limit(1).execute().data or [])
        out["writer"] = _writer(is_call, spot, k, prem, F, T, iv, bars, out.get("normal_range"), res[0]["result_date"] if res else None, left)
        if index:
            out["index"] = True
            out["hedge"] = _hedge(symbol, is_call, spot, k, prem, F, T, iv, {x: _f(r.get("last_price")) for x, r in cn.items()}, bars, out.get("normal_range"), left)
            out["past"] = INDEX_RECORD[symbol]
    for k0 in [q for q in _CACHE if q[0] != now]:
        _CACHE.pop(k0, None)
    _CACHE[key] = out
    return out


_LIST: dict = {"t": 0, "v": None}


def todays_names(sb=None):
    """Stocks with both an hourly or daily ADX cross and a Strike Stealth build-up on the latest day."""
    if _LIST["v"] and time.time() - _LIST["t"] < 300:
        return _LIST["v"]
    sb = sb or get_supabase()
    d = sb.from_("wolves_fresh_events").select("scan_date").order("scan_date", desc=True).limit(1).execute().data or []
    if not d:
        return {"date": None, "names": []}
    day = d[0]["scan_date"]
    w = (sb.from_("wolves_fresh_events").select("symbol,direction,timeframe,first_seen").eq("scan_date", day)
         .eq("event_type", "ADX Cross 25").in_("timeframe", ["Hourly", "Daily"]).order("first_seen", desc=True).limit(500).execute().data or [])
    s = {r["symbol"] for r in (sb.from_("option_stealth_events").select("symbol").eq("scan_date", day).eq("window", "eod")
                               .in_("symbol", sorted({x["symbol"] for x in w}) or ["-"]).limit(1000).execute().data or [])}
    seen, names = set(), []
    for x in w:
        if x["symbol"] in s and x["symbol"] not in seen and x["symbol"] not in INDICES:
            seen.add(x["symbol"])
            names.append({"symbol": x["symbol"], "direction": x["direction"], "time": str(x["first_seen"])[:5]})
    _LIST.update({"t": time.time(), "v": {"date": day, "names": names}})
    return _LIST["v"]


async def _owner(request: Request):
    from api.price_alerts import _who
    from main import _is_owner_email
    email, bad = await _who(request)
    if bad:
        return bad
    if not _is_owner_email(email):
        return JSONResponse({"error": "Not available"}, status_code=403)
    return None


@router.get("/reality-check")
async def names(request: Request):
    bad = await _owner(request)
    return bad or await run_in_threadpool(todays_names)


@router.get("/reality-check/{symbol}")
async def card(request: Request, symbol: str, type: str = "CE", strike: float = None, view: str = "buyer"):
    bad = await _owner(request)
    return bad or await run_in_threadpool(build, symbol, type, strike, None, view)
