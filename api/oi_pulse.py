from utils.db import get_supabase
from datetime import datetime, timezone, timedelta
from collections import defaultdict
import time as time_module
import threading

# Simple in-memory cache — avoids repeated heavy queries
_pulse_cache: dict = {}
_pulse_cache_time: float = 0
PULSE_CACHE_TTL = 60  # seconds post-market, 15s during market

# Oct 15 2026: same thundering-herd fix as api/vix_pulse.py's _vix_lock --
# the 15s-during-market cache check below was check-then-fetch with no
# lock, so every concurrent poller saw a stale cache at the same instant
# and each independently called kite.quote() for the whole stock+index
# universe, compounding the same Kite rate-limit bursts seen live during
# the Oct 15 demo. Only the live-price fetch inside get_oi_pulse() needs
# the lock (that's the only Kite call here); the rest of the function is
# pure DB work and unaffected.
_pulse_lock = threading.Lock()

# BUG FIX (Aug 26 2026): was a hardcoded, independently-maintained copy of
# the symbol list -- silently drifted out of sync every time a symbol got
# added elsewhere (found while adding 21 new F&O stocks; this file would
# have kept excluding all of them from OI Pulse without this fix).
#
# BUG FIX #2 (Sep 17 2026): the fix above only helped at import time -- it
# built STOCK_NSE_MAP/ALL_SYMBOLS as one-off snapshots via dict/list
# comprehension, which are brand new objects, NOT the same list api.iv_analysis
# mutates in place. So the daily 8:35am refresh job (which updates
# api.iv_analysis.SYMBOLS live, same trick main.py's TOP30 relies on) never
# reached this file -- it would keep serving whatever universe existed at
# the last full redeploy until the next one. Now computed fresh on every
# call instead of frozen once at import.
INDEX_NSE_MAP = {
    "NIFTY":     "NSE:NIFTY 50",
    "BANKNIFTY": "NSE:NIFTY BANK",
    "FINNIFTY":  "NSE:NIFTY FIN SERVICE",
}

def _stock_nse_map():
    from api.iv_analysis import SYMBOLS as _live_symbols
    return {s: f"NSE:{s}" for s in _live_symbols if s not in INDEX_NSE_MAP}

def _all_symbols():
    return list(INDEX_NSE_MAP.keys()) + list(_stock_nse_map().keys())

MARKET_OPEN_UTC  = 3 * 60 + 45   # 03:45 UTC = 09:15 IST
# BUG FIX (Aug 3 2026): was 10:00 UTC (15:30 IST) — CAS goes live today,
# F&O trades until 15:40 IST now.
MARKET_CLOSE_UTC = 10 * 60 + 10   # 10:10 UTC = 15:40 IST


def is_market_ts(ts: str) -> bool:
    try:
        hour = int(ts[11:13])
        minute = int(ts[14:16])
        total = hour * 60 + minute
        return MARKET_OPEN_UTC <= total <= MARKET_CLOSE_UTC
    except:
        return False


def is_market_hours() -> bool:
    now_utc = datetime.now(timezone.utc)
    # Special sessions (e.g. Diwali Muhurat on a Sunday) count as live
    try:
        from utils.market_calendar import is_special_session
        if is_special_session(now_utc + timedelta(hours=5, minutes=30)):
            return True
    except Exception:
        pass
    if now_utc.weekday() >= 5:
        return False
    # Nov 10 2026: weekday NSE holidays (e.g. Diwali Balipratipada) used to
    # count as live hours, so Pulse took the live path: live quotes equal the
    # previous close (price change 0%) while OI still came from the last real
    # session. Treat a holiday like the weekend so the screens show the last
    # trading day's full EOD numbers instead.
    try:
        from utils.market_calendar import is_trading_day
        if not is_trading_day((now_utc + timedelta(hours=5, minutes=30)).date()):
            return False
    except Exception:
        pass
    total = now_utc.hour * 60 + now_utc.minute
    return MARKET_OPEN_UTC <= total <= MARKET_CLOSE_UTC


def classify(oi_chg_pct, price_chg_pct):
    MIN_PRICE_CHG = 0.3  # minimum price move to confirm signal
    if oi_chg_pct > 0 and price_chg_pct >= MIN_PRICE_CHG:
        return "LONG_BUILDUP",   "Long Buildup",   "text-emerald-400", "bg-emerald-950/30", "border-emerald-800/40"
    if oi_chg_pct > 0 and price_chg_pct <= -MIN_PRICE_CHG:
        return "SHORT_BUILDUP",  "Short Buildup",  "text-red-400",     "bg-red-950/30",     "border-red-800/40"
    if oi_chg_pct < 0 and price_chg_pct >= MIN_PRICE_CHG:
        return "SHORT_COVERING", "Short Covering", "text-cyan-400",    "bg-cyan-950/30",    "border-cyan-800/40"
    if oi_chg_pct < 0 and price_chg_pct <= -MIN_PRICE_CHG:
        return "LONG_UNWINDING", "Long Unwinding", "text-orange-400",  "bg-orange-950/30",  "border-orange-800/40"
    return "NEUTRAL", "Neutral", "text-gray-400", "bg-gray-900/30", "border-gray-800"


