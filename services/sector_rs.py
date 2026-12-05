"""
sector_rs.py  --  Dec 5 2026. EXPERIMENT, admin-only. Rebuild of the sector view (replaces the OI-only sector_intel idea).

The first sector experiment (services/sector_intel.py) scored sectors only on futures OI + price direction over 5 days.
Its own history check showed no edge (every label beat the market about 41-53% of the time) because that score is noisy,
small sectors flip on one stock, and it never looked at plain relative price strength or how many stocks take part.

This one is built on PRICE first, the way rotation is normally read, with OI as a supporting column:
  - Relative strength (RS): the sector's typical stock return minus the typical stock of the whole F&O universe,
    over 5, 20 and 60 trading days. "Typical" = median, so one stock cannot carry a sector.
  - Participation: share of the sector's stocks trading above their own 20-day average price.
  - Momentum: how the 20-day RS has changed over the last 5 sessions.
  - Phase (relative-rotation style): Leading = RS above market and improving; Weakening = above but fading;
    Lagging = below and fading; Improving = below the market but turning up (the "next to turn" list).
  - OI mix: how many stocks sit in each OI + price state over the last 5 sessions (confirmation only).
Also returns market breadth (advancers vs decliners, cumulative line, % of stocks above their 20-day average) with
where today sits against the history we hold (about 4 months, so "versus the last few months", not a cycle claim).

Built only from data already stored: daily_oi_summary (price change per day, near + next month futures OI) and the
sector map. Small sectors (under 5 stocks) are shown but flagged low confidence. Educational analytics only.
"""
import math
import time

from services.sector_map import SYMBOL_SECTOR

HISTORY_FROM = "2026-07-15"      # price history is used from here (OI states only need the last 5 days)
MIN_STOCKS = 5                   # sectors smaller than this are flagged "few stocks"
MAX_DAILY_MOVE = 25.0            # a single-day move beyond this is treated as bad data / corporate action
MOM_BAND = 0.3                   # RS change (in % points) smaller than this counts as flat, not improving/fading
RANK_LOOKBACK = 5

# Sectors that were listed twice in the first experiment (same move shown twice) or are too small to stand alone.
MERGE = {
    "Financial Services": "BFSI",
    "Auto Ancillary": "Auto",
    "Healthcare": "Pharma & Healthcare",
    "Pharma": "Pharma & Healthcare",
}

_cache = {"t": 0.0, "data": None}
CACHE_SECONDS = 900


# Dec 5 2026: BFSI (52 stocks) mixed banks, lenders, insurers and brokers, so its median described nobody. Split for this
# page only (the sector filters on the member pages still use the plain sector map).
BFSI_SPLIT = {}
for _sym in ("AXISBANK", "HDFCBANK", "ICICIBANK", "KOTAKBANK", "INDUSINDBK", "FEDERALBNK", "IDFCFIRSTB", "AUBANK", "BANDHANBNK", "RBLBANK", "YESBANK"):
    BFSI_SPLIT[_sym] = "Private Banks"
for _sym in ("SBIN", "BANKBARODA", "PNB", "CANBK", "UNIONBANK", "INDIANB", "BANKINDIA", "MAHABANK"):
    BFSI_SPLIT[_sym] = "PSU Banks"
for _sym in ("BAJFINANCE", "BAJAJFINSV", "CHOLAFIN", "SHRIRAMFIN", "LTF", "ABCAPITAL", "MUTHOOTFIN", "MANAPPURAM", "LICHSGFIN",
             "PNBHOUSING", "SBICARD", "JIOFIN", "PFC", "RECLTD", "IRFC", "IREDA"):
    BFSI_SPLIT[_sym] = "NBFC & Lenders"
for _sym in ("HDFCLIFE", "SBILIFE", "ICICIPRULI", "ICICIGI", "LICI", "MFSL"):
    BFSI_SPLIT[_sym] = "Insurance"
for _sym in ("HDFCAMC", "NAM-INDIA", "360ONE", "MOTILALOFS", "ANGELONE", "BSE", "CAMS", "CDSL", "KFINTECH", "MCX", "IEX"):
    BFSI_SPLIT[_sym] = "Capital Markets"


def _sector_of(sym):
    if sym in BFSI_SPLIT:
        return BFSI_SPLIT[sym]
    s = SYMBOL_SECTOR.get(sym)
    return MERGE.get(s, s) if s else None


def _fetch(supabase):
    rows, lo = [], 0
    while True:
        res = supabase.from_("daily_oi_summary").select(
            "symbol,trade_date,close_price,price_chg_pct,fut_oi_chg_pct,fut_oi_chg_pct_next,fut_oi_close,fut_oi_close_next"
        ).gte("trade_date", HISTORY_FROM).order("trade_date").range(lo, lo + 999).execute().data or []
        rows += res
        if len(res) < 1000:
            break
        lo += 1000
        if lo > 90000:
            break
    return rows


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return None
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0


