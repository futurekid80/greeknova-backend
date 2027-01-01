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


def build(symbol, opt_type="CE", strike=None, sb=None):
    sb = sb or get_supabase()
    symbol = symbol.upper().strip()
    opt_type = "PE" if str(opt_type).upper() == "PE" else "CE"
    if symbol in INDICES:
        return {"error": "Stocks only for now."}
    now, hour, prev = _snapshot_times(sb)
    if not now:
        return {"error": "No market data yet."}
    key = (now, symbol, opt_type, strike)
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
            .lt("trade_date", (_ts(now) + IST).date().isoformat()).order("trade_date", desc=True).limit(14).execute().data or [])
    rng = [_f(b["high"]) - _f(b["low"]) for b in bars if _f(b.get("high")) and _f(b.get("low"))]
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
async def card(request: Request, symbol: str, type: str = "CE", strike: float = None):
    bad = await _owner(request)
    return bad or await run_in_threadpool(build, symbol, type, strike)