def get_nearest_expiry_per_symbol(supabase, timestamp: str) -> dict:
    today = timestamp[:10]
    result = supabase.from_("oi_snapshots")\
        .select("symbol, expiry")\
        .eq("timestamp", timestamp)\
        .gte("expiry", today)\
        .execute()
    nearest = {}
    for r in (result.data or []):
        sym = r["symbol"]
        exp = r["expiry"]
        if exp and (sym not in nearest or exp < nearest[sym]):
            nearest[sym] = exp
    return nearest


def fetch_fut_oi_for_timestamp(supabase, timestamp: str) -> dict:
    """BUG FIX (Aug 3 2026): was summing OI across BOTH near-month and
    far-month FUT contracts for every symbol -- e.g. MUTHOOTFIN's real
    August OI (~8.5M) plus its brand-new, much smaller September OI
    (~175K) got added together into one blended number. Since the two
    contracts move at very different rates (a small far-month contract
    can swing 10-20% on tiny volume while the near-month barely moves),
    the combined change % was frequently nonsensical -- e.g. showing
    +157.5% OI change on the Market Pulse 'Highest OI Buildup' card when
    the actual near-month contract alone had moved a normal, sane amount.
    This is the exact same bug already found and fixed in
    fetch_fut_volume_for_timestamp on 20-Jul-2026 -- that fix was never
    carried over to this sibling function. Now restricted to nearest
    expiry per symbol only, matching the volume function's pattern
    exactly so both agree."""
    result = supabase.from_("oi_snapshots")\
        .select("symbol, expiry, oi")\
        .eq("timestamp", timestamp)\
        .eq("option_type", "FUT")\
        .limit(5000)\
        .execute()
    rows = result.data or []
    nearest_expiry: dict = {}
    for r in rows:
        sym, exp = r["symbol"], r.get("expiry")
        if exp and (sym not in nearest_expiry or exp < nearest_expiry[sym]):
            nearest_expiry[sym] = exp
    fut_oi = defaultdict(int)
    for r in rows:
        sym = r["symbol"]
        if r.get("expiry") == nearest_expiry.get(sym):
            fut_oi[sym] += r["oi"] or 0
    return fut_oi


def fetch_fut_oi_next_for_timestamp(supabase, timestamp: str) -> dict:
    """(Aug 22 2026): sibling to fetch_fut_oi_for_timestamp above, but
    returns each symbol's SECOND-nearest (next-month) FUT OI instead of
    nearest. Used to show next-month OI change alongside current-month on
    Market Pulse, so a spike close to expiry can be checked against
    whether it's genuine positioning (shows up in next-month too) or just
    rollover (only shows up as near-month leaving)."""
    result = supabase.from_("oi_snapshots")\
        .select("symbol, expiry, oi")\
        .eq("timestamp", timestamp)\
        .eq("option_type", "FUT")\
        .limit(5000)\
        .execute()
    rows = result.data or []
    expiries_by_sym: dict = defaultdict(set)
    for r in rows:
        sym, exp = r["symbol"], r.get("expiry")
        if exp:
            expiries_by_sym[sym].add(exp)
    next_expiry: dict = {}
    for sym, exps in expiries_by_sym.items():
        sorted_exps = sorted(exps)
        if len(sorted_exps) > 1:
            next_expiry[sym] = sorted_exps[1]
    fut_oi_next = defaultdict(int)
    for r in rows:
        sym = r["symbol"]
        if r.get("expiry") == next_expiry.get(sym):
            fut_oi_next[sym] += r["oi"] or 0
    return fut_oi_next


def fetch_fut_volume_for_timestamp(supabase, timestamp: str) -> dict:
    """BUG FIX (Jul 20 2026): live path never fetched volume at all, so
    vol_ratio/vol_surge (used by the 'Vol Surge Leaders' card) were only
    ever computed in the post-market EOD function -- during live market
    hours those fields were simply missing, making the card always show
    empty regardless of what was actually happening intraday.

    BUG FIX #2 (same day): initial version summed volume across BOTH
    near-month and far-month FUT contracts, inflating the ratio ~1.3-1.4x
    vs the Volume + OI Breakout card, which correctly uses front-month
    only. Now restricted to nearest expiry per symbol so both cards agree."""
    result = supabase.from_("oi_snapshots")\
        .select("symbol, expiry, volume")\
        .eq("timestamp", timestamp)\
        .eq("option_type", "FUT")\
        .limit(5000)\
        .execute()
    rows = result.data or []
    nearest_expiry: dict = {}
    for r in rows:
        sym, exp = r["symbol"], r.get("expiry")
        if exp and (sym not in nearest_expiry or exp < nearest_expiry[sym]):
            nearest_expiry[sym] = exp
    fut_vol = defaultdict(int)
    for r in rows:
        sym = r["symbol"]
        if r.get("expiry") == nearest_expiry.get(sym):
            fut_vol[sym] += r["volume"] or 0
    return fut_vol


