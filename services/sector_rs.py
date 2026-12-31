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

# Quiet build-up (stealth) read: a stock whose futures OI rose clearly over the last 5 sessions while its price stayed
# within a narrow band. Same idea as the Stealth tiers on the member pages, measured per sector as a share of its stocks.
STEALTH_OI = 4.0        # OI change over 5 sessions, % (near + next month combined), at least this much UP
STEALTH_PX = 3.0        # price change over 5 sessions stays within +/- this %
EARLY_SHARE = 30.0      # % of a sector's stocks in quiet build-up for the sector to count as "early build"
EARLY_RS = 1.0          # ... while its 20-day RS is not yet clearly ahead of the market (RS <= this)
MIN_VALID = 5           # stocks with a usable 5-day OI read needed before a sector gets a share

_cache = {"t": 0.0, "data": None}
CACHE_SECONDS = 900


# Two NSE sectors are too mixed for one median, so this page splits them along NSE's own index lists (22 Dec 2026):
# Nifty Private Bank, Nifty PSU Bank, Nifty Insurance, Nifty Capital Markets, Nifty India Defence. Banks too small for
# the Private Bank index sit with it; whatever is left of Financial Services is lenders, holding companies and fintech.
SPLIT = {}
for _name, _syms in {
    "Private Banks": "AXISBANK BANDHANBNK FEDERALBNK HDFCBANK ICICIBANK IDFCFIRSTB INDUSINDBK KOTAKBANK RBLBANK YESBANK AUBANK CUB KARURVYSYA UJJIVANSFB",
    "PSU Banks": "BANKBARODA BANKINDIA MAHABANK CANBK INDIANB PNB SBIN UNIONBANK",
    "Insurance": "HDFCLIFE ICICILIFE ICICIGI LICI MFSL SBILIFE",
    "Capital Markets": "360ONE ANANDRATHI ANGELONE BSE CDSL CAMS HDFCAMC IEX KFINTECH MOTILALOFS MCX NAM-INDIA",
    "Defence": "BDL BEL COCHINSHIP DATAPATTNS HAL MAZDOCK",
}.items():
    for _sym in _syms.split():
        SPLIT[_sym] = _name


def _sector_of(sym):
    if sym in SPLIT:
        return SPLIT[sym]
    s = SYMBOL_SECTOR.get(sym)
    return "NBFC & Fintech" if s == "Financial Services" else s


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


def _add_bar_history(supabase, dates, stocks):
    """Dec 31 2026: a stock new to F&O has no stored closes from before its first day, so it was left out of its sector's stock list for
    20 sessions. Its earlier closes come from the daily bars (prices only; OI stays empty). Stored closes are never replaced."""
    import math as _m
    if len(dates) < 25:
        return
    new = {s: next((i for i, c in enumerate(st["cl"]) if c is not None), None) for s, st in stocks.items()}
    new = {s: i for s, i in new.items() if i is not None and i > len(dates) - 62}
    if not new or len(new) > 40:
        return
    from datetime import date as _d, timedelta as _t
    since, idx = (_d.fromisoformat(dates[-62 if len(dates) >= 62 else 0]) - _t(days=8)).isoformat(), {d: i for i, d in enumerate(dates)}
    rows, names = [], sorted(new)
    for k in range(0, len(names), 10):
        rows += supabase.from_("spot_daily_bars").select("symbol,trade_date,close").in_("symbol", names[k:k + 10]) \
            .gte("trade_date", since).order("trade_date").limit(1000).execute().data or []
    by = {}
    for r in rows:
        by.setdefault(r["symbol"], []).append((str(r["trade_date"])[:10], float(r["close"] or 0)))
    for s, bars in by.items():
        st, prev = stocks[s], None
        for d, c in bars:
            i = idx.get(d)
            if i is not None and i < new[s] and c > 0:
                st["cl"][i] = c
                if prev:
                    if abs(c / prev - 1) * 100 <= MAX_DAILY_MOVE:
                        st["lp"][i] = _m.log(c / prev)
                    else:
                        st["bad"].add(i)
            prev = c if c > 0 else prev
        cum, out = 0.0, []
        for v in st["lp"]:
            cum += v or 0.0
            out.append(_m.exp(cum))
        st["idx"] = out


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


