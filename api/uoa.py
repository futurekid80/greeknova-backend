from utils.db import get_supabase
from datetime import datetime, timezone, timedelta, date as date_type
import time as time_module
from services.technical_levels import compute_levels, confirmation_for_bias
from services.strike_zones import build_strike_index_map, strikes_away, in_zone

# Persistence cache
_signal_history: dict = {}

# ── Result cache — UOA is expensive, cache for 4 mins during market ──────────
# BUG FIX (Oct 18 2026): this used to be a single global (_uoa_cache,
# _uoa_cache_time) shared across every `date`/`strike_zone` combination --
# so the first request of the day (e.g. one with no `date` param, defaulting
# to "today", on a weekend/holiday with zero rows -- which then fell through
# to the no-date-filter global fallback and anchored on a timestamp from
# MONTHS ago) got cached and silently served to every subsequent request for
# up to 10 minutes, including ones explicitly asking for a real trading
# day's date that genuinely has data. Confirmed live: date=2026-10-16
# (a real trading day with 40k+ NIFTY rows) was returning 0 signals anchored
# on a June 8 2026 timestamp, purely because an earlier dateless request had
# poisoned the shared cache first. Now keyed per resolved date.
_uoa_cache_by_date: dict = {}
UOA_CACHE_TTL = 240  # 4 minutes