def fetch_avg_vol_5d(supabase, before_date: str) -> dict:
    """Same 5-day average volume logic already used in the EOD path,
    reused here so the live path can compute vol_ratio too."""
    hist_start = (datetime.strptime(before_date, '%Y-%m-%d') - timedelta(days=10)).strftime('%Y-%m-%d')
    result = supabase.from_("daily_oi_summary")\
        .select("symbol, trade_date, fut_vol")\
        .gte("trade_date", hist_start)\
        .lt("trade_date", before_date)\
        .gt("fut_vol", 0)\
        .order("trade_date", desc=True)\
        .limit(5000)\
        .execute()  # 5 days x 223 stocks is already more than 1000
    vol_hist_map: dict = {}
    for r in (result.data or []):
        s = r["symbol"]
        vol_hist_map.setdefault(s, []).append(int(r["fut_vol"]))
    return {s: sum(v[:5]) / len(v[:5]) for s, v in vol_hist_map.items() if v}


def _has_stock_data_at(supabase, timestamp: str) -> bool:
    """(Aug 27 2026): checks whether a representative stock (not just
    NIFTY) actually has options data near this timestamp. Used to fix a
    bug where get_prev_market_timestamp/get_latest_market_timestamp
    picked whatever timestamp NIFTY's own capture landed on, then
    fetch_oi_for_timestamp did an EXACT match against that timestamp for
    every stock too -- but on days where the (much larger) stock batch
    takes a bit longer than the 3 indices to land, that exact timestamp
    genuinely has zero stock rows, silently zeroing out oi_prev/oi_now
    for every single stock while indices kept working fine.

    BUG FIX (Sep 18 2026): this itself still used an EXACT timestamp
    match against RELIANCE, which turned out to fail routinely -- NIFTY
    and RELIANCE simply don't land on the identical timestamp string
    within a capture cycle (confirmed live: 0 rows at RELIANCE for
    NIFTY's own latest timestamp). That made get_latest_market_timestamp
    fail this check for every one of today's candidate timestamps and
    fall all the way back to yesterday's date -- Market Pulse/Breadth
    showing "yesterday's data" despite today's captures running fine.
    Widened to a small window around the anchor, same fix pattern
    already applied to the OI-value fetch itself."""
    from datetime import datetime as _dt, timedelta as _td
    anchor_dt = _dt.fromisoformat(timestamp.replace("Z", "+00:00"))
    window_start = (anchor_dt - _td(seconds=90)).isoformat()
    window_end = (anchor_dt + _td(seconds=90)).isoformat()
    result = supabase.from_("oi_snapshots")\
        .select("symbol")\
        .eq("symbol", "RELIANCE")\
        .gte("timestamp", window_start)\
        .lte("timestamp", window_end)\
        .in_("option_type", ["CE", "PE"])\
        .limit(1)\
        .execute()
    return bool(result.data)


def fetch_oi_for_timestamp(supabase, timestamp: str, nearest_expiry_map: dict = None):
    all_rows = []
    for offset in range(0, 500000, 1000):
        batch = supabase.from_("oi_snapshots")\
            .select("symbol, oi, expiry")\
            .eq("timestamp", timestamp)\
            .in_("option_type", ["CE", "PE"])\
            .range(offset, offset + 999)\
            .execute()
        if not batch.data:
            break
        all_rows.extend(batch.data)
        if len(batch.data) < 1000:
            break

    if not nearest_expiry_map:
        return all_rows

    filtered = []
    for r in all_rows:
        sym = r["symbol"]
        nearest = nearest_expiry_map.get(sym)
        if nearest and r.get("expiry") == nearest:
            filtered.append(r)
        elif not nearest:
            filtered.append(r)
    return filtered