def _build_prices(rows, excluded):
    dates = sorted({r["trade_date"] for r in rows})
    didx = {d: i for i, d in enumerate(dates)}
    stocks = {}
    for r in rows:
        sym = r["symbol"]
        sec = _sector_of(sym)
        if not sec or sym in excluded:
            continue
        try:
            p = float(r["price_chg_pct"]) if r.get("price_chg_pct") is not None else None
        except (TypeError, ValueError):
            p = None
        st = stocks.setdefault(sym, {"sec": sec, "lp": [None] * len(dates), "cl": [None] * len(dates), "bad": set()})
        try:
            c = float(r["close_price"]) if r.get("close_price") is not None else None
            st["cl"][didx[r["trade_date"]]] = c if c and c > 0 else None
        except (TypeError, ValueError):
            pass
        if p is not None and -99 < p < 99 and abs(p) <= MAX_DAILY_MOVE:
            st["lp"][didx[r["trade_date"]]] = math.log(1 + p / 100.0)
        elif p is not None:
            st["bad"].add(didx[r["trade_date"]])
    # cumulative index (missing days contribute no move) and a count of missing days to reject thin stocks
    for st in stocks.values():
        cum, idx = 0.0, []
        for v in st["lp"]:
            cum += v or 0.0
            idx.append(math.exp(cum))
        st["idx"] = idx
    return dates, stocks


def _ret(st, e, k):
    """Return over k trading days ending at e. Uses closing prices, so a few missing stored days (the data has
    holes, e.g. early Sept) do not blank a window: the start is the nearest stored close within 4 days before it.
    A day with a move beyond MAX_DAILY_MOVE inside the window (split, bad data) rejects the stock."""
    lo = e - k
    if lo < 0:
        return None
    cl = st["cl"]
    end = cl[e]
    if end is None:
        return None
    base = None
    for j in range(lo, max(lo - 5, -1), -1):
        if cl[j] is not None:
            base = cl[j]
            break
    if base is None:
        return None
    if any(lo < i <= e for i in st["bad"]):
        return None
    return (end / base - 1) * 100.0


def _above20(st, e):
    if e < 19:
        return None
    seg = st["lp"][e - 19:e + 1]
    if sum(1 for v in seg if v is None) > 2:
        return None
    avg = sum(st["idx"][e - 19:e + 1]) / 20.0
    return st["idx"][e] > avg


def _oi_states(rows, dates, members):
    """5-session OI + price state per stock, same classification as the OI Buildup tabs. Confirmation only."""
    try:
        from services.sector_intel import _build, _window, _classify
    except Exception:
        return {}
    last5 = set(dates[-12:])
    sub = [r for r in rows if r["trade_date"] in last5]
    d2, st2 = _build(sub)
    out = {}
    e = len(d2) - 1
    for sym in members:
        st = st2.get(sym)
        if not st:
            continue
        w = _window(st, e, 5)
        if w:
            out[sym] = _classify(w[0], w[1])
    return out