# BUG FIX (Aug 26 2026): was a hardcoded, independently-maintained copy
# that would silently drift out of sync every time a symbol got added
# elsewhere. Now derived from the single canonical list so it can't drift
# again.
from api.iv_analysis import SYMBOLS as _ALL_SYMBOLS
STOCK_NSE_MAP = {s: f"NSE:{s}" for s in _ALL_SYMBOLS if s not in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX")}
INDEX_NSE_MAP = {
    "NIFTY": "NSE:NIFTY 50",
    "BANKNIFTY": "NSE:NIFTY BANK",
    "FINNIFTY": "NSE:NIFTY FIN SERVICE",
    "MIDCPNIFTY": "NSE:NIFTY MID SELECT",
    "SENSEX": "BSE:SENSEX",
}
ALL_NSE_MAP = {**INDEX_NSE_MAP, **STOCK_NSE_MAP}

MARKET_OPEN_UTC  = 3 * 60 + 45
# BUG FIX (Aug 3 2026): was 10:00 UTC (15:30 IST) — CAS goes live today,
# F&O trades until 15:40 IST now.
MARKET_CLOSE_UTC = 10 * 60 + 10

def is_market_hours() -> bool:
    now_utc = datetime.now(timezone.utc)
    if now_utc.weekday() >= 5:
        return False
    from utils.market_calendar import is_nse_weekday_holiday_today
    if is_nse_weekday_holiday_today():
        return False
    total = now_utc.hour * 60 + now_utc.minute
    return MARKET_OPEN_UTC <= total <= MARKET_CLOSE_UTC

def is_post_market() -> bool:
    now_utc = datetime.now(timezone.utc)
    if now_utc.weekday() >= 5:
        return True
    from utils.market_calendar import is_nse_weekday_holiday_today
    if is_nse_weekday_holiday_today():
        return True
    total = now_utc.hour * 60 + now_utc.minute
    return total > MARKET_CLOSE_UTC

def default_day() -> str:
    """The day to show when none is asked for: today once the market has opened, else the last trading day.
    Jan 2 2027: weekends, holidays and mornings before 9:15 looked for that day's own updates, found none, and the list was empty."""
    from utils.market_calendar import SPECIAL_SESSIONS, get_prev_trading_day, is_trading_day
    now = datetime.now(timezone.utc) + timedelta(minutes=330)
    special = SPECIAL_SESSIONS.get(now.date())
    opens = special[0] if special else (9, 15) if is_trading_day(now.date()) else None
    if opens and (now.hour, now.minute) >= opens:
        return now.date().isoformat()
    return get_prev_trading_day(now.date()).isoformat()


def get_uoa(date: str = None, strike_zone: str = "all"):
    global _uoa_cache_by_date

    today = date or default_day()

    # ── Cache check — skip expensive recompute if fresh ──────────────────────
    # NOTE (Oct 11 2026): the cache stores the FULL, unsliced signal list
    # (with strikes_away attached to every signal) under "all_signals" --
    # zone filtering + the [:50] slice happen below on every call, cached or
    # not, so switching the strike-zone selector never forces a recompute of
    # the expensive DB scan, just a cheap in-memory filter of what's cached.
    cache_ttl = UOA_CACHE_TTL if is_market_hours() else 600
    cached_entry = _uoa_cache_by_date.get(today)
    if cached_entry and (time_module.time() - cached_entry["time"]) < cache_ttl:
        print(f"[UOA] Returning cached base for {today} ({int(time_module.time() - cached_entry['time'])}s old)")
        return _finalize_uoa_result(cached_entry["result"], strike_zone)

    supabase = get_supabase()
    live = is_market_hours()
    post_market = is_post_market()

    # ── First and last capture today for NIFTY ──────────────────────────────
    # NOTE: previously this paginated through every row with .range() ordered
    # only by `timestamp` to build a de-duplicated list of distinct capture
    # times. That's unsafe — many strikes share the exact same timestamp per
    # capture cycle, so ordering with no tie-breaker makes Supabase's offset
    # pagination non-deterministic: a page can come back short mid-way
    # through the day, the "stop when a page has <1000 rows" check reads
    # that as reaching the end, and the real latest captures (everything
    # after that point) get silently dropped — causing this feed to get
    # stuck reporting a stale "latest" time for hours. Two direct MIN/MAX
    # queries can't have that failure mode.
    # BUG FIX (Sep 12 2026): oi_snapshots reads intermittently raise
    # httpx.RemoteProtocolError (ConnectionTerminated) -- a transient
    # Supabase/PostgREST connection reset unrelated to query cost. This was
    # crashing the whole endpoint (500) even though a same retried query
    # succeeds a moment later. One retry per query clears it in practice.
    def _q_open():
        return supabase.from_("oi_snapshots")\
            .select("timestamp")\
            .eq("symbol", "NIFTY")\
            .gte("timestamp", f"{today}T00:00:00+00:00")\
            .lt("timestamp",  f"{today}T23:59:59+00:00")\
            .order("timestamp", desc=False)\
            .limit(1).execute()
    def _q_new():
        return supabase.from_("oi_snapshots")\
            .select("timestamp")\
            .eq("symbol", "NIFTY")\
            .gte("timestamp", f"{today}T00:00:00+00:00")\
            .lt("timestamp",  f"{today}T23:59:59+00:00")\
            .order("timestamp", desc=True)\
            .limit(1).execute()
    try:
        open_row = _q_open()
    except Exception as e:
        print(f"[UOA] open_row query failed, retrying once: {e}")
        open_row = _q_open()
    try:
        new_row = _q_new()
    except Exception as e:
        print(f"[UOA] new_row query failed, retrying once: {e}")
        new_row = _q_new()

    if not open_row.data or not new_row.data:
        # Fallback: no NIFTY rows today at all — fall back to the most
        # recent captures across any symbol (same intent as the old
        # fallback block, just without the fragile pagination).
        fb_open = supabase.from_("oi_snapshots")\
            .select("timestamp").order("timestamp", desc=False).limit(1).execute()
        fb_new = supabase.from_("oi_snapshots")\
            .select("timestamp").order("timestamp", desc=True).limit(1).execute()
        if not fb_open.data or not fb_new.data:
            return {"signals": [], "total": 0}
        open_row, new_row = fb_open, fb_new

    ts_open = open_row.data[0]["timestamp"]
    ts_new  = new_row.data[0]["timestamp"]
    if ts_open == ts_new:
        return {"signals": [], "total": 0}

    ts_new_dt = datetime.fromisoformat(ts_new.replace('+00:00', '')).replace(tzinfo=timezone.utc)
    ts_30min  = (ts_new_dt - timedelta(minutes=30)).isoformat()
    # fetch_snapshot() below widens this into a ±4-min search window anyway,
    # so an approximate anchor (rather than a guaranteed real captured row)
    # is fine — same approach as gamma_squeeze.py.

    now_utc = datetime.now(timezone.utc)
    market_close = now_utc.replace(hour=10, minute=0, second=0, microsecond=0)
    mins_to_close = int((market_close - now_utc).total_seconds() / 60)
    is_near_close      = 0 < mins_to_close <= 30
    is_very_near_close = 0 < mins_to_close <= 15

    # ── Fetch snapshots — capped at 10000 rows (more than enough for 66 stocks)
    def fetch_snapshot(ts):
        # BUG FIX (Aug 28 2026): was an exact-timestamp match, but capture
        # writes each symbol's options chain at a slightly different
        # sub-second timestamp within the same ~5min cycle -- not every
        # symbol lands in the same instant. An exact match against one
        # anchor timestamp (derived from NIFTY's own capture time)
        # silently excluded whichever symbols didn't happen to align to
        # it, making live-active signals for those symbols appear to
        # vanish even though nothing about the market pattern had
        # actually changed. Now widens to a window and keeps only the
        # latest row per (symbol, option_type, strike), so every symbol
        # gets its own true latest data instead of being excluded by a
        # timing coincidence.
        ts_dt = datetime.fromisoformat(ts.replace('+00:00', '')).replace(tzinfo=timezone.utc)
        window_start = (ts_dt - timedelta(minutes=4)).isoformat()
        # Dec 23 2026: captures are 5 min apart but drift by a few milliseconds. "30 minutes ago" often fell a hair BEFORE the
        # real capture, the 4-minute window behind it was then empty, and the whole list went blank (22 of 45 updates on 23 Dec).
        ts = (ts_dt + timedelta(seconds=30)).isoformat()
        rows = []
        for offset in range(0, 200000, 1000):
            batch = supabase.from_("oi_snapshots")\
                .select("*")\
                .gte("timestamp", window_start)\
                .lte("timestamp", ts)\
                .range(offset, offset + 999)\
                .execute()
            if not batch.data:
                break
            rows.extend(batch.data)
            if len(batch.data) < 1000:
                break
        latest_by_key: dict = {}
        for r in rows:
            # BUG FIX (Aug 28 2026): key was missing expiry -- a strike
            # can have multiple expiries active at once (e.g. Sep and Oct
            # contracts at the same strike), and collapsing them into one
            # row here (before nearest_expiry_map/filter_to_nearest_expiry
            # even runs) could arbitrarily discard the real near-month
            # contract in favor of a near-empty far-month one, making a
            # strike's OI look like it randomly collapsed some cycles.
            key = (r.get("symbol"), r.get("option_type"), r.get("strike"), r.get("expiry"))
            if key not in latest_by_key or r["timestamp"] > latest_by_key[key]["timestamp"]:
                latest_by_key[key] = r
        return list(latest_by_key.values())

    new_data_raw   = fetch_snapshot(ts_new)
    open_data_raw  = fetch_snapshot(ts_open)
    min30_data_raw = fetch_snapshot(ts_30min)

    # ── Build nearest active expiry map per symbol ────────────────────────────
    today_str = date_type.today().isoformat()
    nearest_expiry_map: dict = {}
    for r in new_data_raw:
        sym = r["symbol"]
        exp = r.get("expiry")
        opt = r.get("option_type", "")
        # Only use CE/PE rows to find nearest options expiry
        # FUT expiry is monthly and would override weekly options expiry
        if opt not in ("CE", "PE"):
            continue
        if not exp or exp < today_str:
            continue
        if sym not in nearest_expiry_map or exp < nearest_expiry_map[sym]:
            nearest_expiry_map[sym] = exp

    def filter_to_nearest_expiry(rows):
        filtered = []
        for r in rows:
            sym = r["symbol"]
            exp = r.get("expiry")
            nearest = nearest_expiry_map.get(sym)
            if nearest and exp == nearest:
                filtered.append(r)
        return filtered

    new_data   = filter_to_nearest_expiry(new_data_raw)
    open_data  = filter_to_nearest_expiry(open_data_raw)
    min30_data = filter_to_nearest_expiry(min30_data_raw)

    # ── CMP map ───────────────────────────────────────────────────────────────
    cmp_raw = []
    for offset in range(0, 10000, 1000):
        batch = supabase.from_("cmp_prices")\
            .select("*")\
            .gte("timestamp", f"{today}T00:00:00+00:00")\
            .order("timestamp", desc=True)\
            .range(offset, offset + 999)\
            .execute()
        if not batch.data:
            break
        cmp_raw.extend(batch.data)
        if len(batch.data) < 1000:
            break

    cmp_map = {}
    seen_cmp = set()
    for c in cmp_raw:
        if c["symbol"] not in seen_cmp:
            cmp_map[c["symbol"]] = c["cmp"]
            seen_cmp.add(c["symbol"])

    # Per-symbol 9/21 EMA + PDH/PDL/PWH/PWL, for the "confirmation" tag next
    # to each signal below (e.g. Put Writing + price above PDH).
    tech_levels = compute_levels(supabase)

    # Per-symbol "how many strikes away from ATM" lookup, for the
    # ATM/±1/±2/±5/±10/All selector (Oct 11 2026).
    strike_index_map = build_strike_index_map(new_data, cmp_map)

    # ── Day high map ──────────────────────────────────────────────────────────
    day_high_map: dict = {}

    if live:
        try:
            from services.kite_auth import get_kite_client
            kite = get_kite_client()
            candidate_syms = list(set(r["symbol"] for r in new_data))
            nse_keys = [ALL_NSE_MAP[s] for s in candidate_syms if s in ALL_NSE_MAP]
            if nse_keys:
                ohlc = kite.ohlc(nse_keys)
                for sym, nse_key in ALL_NSE_MAP.items():
                    if nse_key in ohlc:
                        day_high_map[sym] = ohlc[nse_key]["ohlc"]["high"]
        except Exception as e:
            print(f"[UOA] Kite OHLC failed, using cmp fallback: {e}")

    if not day_high_map:
        try:
            cmp_today = supabase.from_("cmp_prices")\
                .select("symbol, cmp")\
                .gte("timestamp", f"{today}T00:00:00+00:00")\
                .limit(40000)\
                .execute().data or []  # the whole day is needed for its high (~17,200 rows)
            from collections import defaultdict
            sym_prices: dict = defaultdict(list)
            for r in cmp_today:
                sym_prices[r["symbol"]].append(float(r["cmp"]))
            day_high_map = {sym: max(prices) for sym, prices in sym_prices.items()}
        except Exception as e:
            print(f"[UOA] Day high fallback failed: {e}")

    open_map  = {f"{r['symbol']}_{r['tradingsymbol']}": r for r in open_data}
    min30_map = {f"{r['symbol']}_{r['tradingsymbol']}": r for r in min30_data}

    avg_vol: dict = {}
    for key in set(list(open_map.keys()) + list(min30_map.keys())):
        vols = []
        if key in open_map and open_map[key].get("volume"):
            vols.append(open_map[key]["volume"])
        if key in min30_map and min30_map[key].get("volume"):
            vols.append(min30_map[key]["volume"])
        if vols:
            avg_vol[key] = sum(vols) / len(vols)

    uoa_signals = []

    for row in new_data:
        sym       = row["symbol"]
        ts        = row["tradingsymbol"]
        key       = f"{sym}_{ts}"
        open_row  = open_map.get(key)
        min30_row = min30_map.get(key)

        if not open_row or not min30_row:
            continue

        cmp       = cmp_map.get(sym, 0)
        strike    = row["strike"]
        opt_type  = row["option_type"]
        new_vol   = row["volume"] or 0
        new_oi    = row["oi"] or 0
        new_ltp   = row["last_price"] or 0
        open_ltp  = open_row["last_price"] or 0
        min30_oi  = min30_row["oi"] or 0
        min30_vol = min30_row["volume"] or 0

        if new_vol < 100000:
            continue

        ltp_chg_from_open = ((new_ltp - open_ltp) / open_ltp * 100) if open_ltp > 0 else 0
        price_rising  = ltp_chg_from_open > 2.0
        price_falling = ltp_chg_from_open < -2.0

        oi_chg_30min = ((new_oi - min30_oi) / min30_oi * 100) if min30_oi > 0 else 0
        oi_rising    = oi_chg_30min > 2.0
        oi_falling   = oi_chg_30min < -2.0

        stock_day_high = day_high_map.get(sym, 0)
        at_day_high = False
        day_high_pct = None
        if stock_day_high > 0 and cmp > 0:
            day_high_pct = round((stock_day_high - cmp) / cmp * 100, 2)
            at_day_high = day_high_pct <= 0.5 and opt_type == 'CE'

        avg = avg_vol.get(key, new_vol)
        vol_ratio    = new_vol / avg if avg > 0 else 1
        vol_oi_ratio = new_vol / new_oi if new_oi > 0 else 0
        vol_chg_30m  = ((new_vol - min30_vol) / min30_vol * 100) if min30_vol > 0 else 0

        if cmp > 0:
            dist_pct = ((strike - cmp) / cmp * 100)
            is_otm   = (opt_type == 'CE' and strike > cmp) or (opt_type == 'PE' and strike < cmp)
            otm_pct  = abs(dist_pct) if is_otm else 0
        else:
            otm_pct = 0
            is_otm  = False

        score = 0
        if vol_ratio > 6:      score += 2
        elif vol_ratio > 4:    score += 1
        if vol_oi_ratio > 4:   score += 2
        elif vol_oi_ratio > 2: score += 1
        if otm_pct > 3 and new_vol > 200000: score += 1
        if abs(oi_chg_30min) > 10 and vol_chg_30m > 20: score += 1
        if at_day_high and oi_rising and opt_type == 'CE': score += 1
        if opt_type == 'PE' and oi_rising and price_falling: score += 1

        if score < 3:
            continue

        if oi_rising and price_rising:
            if opt_type == 'CE':
                signal_type = "LONG_BUILDUP"
                signal_desc = "CE OI building last 30 mins · price rising from open · call accumulation observed"
                bias = "BULLISH"
            else:
                signal_type = "SHORT_BUILDUP"
                signal_desc = "PE OI building last 30 mins · price rising from open · put accumulation observed"
                bias = "BEARISH"
        elif oi_rising and price_falling:
            if opt_type == 'CE':
                signal_type = "CALL_WRITING"
                signal_desc = "CE OI rising · price falling from open · call writer activity observed"
                bias = "BEARISH"
            else:
                signal_type = "PUT_WRITING"
                signal_desc = "PE OI rising · price falling from open · put writer activity observed"
                bias = "BULLISH"
        elif oi_falling and price_rising:
            if opt_type == 'CE':
                signal_type = "SHORT_COVERING"
                signal_desc = "CE OI reducing · price rising from open · call short positions unwinding"
                bias = "BULLISH"
            else:
                signal_type = "LONG_UNWINDING"
                signal_desc = "PE OI reducing · price rising from open · put long positions exiting"
                bias = "BULLISH"
        elif oi_falling and price_falling:
            if opt_type == 'CE':
                signal_type = "LONG_UNWINDING"
                signal_desc = "CE OI reducing · price falling from open · call long positions exiting"
                bias = "BEARISH"
            else:
                signal_type = "SHORT_COVERING"
                signal_desc = "PE OI reducing · price falling from open · put short positions unwinding"
                bias = "BEARISH"
        elif vol_oi_ratio > 2 and not oi_rising and not oi_falling:
            if price_rising:
                signal_type = "BUYER_DOMINATED"
                signal_desc = "High volume · flat OI · price above open · buying interest observed"
                bias = "BULLISH" if opt_type == "CE" else "BEARISH"
            elif price_falling:
                signal_type = "SELLER_DOMINATED"
                signal_desc = "High volume · flat OI · price below open · selling pressure observed"
                bias = "BEARISH" if opt_type == "CE" else "BULLISH"
            else:
                continue
        elif otm_pct > 3 and new_vol > 200000:
            signal_type = "FAR_OTM_ACTIVITY"
            signal_desc = f"{otm_pct:.1f}% OTM · heavy volume · possible hedging or speculative interest"
            bias = "BULLISH" if opt_type == "PE" else "BEARISH"
        elif vol_ratio > 4 and (price_rising or price_falling):
            signal_type = "VOLUME_SURGE"
            signal_desc = f"{vol_ratio:.1f}x average volume · significant activity vs baseline"
            bias = "BULLISH" if (
                (opt_type == "CE" and price_rising) or
                (opt_type == "PE" and price_falling)
            ) else "BEARISH"
        else:
            continue

        if post_market:
            time_tag = "post_market"
        elif is_very_near_close:
            time_tag = "market_closing"
        elif is_near_close:
            time_tag = "positional_only"
        else:
            time_tag = "normal"

        uoa_signals.append({
            "symbol":             sym,
            "tradingsymbol":      ts,
            "strike":             strike,
            "option_type":        opt_type,
            "expiry":             row.get("expiry"),
            "cmp":                float(cmp),
            "ltp":                float(new_ltp),
            "open_ltp":           float(open_ltp),
            "ltp_chg_from_open":  round(ltp_chg_from_open, 2),
            "volume":             new_vol,
            "oi":                 new_oi,
            "oi_chg_30min":       round(oi_chg_30min, 2),
            "vol_oi_ratio":       round(vol_oi_ratio, 2),
            "vol_ratio":          round(vol_ratio, 2),
            "vol_chg_30min":      round(vol_chg_30m, 2),
            "otm_pct":            round(otm_pct, 2),
            "is_otm":             is_otm,
            "signal_type":        signal_type,
            "signal_desc":        signal_desc,
            "bias":               bias,
            "confirmation":       confirmation_for_bias(sym, bias, cmp, tech_levels),
            "score":              min(score, 5),
            "time_tag":           time_tag,
            "is_index":           sym in ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"],
            "day_high":           float(stock_day_high) if stock_day_high else None,
            "day_high_pct":       day_high_pct,
            "at_day_high":        at_day_high,
            "strikes_away":       strikes_away(sym, strike, strike_index_map),
        })

    uoa_signals.sort(key=lambda x: (x["score"], abs(x["ltp_chg_from_open"])), reverse=True)

    # Persistence tracking
    # Lightweight exact-count query (replaces the removed full timestamps list)
    count_res = supabase.from_("oi_snapshots")\
        .select("timestamp", count="exact")\
        .eq("symbol", "NIFTY")\
        .gte("timestamp", f"{today}T00:00:00+00:00")\
        .lt("timestamp",  f"{today}T23:59:59+00:00")\
        .limit(1).execute()
    total_snaps = count_res.count or 0
    for sig in uoa_signals:
        ts_key = sig["tradingsymbol"]
        if ts_key not in _signal_history:
            _signal_history[ts_key] = []
        if ts_new not in _signal_history[ts_key]:
            _signal_history[ts_key].append(ts_new)
        count = len(_signal_history[ts_key])
        sig["snapshot_count"] = count
        sig["persistence_pct"] = round(count / total_snaps * 100) if total_snaps > 0 else 0
        sig["first_seen"] = _signal_history[ts_key][0]

    def to_ist(ts):
        try:
            clean = ts.split('+')[0].split('Z')[0]
            dt = datetime.fromisoformat(clean).replace(tzinfo=timezone.utc)
            ist = dt.hour * 60 + dt.minute + 330
            return f"{(ist//60)%24:02d}:{ist%60:02d}"
        except:
            return ts[11:16]

    base_result = {
        "timestamp":         ts_new,
        "open_timestamp":    ts_open,
        "open_time":         to_ist(ts_open),
        "close_time":        to_ist(ts_new),
        "date":              today,
        "all_signals":       uoa_signals,  # full, unsliced -- zone filter + [:50] applied in _finalize_uoa_result
        "snapshot_count":    total_snaps,
        "mins_to_close":     max(0, mins_to_close),
        "is_post_market":    post_market,
        "market_close_time": "15:40",
    }

    # Cache the unfiltered base — strike_zone filtering never invalidates this
    _uoa_cache_by_date[today] = {"result": base_result, "time": time_module.time()}
    # Keep the cache from growing unbounded across every date ever queried --
    # a handful of recent entries is plenty.
    if len(_uoa_cache_by_date) > 10:
        oldest_key = min(_uoa_cache_by_date, key=lambda k: _uoa_cache_by_date[k]["time"])
        del _uoa_cache_by_date[oldest_key]
    print(f"[UOA] Computed fresh — {len(uoa_signals)} signals, cached for {cache_ttl}s")
    return _finalize_uoa_result(base_result, strike_zone)


def _finalize_uoa_result(base_result: dict, strike_zone: str) -> dict:
    """Applies the ATM/±1/±2/±5/±10/All filter and the top-50 cap to a
    cached (or freshly computed) base result's full signal list. Cheap --
    no DB access -- so this runs on every call regardless of cache state."""
    all_signals = base_result["all_signals"]
    filtered = [s for s in all_signals if in_zone(s.get("strikes_away"), strike_zone)]
    result = {k: v for k, v in base_result.items() if k != "all_signals"}
    result["total"] = len(filtered)
    result["signals"] = filtered[:50]
    result["strike_zone"] = strike_zone
    return result