def fetch_oi_window_summed(supabase, anchor_timestamp: str, nearest_expiry_map: dict = None, window_minutes: float = 1.5):
    """BUG FIX (Sep 17 2026): fetch_oi_for_timestamp() above does an EXACT
    match against one anchor timestamp -- but a ~210-stock capture cycle
    writes its rows one after another, not all at the identical second, so
    any strike whose row landed even a few seconds off the anchor was
    silently missing. Downstream this zeroed out oi_now for whichever
    stocks got unlucky on a given request, making Market Breadth's "N F&O
    symbols" count flicker between a partial number and the true one
    depending on exactly which timestamp a request happened to anchor on --
    same root bug class already fixed this way in uoa.py/options_jungle.py/
    oi_profile.py, just missed here.

    Fix: pull every row in a window ending at the anchor, keep only the
    LATEST row per (symbol, expiry, strike, option_type) so OI isn't
    double-counted across multiple 5-min snapshots in that window, then sum
    per symbol. Returns a plain {symbol: summed_oi} dict.
    """
    from datetime import datetime as _dt, timedelta as _td
    anchor_dt = _dt.fromisoformat(anchor_timestamp.replace("Z", "+00:00"))
    window_start = (anchor_dt - _td(minutes=window_minutes)).isoformat()

    latest_by_key = {}
    for offset in range(0, 1000000, 1000):
        batch = supabase.from_("oi_snapshots")\
            .select("symbol, oi, expiry, strike, option_type, timestamp")\
            .gte("timestamp", window_start)\
            .lte("timestamp", anchor_timestamp)\
            .in_("option_type", ["CE", "PE"])\
            .range(offset, offset + 999)\
            .execute()
        if not batch.data:
            break
        for r in batch.data:
            sym = r["symbol"]
            if nearest_expiry_map:
                nearest = nearest_expiry_map.get(sym)
                if nearest and r.get("expiry") != nearest:
                    continue
            key = (sym, r.get("expiry"), r.get("strike"), r.get("option_type"))
            existing = latest_by_key.get(key)
            if existing is None or r["timestamp"] > existing["timestamp"]:
                latest_by_key[key] = r
        if len(batch.data) < 1000:
            break

    summed: dict = defaultdict(int)
    for r in latest_by_key.values():
        summed[r["symbol"]] += r["oi"] or 0
    return summed


def get_latest_market_timestamp(supabase):
    """Find most recent trading day that has market-hours data"""
    for days_back in range(6):
        check_date = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime('%Y-%m-%d')
        result = supabase.from_("oi_snapshots")\
            .select("timestamp")\
            .eq("symbol", "NIFTY")\
            .gte("timestamp", f"{check_date}T00:00:00+00:00")\
            .lt("timestamp", f"{check_date}T23:59:59+00:00")\
            .order("timestamp", desc=True)\
            .limit(100)\
            .execute()
        for r in (result.data or []):
            # BUG FIX (Aug 27 2026): was returning as soon as an index
            # timestamp passed is_market_ts, even if stocks hadn't landed
            # for that exact timestamp yet -- see _has_stock_data_at doc.
            if is_market_ts(r["timestamp"]) and _has_stock_data_at(supabase, r["timestamp"]):
                return r["timestamp"]
    return None


def get_prev_market_timestamp(supabase, current_date: str):
    """Get FIRST snapshot of the SAME trading day — intraday comparison"""
    result = supabase.from_("oi_snapshots")\
        .select("timestamp")\
        .eq("symbol", "NIFTY")\
        .gte("timestamp", f"{current_date}T03:30:00+00:00")\
        .lt("timestamp", f"{current_date}T10:30:00+00:00")\
        .order("timestamp", desc=False)\
        .limit(10)\
        .execute()
    for r in (result.data or []):
        # BUG FIX (Aug 27 2026): same fix as get_latest_market_timestamp --
        # was picking NIFTY's own first timestamp even when stocks (a much
        # larger batch) hadn't finished landing for that exact moment yet.
        if is_market_ts(r["timestamp"]) and _has_stock_data_at(supabase, r["timestamp"]):
            return r["timestamp"]
    # Fallback to previous day EOD
    result2 = supabase.from_("oi_snapshots")\
        .select("timestamp")\
        .eq("symbol", "NIFTY")\
        .lt("timestamp", f"{current_date}T03:30:00+00:00")\
        .order("timestamp", desc=True)\
        .limit(100)\
        .execute()
    for r in (result2.data or []):
        if is_market_ts(r["timestamp"]):
            return r["timestamp"]
    return result2.data[0]["timestamp"] if result2.data else None


def get_timestamps_for_date(supabase, date_str: str) -> list:
    result = supabase.from_("oi_snapshots")\
        .select("timestamp")\
        .eq("symbol", "NIFTY")\
        .gte("timestamp", f"{date_str}T00:00:00+00:00")\
        .lt("timestamp", f"{date_str}T23:59:59+00:00")\
        .order("timestamp", desc=False)\
        .limit(500)\
        .execute()
    return sorted(set(r["timestamp"] for r in (result.data or [])))


def to_ist(ts: str) -> str:
    try:
        clean = ts.split('+')[0].split('Z')[0]
        if '.' in clean:
            base, frac = clean.split('.')
            clean = f"{base}.{frac[:6].ljust(6, '0')}"
        dt = datetime.fromisoformat(clean).replace(tzinfo=timezone.utc)
        ist = dt.hour * 60 + dt.minute + 330
        return f"{(ist // 60) % 24:02d}:{ist % 60:02d}"
    except:
        return ts[11:16]