def compute(supabase, force=False):
    if not force and _cache["data"] and time.time() - _cache["t"] < CACHE_SECONDS:
        return _cache["data"]

    rows = _fetch(supabase)
    excluded = set()
    try:
        from utils.corp_action import flagged_symbols_since
        excluded = {s.upper() for s in flagged_symbols_since(supabase, HISTORY_FROM)}
    except Exception as e:
        print(f"[SectorRS] corp action check failed (non-fatal): {e}")
    dates, stocks = _build_prices(rows, excluded)
    n_days = len(dates)
    if n_days < 30:
        return {"error": "Not enough history yet", "dates": n_days}
    last = n_days - 1
    prior = last - RANK_LOOKBACK

    # market (whole F&O universe) typical returns
    def market_med(e, k):
        return _median([v for v in (_ret(st, e, k) for st in stocks.values()) if v is not None])

    mk = {k: market_med(last, k) for k in (5, 20, 60)}
    mk20_prior = market_med(prior, 20)

    by_sector = {}
    for sym, st in stocks.items():
        by_sector.setdefault(st["sec"], []).append(sym)

    try:
        oi_state = _oi_states(rows, dates, list(stocks.keys()))
    except Exception as e:  # OI is a supporting column only; never let it take the page down
        print(f"[SectorRS] OI states failed (non-fatal): {e}")
        oi_state = {}

    sectors = []
    for sec, syms in by_sector.items():
        def sec_med(e, k):
            return _median([v for v in (_ret(stocks[s], e, k) for s in syms) if v is not None])

        r5, r20, r60 = sec_med(last, 5), sec_med(last, 20), sec_med(last, 60)
        r20_prior = sec_med(prior, 20)
        if r20 is None or mk[20] is None:
            continue
        rs = {k: (round(v - mk[k], 2) if v is not None and mk[k] is not None else None) for k, v in ((5, r5), (20, r20), (60, r60))}
        rs20_prior = (r20_prior - mk20_prior) if (r20_prior is not None and mk20_prior is not None) else None
        mom = round(rs[20] - rs20_prior, 2) if rs20_prior is not None else None

        ab = [_above20(stocks[s], last) for s in syms]
        ab_valid = [a for a in ab if a is not None]
        participation = round(sum(1 for a in ab_valid if a) / len(ab_valid) * 100.0) if ab_valid else None

        if mom is None:
            phase = "Not enough data"
        elif rs[20] >= 0:
            phase = "Leading" if mom >= -MOM_BAND else "Weakening"
        else:
            phase = "Improving" if mom > MOM_BAND else "Lagging"

        counts = {"LB": 0, "SC": 0, "SB": 0, "LU": 0, "N": 0}
        for s in syms:
            if s in oi_state:
                counts[oi_state[s]] += 1

        stock_rows = []
        for s, a in zip(syms, ab):
            x20, x5 = _ret(stocks[s], last, 20), _ret(stocks[s], last, 5)
            if x20 is None:
                continue
            stock_rows.append({"symbol": s, "ret5": round(x5, 1) if x5 is not None else None, "ret20": round(x20, 1),
                               "rel20": round(x20 - r20, 1), "above20": a, "oi_state": oi_state.get(s)})
        stock_rows.sort(key=lambda x: -x["rel20"])

        sectors.append({
            "sector": sec, "stocks": len(syms), "low_confidence": len(syms) < MIN_STOCKS,
            "ret5": round(r5, 2) if r5 is not None else None, "ret20": round(r20, 2),
            "ret60": round(r60, 2) if r60 is not None else None,
            "rs5": rs[5], "rs20": rs[20], "rs60": rs[60], "momentum": mom, "phase": phase,
            "participation": participation, "oi_counts": counts, "stock_rows": stock_rows,
        })

    # rank by 20-day RS now vs 5 sessions ago (only sectors with enough stocks, so tiny ones do not distort ranks)
    big = [s for s in sectors if not s["low_confidence"]]
    big.sort(key=lambda s: -(s["rs20"] if s["rs20"] is not None else -999))
    for i, s in enumerate(big):
        s["rank20"] = i + 1
    sectors.sort(key=lambda s: (s["low_confidence"], -(s["rs20"] if s["rs20"] is not None else -999)))

    # market breadth series
    series = []
    cum = 0
    for e in range(1, n_days):
        adv = dec = up20 = tot20 = 0
        for st in stocks.values():
            v = st["lp"][e]
            if v is None:
                continue
            if v > 0:
                adv += 1
            elif v < 0:
                dec += 1
            a = _above20(st, e)
            if a is not None:
                tot20 += 1
                up20 += 1 if a else 0
        cum += adv - dec
        series.append({"date": dates[e], "adv": adv, "dec": dec, "net": adv - dec, "cum": cum,
                       "pct_above20": round(up20 / tot20 * 100.0, 1) if tot20 else None})
    valid = [p["pct_above20"] for p in series if p["pct_above20"] is not None]
    today_pct = series[-1]["pct_above20"] if series else None
    pctile = round(sum(1 for v in valid if v <= today_pct) / len(valid) * 100.0) if (valid and today_pct is not None) else None
    if today_pct is None:
        zone = None
    elif pctile is not None and pctile <= 10:
        zone = "Washed out"
    elif pctile is not None and pctile >= 90:
        zone = "Stretched"
    else:
        zone = "Normal range"

    out = {
        "as_of": dates[-1], "history_days": n_days,
        "market": {"ret5": round(mk[5], 2) if mk[5] is not None else None, "ret20": round(mk[20], 2) if mk[20] is not None else None,
                   "ret60": round(mk[60], 2) if mk[60] is not None else None},
        "breadth": {"adv": series[-1]["adv"], "dec": series[-1]["dec"], "pct_above20": today_pct,
                    "percentile": pctile, "zone": zone, "history_days": len(valid), "series": series[-60:]},
        "sectors": sectors,
        "note": "Relative strength is the sector's typical (median) stock minus the typical stock of the whole F&O universe. "
                "History is a few months, so extremes are 'versus the last few months', not a market-cycle claim.",
    }
    _cache["t"], _cache["data"] = time.time(), out
    return out