def _above_n(st, e, n):
    if e < n - 1:
        return None
    seg = st["lp"][e - n + 1:e + 1]
    if sum(1 for v in seg if v is None) > max(2, n // 10):
        return None
    avg = sum(st["idx"][e - n + 1:e + 1]) / float(n)
    return st["idx"][e] > avg


def _above20(st, e):
    return _above_n(st, e, 20)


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


def _stealth_read(syms, st2, e, window_fn):
    n = q = 0
    names = []
    for sym in syms:
        st = st2.get(sym)
        if not st:
            continue
        w = window_fn(st, e, 5)
        if not w:
            continue
        n += 1
        oi, px = w
        if oi >= STEALTH_OI and abs(px) <= STEALTH_PX:
            q += 1
            names.append({"symbol": sym, "oi": round(oi, 1), "px": round(px, 1)})
    if n < MIN_VALID:
        return None
    names.sort(key=lambda x: -x["oi"])
    return {"share": q / n * 100.0, "count": q, "n": n, "names": names}


def _fwd(stocks, syms, e, h):
    """Average price move of the given stocks over the h sessions after e (None if not enough stocks have the data)."""
    vals = []
    for sym in syms:
        seg = stocks[sym]["lp"][e + 1:e + h + 1]
        if len(seg) < h or any(v is None for v in seg):
            continue
        vals.append((math.exp(sum(seg)) - 1) * 100.0)
    return sum(vals) / len(vals) if len(vals) >= 3 else None


NIFTY50 = {
    "HDFCBANK", "ICICIBANK", "RELIANCE", "BHARTIARTL", "LT", "SBIN", "INFY", "AXISBANK", "KOTAKBANK", "M&M", "BAJFINANCE",
    "ITC", "ETERNAL", "TCS", "SUNPHARMA", "TITAN", "HINDUNILVR", "MARUTI", "BSE", "NTPC", "ULTRACEMCO", "HCLTECH", "BEL",
    "ADANIPORTS", "TATASTEEL", "HINDALCO", "SHRIRAMFIN", "JSWSTEEL", "INDIGO", "POWERGRID", "GRASIM", "TECHM", "BAJAJ-AUTO",
    "ASIANPAINT", "EICHERMOT", "TRENT", "BAJAJFINSV", "NESTLEIND", "COALINDIA", "APOLLOHOSP", "ADANIENT", "ONGC", "SBILIFE",
    "DRREDDY", "CIPLA", "MAXHEALTH", "JIOFIN", "TATACONSUM", "HDFCLIFE", "TMPV",
}   # Nifty 50 members as of 4 Dec 2026 (same list as the frontend heatmap); refresh about monthly
NIFTY_MIN_STOCKS = 2   # in the Nifty 50 view sectors are small, so a sector needs only 2 stocks to be shown

_cache_u = {}


def compute(supabase, force=False, universe="all"):
    """universe: 'all' = every F&O stock, 'nifty50' = only the Nifty 50 members (sectors, market median and breadth all use that set)."""
    universe = "nifty50" if universe == "nifty50" else "all"
    hit = _cache_u.get(universe)
    if not force and hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    out = _compute_impl(supabase, universe)
    if isinstance(out, dict) and not out.get("error"):
        _cache_u[universe] = (time.time(), out)
    return out


def _compute_impl(supabase, universe="all"):
    MIN_STOCKS = NIFTY_MIN_STOCKS if universe == "nifty50" else globals()["MIN_STOCKS"]

    rows = _fetch(supabase)
    excluded = set()
    try:
        from utils.corp_action import flagged_symbols_since
        excluded = {s.upper() for s in flagged_symbols_since(supabase, HISTORY_FROM)}
    except Exception as e:
        print(f"[SectorRS] corp action check failed (non-fatal): {e}")
    dates, stocks = _build_prices(rows, excluded)
    try:
        _add_bar_history(supabase, dates, stocks)
    except Exception as e:
        print(f"[SectorRS] earlier closes of new stocks not added: {e}")
    if universe == "nifty50":
        stocks = {k: v for k, v in stocks.items() if k in NIFTY50}
    n_days = len(dates)
    if n_days < 30:
        return {"error": "Not enough history yet", "dates": n_days}
    last = n_days - 1
    prior = last - RANK_LOOKBACK

    # market (whole F&O universe) typical returns
    def market_med(e, k):
        return _median([v for v in (_ret(st, e, k) for st in stocks.values()) if v is not None])

    mk = {k: market_med(last, k) for k in (1, 5, 20, 60)}
    mk20_prior = market_med(prior, 20)

    by_sector = {}
    for sym, st in stocks.items():
        if all(c is None for c in st["cl"][-3:]):
            continue   # Dec 22 2026: left F&O (no close in the last 3 sessions), so it is not one of the sector's stocks now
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

        r1, r5, r20, r60 = sec_med(last, 1), sec_med(last, 5), sec_med(last, 20), sec_med(last, 60)
        r20_prior = sec_med(prior, 20)
        if r20 is None or mk[20] is None:
            continue
        rs = {k: (round(v - mk[k], 2) if v is not None and mk[k] is not None else None) for k, v in ((5, r5), (20, r20), (60, r60))}
        rs20_prior = (r20_prior - mk20_prior) if (r20_prior is not None and mk20_prior is not None) else None
        mom = round(rs[20] - rs20_prior, 2) if rs20_prior is not None else None

        # Where this sector sat 5 and 10 sessions ago on the map (RS now vs momentum), for the trail behind its bubble.
        def rs_at(e):
            if e < 20:
                return None
            r, m = sec_med(e, 20), market_med(e, 20)
            return (r - m) if (r is not None and m is not None) else None
        rs_1, rs_2, rs_3 = rs_at(last - 5), rs_at(last - 10), rs_at(last - 15)
        trail = []
        if rs_1 is not None and rs_2 is not None and rs_3 is not None:
            trail = [{"rs20": round(rs_2, 2), "momentum": round(rs_2 - rs_3, 2)},
                     {"rs20": round(rs_1, 2), "momentum": round(rs_1 - rs_2, 2)}]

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
            x20, x5, x1 = _ret(stocks[s], last, 20), _ret(stocks[s], last, 5), _ret(stocks[s], last, 1)
            if x20 is None:
                continue
            stock_rows.append({"symbol": s, "ret1": round(x1, 1) if x1 is not None else None, "ret5": round(x5, 1) if x5 is not None else None, "ret20": round(x20, 1),
                               "rel20": round(x20 - r20, 1), "above20": a, "oi_state": oi_state.get(s)})
        stock_rows.sort(key=lambda x: -x["rel20"])

        sectors.append({
            "sector": sec, "stocks": len(syms), "low_confidence": len(syms) < MIN_STOCKS,
            "ret1": round(r1, 2) if r1 is not None else None,
            "ret5": round(r5, 2) if r5 is not None else None, "ret20": round(r20, 2),
            "ret60": round(r60, 2) if r60 is not None else None,
            "rs5": rs[5], "rs20": rs[20], "rs60": rs[60], "momentum": mom, "phase": phase,
            "participation": participation, "trail": trail, "oi_counts": counts, "stock_rows": stock_rows,
        })

    # rank by 20-day RS now vs 5 sessions ago (only sectors with enough stocks, so tiny ones do not distort ranks)
    big = [s for s in sectors if not s["low_confidence"]]
    big.sort(key=lambda s: -(s["rs20"] if s["rs20"] is not None else -999))
    for i, s in enumerate(big):
        s["rank20"] = i + 1
    sectors.sort(key=lambda s: (s["low_confidence"], -(s["rs20"] if s["rs20"] is not None else -999)))

    # ---- quiet build-up (stealth) share per sector + history check -------------------------------------------------
    history_check = []
    try:
        from services.sector_intel import _build as _oi_build, _window as _oi_window
        d2, st2 = _oi_build(rows)
        if d2 == dates:
            sec_syms = {sec: syms for sec, syms in by_sector.items()}
            for sx in sectors:
                syms = sec_syms.get(sx["sector"], [])
                now = _stealth_read(syms, st2, last, _oi_window)
                before = _stealth_read(syms, st2, prior, _oi_window)
                if now:
                    sx["stealth"] = {"share": round(now["share"]), "count": now["count"], "n": now["n"],
                                     "share_5d_ago": round(before["share"]) if before else None, "names": now["names"][:6]}
                    sx["early"] = (not sx["low_confidence"]) and now["share"] >= EARLY_SHARE and sx["rs20"] <= EARLY_RS
                else:
                    sx["stealth"], sx["early"] = None, False

            mk_cache, fm_cache = {}, {}
            all_syms = list(stocks.keys())

            def mk_at(e):
                if e not in mk_cache:
                    mk_cache[e] = market_med(e, 20)
                return mk_cache[e]

            buckets = {"Early build (stealth share up, RS not yet ahead)": [], "High stealth share, RS already ahead": [], "Everything else": []}
            keys = list(buckets.keys())
            first_e = next((i for i in range(n_days) if any(st2[sy]["oi"][i] is not None for sy in list(st2)[:30])), n_days) + 6
            for sec, syms in by_sector.items():
                if len(syms) < MIN_STOCKS:
                    continue
                for e in range(max(first_e, 21), n_days - 5):
                    rd = _stealth_read(syms, st2, e, _oi_window)
                    if not rd:
                        continue
                    m20 = mk_at(e)
                    ret = [v for v in (_ret(stocks[sy], e, 20) for sy in syms) if v is not None]
                    if m20 is None or len(ret) < 3:
                        continue
                    rs = _median(ret) - m20
                    hi = rd["share"] >= EARLY_SHARE
                    b = keys[0] if (hi and rs <= EARLY_RS) else keys[1] if hi else keys[2]
                    row = {}
                    for h in (5, 10):
                        if e + h >= n_days:
                            row[h] = None
                            continue
                        f = _fwd(stocks, syms, e, h)
                        if (e, h) not in fm_cache:
                            fm_cache[(e, h)] = _fwd(stocks, all_syms, e, h)
                        m = fm_cache[(e, h)]
                        row[h] = (f - m) if (f is not None and m is not None) else None
                    buckets[b].append(row)
            for name, lst in buckets.items():
                out = {"label": name, "sector_days": len(lst)}
                for h in (5, 10):
                    vals = [r[h] for r in lst if r.get(h) is not None]
                    out[f"n{h}"] = len(vals)
                    out[f"excess_{h}d_pct"] = round(sum(vals) / len(vals), 2) if vals else None
                    out[f"beat_{h}d_pct"] = round(sum(1 for v in vals if v > 0) / len(vals) * 100) if vals else None
                history_check.append(out)
    except Exception as e:
        print(f"[SectorRS] stealth block failed (non-fatal): {e}")

    # Nifty close per date (for the breadth-vs-index chart)
    nifty = {}
    for r in rows:
        if r.get("symbol") == "NIFTY" and r.get("close_price") is not None:
            try:
                nifty[r["trade_date"]] = float(r["close_price"])
            except (TypeError, ValueError):
                pass

    # market breadth series
    series = []
    cum = 0
    for e in range(1, n_days):
        adv = dec = up20 = tot20 = up50 = tot50 = 0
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
            a50 = _above_n(st, e, 50)
            if a50 is not None:
                tot50 += 1
                up50 += 1 if a50 else 0
        cum += adv - dec
        series.append({"date": dates[e], "adv": adv, "dec": dec, "net": adv - dec, "cum": cum,
                       "pct_above20": round(up20 / tot20 * 100.0, 1) if tot20 else None,
                       "pct_above50": round(up50 / tot50 * 100.0, 1) if tot50 else None,
                       "nifty": nifty.get(dates[e])})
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
        "market": {"ret1": round(mk[1], 2) if mk[1] is not None else None, "ret5": round(mk[5], 2) if mk[5] is not None else None, "ret20": round(mk[20], 2) if mk[20] is not None else None,
                   "ret60": round(mk[60], 2) if mk[60] is not None else None},
        "breadth": {"adv": series[-1]["adv"], "dec": series[-1]["dec"], "pct_above20": today_pct,
                    "percentile": pctile, "zone": zone, "history_days": len(valid), "series": series[-60:]},
        "sectors": sectors, "history_check": history_check,
        "note": "Relative strength is the sector's typical (median) stock minus the typical stock of the whole F&O universe. "
                "History is a few months, so extremes are 'versus the last few months', not a market-cycle claim.",
    }
    out["universe"] = universe
    return out