def _get_eod_pulse(supabase):
    """Post-market: serve clean EOD numbers from daily_oi_summary."""
    global _pulse_cache, _pulse_cache_time

    import pytz
    ist = pytz.timezone('Asia/Kolkata')
    now_ist = datetime.now(ist)
    # Use last available date from DB (handles holidays + weekends correctly)
    try:
        last_res = supabase.from_("daily_oi_summary")\
            .select("trade_date")\
            .order("trade_date", desc=True)\
            .limit(1)\
            .execute()
        last_trading_day = last_res.data[0]["trade_date"] if last_res.data else now_ist.date().isoformat()
    except:
        last_trading_day = now_ist.date().isoformat()

    # BUG FIX (Sep 12 2026): intermittent httpx.RemoteProtocolError
    # (ConnectionTerminated) -- a transient Supabase/PostgREST connection
    # reset, hits this even though daily_oi_summary is a small/fast table.
    # One retry clears it since the reset doesn't repeat back to back.
    def _q_rows():
        return supabase.from_("daily_oi_summary")\
            .select("symbol, oi_chg_pct, fut_oi_chg_pct, fut_oi_chg_pct_next, fut_oi_close, fut_oi_close_next, price_chg_pct, close_price, fut_vol")\
            .eq("trade_date", last_trading_day)\
            .limit(500)\
            .execute()
    try:
        rows = _q_rows()
    except Exception as e:
        print(f"[OI-PULSE] rows query failed, retrying once: {e}")
        rows = _q_rows()

    # Fetch 5-day avg volume for vol_ratio computation
    from datetime import timedelta
    vol_hist_start = (now_ist.date() - timedelta(days=10)).isoformat()
    vol_hist_res = supabase.from_("daily_oi_summary")\
        .select("symbol, trade_date, fut_vol")\
        .gte("trade_date", vol_hist_start)\
        .lt("trade_date", last_trading_day)\
        .gt("fut_vol", 0)\
        .order("trade_date", desc=True)\
        .limit(5000)\
        .execute()  # 5 days x 223 stocks is already more than 1000
    vol_hist_map = {}
    for r in (vol_hist_res.data or []):
        s = r["symbol"]
        if s not in vol_hist_map:
            vol_hist_map[s] = []
        vol_hist_map[s].append(int(r["fut_vol"]))
    avg_vol_map = {s: sum(v[:5])/len(v[:5]) for s, v in vol_hist_map.items() if v}

    if not rows.data:
        return {"items": [], "count": 0, "message": "No EOD data available"}

    cmp_res = supabase.from_("cmp_prices")\
        .select("symbol, cmp")\
        .order("timestamp", desc=True)\
        .limit(500)\
        .execute()
    cmp_map = {}
    seen = set()
    for r in (cmp_res.data or []):
        if r["symbol"] not in seen:
            cmp_map[r["symbol"]] = float(r["cmp"])
            seen.add(r["symbol"])
    from utils.final_price import official_closes
    cmp_map.update(official_closes(supabase))

    try:
        from utils.corp_action import flagged_days
        _ca_flags = flagged_days(supabase)
    except Exception:
        _ca_flags = frozenset()

    items = []
    for r in rows.data:
        sym = r["symbol"]
        # BUG FIX (Oct 14 2026): this used to fall back to the unrelated
        # options+futures combined `oi_chg_pct` whenever fut_oi_chg_pct was
        # 0 -- treating a genuinely flat futures-OI day the same as "no FUT
        # data for this symbol". That's wrong: 0.0 is a real, valid value
        # (near-month FUT OI simply didn't move today), not a sentinel for
        # missing data. Caught via INDIANB on 2026-10-14: its near-month FUT
        # OI was flat (fut_oi_chg_pct=0.0, correctly NEUTRAL in the EOD
        # report), but this scanner displayed +18.47% -- the symbol's total
        # OI change (options+futures combined) from oi_chg_pct -- as if it
        # were the FUT change, and fed that same wrong number into
        # classify() below, so the signal/badge was wrong too. Only fall
        # back when fut_oi_chg_pct is actually missing (None/absent), never
        # when it's a real zero.
        _fut_raw = r.get("fut_oi_chg_pct")
        fut_oi_chg = float(_fut_raw) if _fut_raw is not None else None
        oi_chg = fut_oi_chg if fut_oi_chg is not None else round(float(r.get("oi_chg_pct") or 0), 2)
        _next_raw = r.get("fut_oi_chg_pct_next")
        fut_oi_chg_next = round(float(_next_raw), 2) if _next_raw is not None else None
        from utils.oi_math import combined_oi_pct
        fut_oi_chg_combined = combined_oi_pct(r.get("fut_oi_close"), oi_chg, r.get("fut_oi_close_next"), fut_oi_chg_next)
        price_chg = round(float(r.get("price_chg_pct") or 0), 2)
        ltp = cmp_map.get(sym, 0)
        is_index = sym in INDEX_NSE_MAP
        # Nov 19 2026: when the near month is being drained by rollover and the two months combined point the other
        # way, label the stock by the combined direction (near month alone would call it unwinding).
        _sig_oi = oi_chg
        if fut_oi_chg_combined is not None and (oi_chg > 0) != (fut_oi_chg_combined > 0):
            _sig_oi = fut_oi_chg_combined
        signal, label, color, bg, border = classify(_sig_oi, price_chg)
        if (sym.upper(), str(last_trading_day)[:10]) in _ca_flags:  # split / bonus day: no buildup tag, same as every other page
            signal, label, color, bg, border = classify(0, 0)
        today_vol = int(r.get("fut_vol") or 0)
        avg_vol = avg_vol_map.get(sym, 0)
        vol_ratio = round(today_vol / avg_vol, 2) if avg_vol > 0 else None
        vol_surge = vol_ratio is not None and vol_ratio >= 1.5

        items.append({
            "symbol":        sym,
            "is_index":      is_index,
            "oi_chg_pct":    oi_chg,
            "fut_oi_chg_pct_next": fut_oi_chg_next,
            "fut_oi_chg_pct_combined": fut_oi_chg_combined,
            "fut_oi_close":  r.get("fut_oi_close"),
            "fut_oi_close_next": r.get("fut_oi_close_next"),
            "price_chg_pct": price_chg,
            "ltp":           ltp,
            "signal":        signal,
            "label":         label,
            "color":         color,
            "bg":            bg,
            "border":        border,
            "has_fut_data":  True,
            "oi_now":        0,
            "oi_prev":       0,
            "fut_oi_now":    0,
            "fut_oi_prev":   0,
            "vol_surge":     vol_surge,
            "vol_ratio":     vol_ratio,
            "vol_today":     today_vol,
        })

    items.sort(key=lambda x: abs(x["oi_chg_pct"]), reverse=True)

    result = {
        "items":       items,
        "count":       len(items),
        "active_date": last_trading_day,
        "is_live":     False,
        "is_eod":      True,
        "open_time":   "09:15",
        "close_time":  "15:40",
        "snapshots":   76,
    }

    _pulse_cache = result
    _pulse_cache_time = time_module.time()
    return result

def get_oi_pulse():
    global _pulse_cache, _pulse_cache_time
    supabase = get_supabase()

    # BUG FIX (Oct 18 2026): the post-market branch used to call
    # _get_eod_pulse() unconditionally, skipping the cache check below
    # entirely -- so outside market hours (i.e. most of the day, every
    # evening and all weekend) EVERY request redid the full EOD computation
    # (4 sequential Supabase round-trips) from scratch, measured at ~3.5s on
    # the live site, the single biggest contributor to the homepage feeling
    # slow. EOD numbers don't change at all until the next session opens,
    # so they deserve an even longer cache than the 15s intraday one, not a
    # bypass of caching altogether.
    EOD_CACHE_TTL = 300
    if not is_market_hours():
        if _pulse_cache and _pulse_cache.get("is_eod") and (time_module.time() - _pulse_cache_time) < EOD_CACHE_TTL:
            return _pulse_cache
        with _pulse_lock:
            if _pulse_cache and _pulse_cache.get("is_eod") and (time_module.time() - _pulse_cache_time) < EOD_CACHE_TTL:
                return _pulse_cache
            return _get_eod_pulse(supabase)

    # During market: use in-memory cache (15s TTL)
    if _pulse_cache and (time_module.time() - _pulse_cache_time) < 15:
        return _pulse_cache

    with _pulse_lock:
        # Double-check: another thread may have refilled the cache while
        # we were waiting for the lock -- if so, reuse it instead of
        # redoing all this DB work and another kite.quote() call.
        if _pulse_cache and (time_module.time() - _pulse_cache_time) < 15:
            return _pulse_cache
        return _compute_oi_pulse(supabase)


def _compute_oi_pulse(supabase):
    global _pulse_cache, _pulse_cache_time
    live = is_market_hours()

    # Step 1: Get latest market-hours snapshot
    ts_new = get_latest_market_timestamp(supabase)
    if not ts_new:
        return {"items": [], "count": 0, "message": "No market data found for today"}

    active_date = ts_new[:10]
    today_ts = get_timestamps_for_date(supabase, active_date)

    # Step 2: Get first snapshot of same day (intraday comparison)
    ts_old = get_prev_market_timestamp(supabase, active_date)
    if not ts_old:
        ts_old = today_ts[0] if today_ts else ts_new

    # Step 3a: Futures OI for directional signals
    fut_oi_old = fetch_fut_oi_for_timestamp(supabase, ts_old)
    fut_oi_new = fetch_fut_oi_for_timestamp(supabase, ts_new)
    # (Aug 22 2026): next-month OI too, so a near-expiry spike can be
    # checked against whether it's genuine or just rollover.
    fut_oi_old_next = fetch_fut_oi_next_for_timestamp(supabase, ts_old)
    fut_oi_new_next = fetch_fut_oi_next_for_timestamp(supabase, ts_new)
    # Dec 28 2026: on an approved split / bonus day yesterday's OI is still counted in old shares
    from services.corp_actions import day_factors
    _split = day_factors(supabase, active_date)
    for _s, _f in _split.items():
        for _m in (fut_oi_old, fut_oi_old_next):
            if _s in _m:
                _m[_s] = _m[_s] * _f

    # Step 3a-2: Live volume + 5-day average, for Vol Surge Leaders
    fut_vol_new = fetch_fut_volume_for_timestamp(supabase, ts_new)
    avg_vol_map = fetch_avg_vol_5d(supabase, active_date)

    # Step 3b: Options OI for activity display
    nearest_expiry_map = get_nearest_expiry_per_symbol(supabase, ts_new)
    # BUG FIX (Sep 17 2026): was exact-timestamp matching (fetch_oi_for_timestamp),
    # which silently dropped any stock whose row didn't land at the identical
    # second as the chosen anchor. See fetch_oi_window_summed's docstring.
    oi_old = fetch_oi_window_summed(supabase, ts_old, nearest_expiry_map)
    oi_new = fetch_oi_window_summed(supabase, ts_new, nearest_expiry_map)

    has_futures_data = len(fut_oi_new) > 0

    # Step 4: Get prices
    prices = {}
    if live:
        try:
            from services.kite_auth import get_kite_client
            kite = get_kite_client()
            all_map = {**INDEX_NSE_MAP, **_stock_nse_map()}
            quotes = kite.quote(list(all_map.values()))
            for sym, key in all_map.items():
                if key in quotes:
                    q = quotes[key]
                    prev = q.get("ohlc", {}).get("close", q["last_price"])
                    prices[sym] = {"ltp": q["last_price"], "prev_close": prev}
        except Exception as e:
            print(f"[OI Pulse] Live price fetch failed: {e}")

    if not prices:
        # Get today's latest CMP
        cmp_result = supabase.from_("cmp_prices")\
            .select("symbol, cmp, timestamp")\
            .gte("timestamp", f"{active_date}T00:00:00+00:00")\
            .lt("timestamp", f"{active_date}T23:59:59+00:00")\
            .order("timestamp", desc=True)\
            .limit(2000)\
            .execute()
        last_cmp: dict = {}
        for r in (cmp_result.data or []):  # newest first (oldest-first with a limit stopped at about 11 am)
            last_cmp.setdefault(r["symbol"], float(r["cmp"]))

        # Get previous day's official close as prev_close
        # BUG FIX (Oct 5 2026), part 1: the prev-trading-day DATE selection
        # here used to only skip weekends (weekday<5), not NSE holidays --
        # a third hand-copied instance of the duplicated-date-logic bug
        # already fixed in api/cpr.py's _get_prev_trading_day. Delegate to
        # the shared, holiday-aware helper instead of reimplementing it.
        #
        # BUG FIX (Oct 5 2026), part 2 -- the bigger one: even with the
        # right date, sourcing "prev_close" from cmp_prices' last intraday
        # LTP snapshot of that day is wrong. cmp_prices is captured by
        # continuous-session polling (every few minutes) and its last row
        # for a day is whatever LTP happened to be at the last poll before
        # the job stopped -- NOT the exchange's official closing price.
        # NSE's official close is set by a separate closing-auction process
        # after 15:30 IST and can differ meaningfully from the last traded
        # price in continuous trading (confirmed live: ANGELONE's last
        # cmp_prices row on Oct 1 was 276.80 at 15:38 IST, but Kite's
        # official daily candle close -- what cpr_levels.prev_close already
        # correctly stores -- was 283.75, a ~2.5% gap). That gap alone
        # explained the scanner still showing BSE +4.39%/ANGELONE +3.03%/
        # KALYANKJIL +5.36% even after fixing the date-selection bug above.
        # cpr_levels.prev_close is sourced from Kite's historical daily
        # candle (the authoritative close) and was already fixed in commit
        # 18e0d85 -- read prev_close from there first, and only fall back
        # to the cmp_prices approximation for a symbol cpr_levels doesn't
        # have (e.g. not yet covered by the EOD CPR job).
        from utils.market_calendar import get_prev_trading_day
        active_dt = datetime.strptime(active_date, '%Y-%m-%d').date()
        prev_date = get_prev_trading_day(active_dt).strftime('%Y-%m-%d')

        prev_close_map: dict = {}
        cpr_prev_result = supabase.from_("cpr_levels")\
            .select("symbol, prev_close")\
            .eq("trade_date", active_date)\
            .execute()
        for r in (cpr_prev_result.data or []):
            if r.get("prev_close") is not None:
                prev_close_map[r["symbol"]] = float(r["prev_close"])

        missing_syms = [s for s in last_cmp if s not in prev_close_map]
        if missing_syms:
            prev_cmp_result = supabase.from_("cmp_prices")\
                .select("symbol, cmp")\
                .gte("timestamp", f"{prev_date}T00:00:00+00:00")\
                .lt("timestamp", f"{prev_date}T23:59:59+00:00")\
                .order("timestamp", desc=True)\
                .limit(500)\
                .execute()
            seen_prev = set()
            for r in (prev_cmp_result.data or []):
                if r["symbol"] in missing_syms and r["symbol"] not in seen_prev:
                    prev_close_map[r["symbol"]] = float(r["cmp"])
                    seen_prev.add(r["symbol"])

        for sym in last_cmp:
            prices[sym] = {
                "ltp": last_cmp[sym],
                "prev_close": prev_close_map.get(sym, last_cmp[sym])
            }

    # Step 5: Build items
    items = []
    for sym in _all_symbols():
        is_index = sym in INDEX_NSE_MAP
        o_old = oi_old.get(sym, 0)
        o_new = oi_new.get(sym, 0)
        if o_new == 0:
            continue

        oi_chg_pct = 0.0
        oi_chg_abs = 0
        if o_old > 0:
            oi_chg_pct = round((o_new - o_old) / o_old * 100, 2)
            oi_chg_abs = o_new - o_old

        price_chg_pct = 0.0
        ltp = None
        if sym in prices:
            ltp  = prices[sym]["ltp"]
            prev = prices[sym]["prev_close"]
            if prev and prev > 0:
                price_chg_pct = round((ltp - prev) / prev * 100, 2)

        # Nov 25 2026: index rows used the total OPTIONS OI of the nearest weekly chain (all strikes, calls + puts) --
        # on the first days of a fresh weekly that ramps up hard and says nothing about direction (NIFTY showed
        # +68% while its futures OI was +2.5%). Indices now use their near-month FUTURES OI like stocks do.
        _use_fut = has_futures_data and sym in fut_oi_new and (
            not is_index or (fut_oi_old.get(sym, 0) > 0 and fut_oi_new.get(sym, 0) > 0))
        if _use_fut:
            f_old = fut_oi_old.get(sym, 0)
            f_new = fut_oi_new.get(sym, 0)
            fut_chg_pct = round((f_new - f_old) / f_old * 100, 2) if f_old > 0 else 0
            signal, label, color, bg, border = classify(fut_chg_pct, price_chg_pct)
        else:
            signal, label, color, bg, border = classify(oi_chg_pct, price_chg_pct)

        # Use FUT OI chg for display if available for stocks
        display_oi_chg_pct = oi_chg_pct
        fut_oi_now = 0
        fut_oi_prev = 0
        if _use_fut:
            f_old = fut_oi_old.get(sym, 0)
            f_new = fut_oi_new.get(sym, 0)
            if f_old > 0:
                display_oi_chg_pct = round((f_new - f_old) / f_old * 100, 2)
            fut_oi_now  = f_new
            fut_oi_prev = f_old

        # (Aug 22 2026): next-month OI change + combined, same pattern as
        # the near-month figure above.
        fut_oi_chg_pct_next = None
        fut_oi_next_close = None
        if not is_index and sym in fut_oi_new_next:
            fn_old = fut_oi_old_next.get(sym, 0)
            fn_new = fut_oi_new_next.get(sym, 0)
            fut_oi_next_close = fn_new
            if fn_old > 0:
                fut_oi_chg_pct_next = round((fn_new - fn_old) / fn_old * 100, 2)
        from utils.oi_math import combined_oi_pct
        fut_oi_chg_pct_combined = combined_oi_pct(fut_oi_now, display_oi_chg_pct, fut_oi_next_close, fut_oi_chg_pct_next)

        items.append({
            "symbol":            sym,
            "is_index":          is_index,
            "oi_now":            o_new,
            "oi_prev":           o_old,
            "oi_chg_abs":        oi_chg_abs,
            "oi_chg_pct":        display_oi_chg_pct,
            "fut_oi_chg_pct_next": fut_oi_chg_pct_next,
            "fut_oi_chg_pct_combined": fut_oi_chg_pct_combined,
            "fut_oi_close":      fut_oi_now,
            "fut_oi_close_next": fut_oi_next_close,
            "fut_oi_now":        fut_oi_now,
            "fut_oi_prev":       fut_oi_prev,
            "has_fut_data":      has_futures_data and not is_index and sym in fut_oi_new,
            "ltp":               ltp,
            "price_chg_pct":     price_chg_pct,
            "signal":            signal,
            "label":             label,
            "color":             color,
            "bg":                bg,
            "border":            border,
            "vol_ratio":         (round(fut_vol_new.get(sym, 0) / avg_vol_map[sym], 2)
                                   if avg_vol_map.get(sym) else None),
            "vol_surge":         bool(avg_vol_map.get(sym) and
                                   (fut_vol_new.get(sym, 0) / avg_vol_map[sym]) >= 1.5),
        })

    items.sort(key=lambda x: (x["has_fut_data"], abs(x["oi_chg_pct"])), reverse=True)

    result = {
        "items":       items,
        "count":       len(items),
        "as_of":       datetime.now(timezone.utc).isoformat(),
        "active_date": active_date,
        "is_live":     live,
        "open_time":   to_ist(ts_old),
        "close_time":  to_ist(ts_new),
        "snapshots":   len(today_ts),
    }

    # Cache result
    _pulse_cache = result
    _pulse_cache_time = time_module.time()

    return result
