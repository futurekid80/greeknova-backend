"""Gamma Exposure (GEX) scanner — replaces the old single-strike OI-unwind
"Gamma Squeeze" heuristic with the actual dealer-gamma concept traders mean
by that name.

For every symbol (nearest active expiry), we back out implied volatility
from each strike's traded premium, compute that strike's Black-Scholes
gamma, and weight it by open interest to build a per-strike gamma exposure
profile across the whole option chain:

  - Call Wall  = the CE strike carrying the most gamma*OI  -> key resistance
  - Put Wall   = the PE strike carrying the most gamma*OI  -> key support
  - Net GEX    = signed sum of (call gamma*OI - put gamma*OI) across all
                 strikes -> is the market-maker book, in aggregate, long or
                 short gamma right now?
  - Flip point = the strike level where cumulative GEX (walking strikes low
                 to high) crosses from negative to positive -> the "zero
                 gamma" level separating a stabilizing (dealers long gamma,
                 hedging dampens moves) regime from an amplifying (dealers
                 short gamma, hedging accelerates moves) one.

NOTE ON UNITS: this has no lot-size table wired in (NSE lot sizes differ per
symbol and are revised quarterly — not tracked anywhere in this codebase
yet), so Net GEX / wall gamma values are in raw "gamma x OI" units, not
rupees. That's still exactly right for everything this page does — which
wall is bigger, where the flip point sits, whether a symbol is short or
long gamma — because lot size is just a constant per symbol and doesn't
change any of those comparisons *within* a symbol. It would only matter for
ranking absolute squeeze size *across* symbols in rupee terms, which this
page doesn't attempt yet.
"""
from utils.db import get_supabase
from datetime import datetime, timezone, date as date_type, timedelta
import time as time_module
import math

from api.uoa import is_market_hours, is_post_market
from services.black_scholes import (
    implied_vol76, bs76_price, bs76_gamma, bs76_delta, bs76_theta_per_day, bs76_vega_per_point, _norm_cdf,
)
from utils.market_calendar import trading_days_between
from utils.oi_levels import PAST as OI_LEVEL_PAST, oi_levels
from utils.option_level import days_left, implied_level, option_level, session_left, years_left
from services.fno_universe import LOT_SIZES

import httpx


def _paginated_fetch(build_query, page_size=1000, max_offset=200000, max_retries=3):
    """Runs `build_query(offset, offset+page_size-1)` in a loop, paging through
    a Supabase query via .range(), until a short page signals the end.

    Wrapped with a small retry-with-backoff on each page: Supabase's
    connection pool occasionally drops mid-loop with an
    httpx.RemoteProtocolError / ConnectionTerminated when a lot of .range()
    calls fire back-to-back on the same client — retrying that one page
    (rather than failing the whole endpoint) clears it almost every time.
    """
    rows = []
    for offset in range(0, max_offset, page_size):
        batch = None
        last_err = None
        for attempt in range(max_retries):
            try:
                batch = build_query(offset, offset + page_size - 1).execute()
                break
            except (httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadTimeout, httpx.ConnectTimeout) as e:
                last_err = e
                time_module.sleep(0.4 * (attempt + 1))
        if batch is None:
            raise last_err
        if not batch.data:
            break
        rows.extend(batch.data)
        if len(batch.data) < page_size:
            break
    return rows


_gex_cache: dict = {}
_gex_cache_time: float = 0
GEX_CACHE_TTL = 240  # 4 minutes, same cadence as the old scanner

RISK_FREE_RATE = 0.07  # rough India short-rate assumption; gamma is not
                        # very sensitive to this, so a fixed estimate is fine
MIN_OPEN_OI = 5000      # ignore illiquid strikes — same floor as before
MAX_STRIKE_MONEYNESS = 0.35  # ignore strikes more than 35% away from spot —
                              # deep OTM/ITM legs have near-zero gamma and
                              # unreliable IV solves (thin/stale quotes)
PROXIMITY_PCT = 1.5     # "on the verge" = within this % of a wall, not yet crossed
BREAKOUT_RANGE_PCT = 8.0  # "actively squeezing" = already past the wall, up to this
                           # far beyond it — further than that and it's just an old
                           # move, not a live squeeze event anymore
ALERT_LOOKBACK_MIN = 45   # how far back to pull live Alerts-feed events for
                           # confirming a squeeze at its exact wall strike

RV_LOOKBACK_SESSIONS = 10   # close-to-close realized vol window
RV_MIN_SESSIONS = 6         # fewer closes than this -> too noisy, report None
RV_LOOKBACK_CALENDAR_DAYS = 25  # buffer for weekends/holidays to get
                                 # RV_LOOKBACK_SESSIONS trading days
TRADING_DAYS_PER_YEAR = 252
IV_RICH_RATIO = 1.6   # atm_iv / realized_vol at/above this -> "IV rich".
                       # NOTE: IV structurally trades above RV most of the
                       # time (the volatility risk premium -- option sellers
                       # price in a cushion for the unknown), so a plain
                       # >1.0 or >1.3 threshold flags almost every stock on
                       # an ordinary day, not just the outliers. 1.6x is
                       # calibrated to catch names where the premium is
                       # stretched well past the normal VRP baseline --
                       # likely event risk (earnings, corporate action)
                       # rather than a pure gamma-mechanical squeeze.
IV_CHEAP_RATIO = 0.9   # at/below this -> "IV cheap" -- IV at or below
                        # realized vol is the genuinely rare, notable state
                        # (normally IV sits above RV), and the mechanically
                        # clean setup: real gamma amplification without an
                        # inflated premium or IV-crush risk on resolution


def _realized_vol_map(supabase, symbols, today_date):
    """Annualized close-to-close realized volatility per symbol, from the
    spot_daily_bars table (already backfilled/kept current via Kite
    historical_data by the spot-volume-scanner job -- see api/spot_volume_
    scanner.py) rather than a fresh Kite call per symbol on every GEX
    refresh, which would be slow and rate-limit-risky at ~200 symbols
    every few minutes.

    Returns {symbol: rv_decimal}, e.g. 0.284 for 28.4% annualized RV.
    Symbols with fewer than RV_MIN_SESSIONS closes in the lookback window
    are omitted (their IV/RV ratio will simply be null downstream, never
    a guessed number)."""
    cutoff = (today_date - timedelta(days=RV_LOOKBACK_CALENDAR_DAYS)).isoformat()
    bars = _paginated_fetch(lambda lo, hi: supabase.from_("spot_daily_bars")
        .select("symbol,trade_date,close")
        .gte("trade_date", cutoff)
        .lt("trade_date", today_date.isoformat())
        .order("trade_date")
        .range(lo, hi), max_offset=50000)

    by_symbol: dict = {}
    wanted = set(symbols)
    for r in bars:
        sym = r.get("symbol")
        if sym not in wanted:
            continue
        close = r.get("close")
        if close is None or close <= 0:
            continue
        by_symbol.setdefault(sym, []).append((r["trade_date"], float(close)))

    rv_map: dict = {}
    for sym, pts in by_symbol.items():
        pts.sort(key=lambda p: p[0])
        closes = [c for _, c in pts[-(RV_LOOKBACK_SESSIONS + 1):]]
        if len(closes) < RV_MIN_SESSIONS + 1:
            continue
        log_returns = [
            math.log(closes[i] / closes[i - 1])
            for i in range(1, len(closes))
            if closes[i - 1] > 0 and closes[i] > 0
        ]
        if len(log_returns) < RV_MIN_SESSIONS:
            continue
        mean_r = sum(log_returns) / len(log_returns)
        variance = sum((r - mean_r) ** 2 for r in log_returns) / (len(log_returns) - 1)
        daily_sigma = math.sqrt(variance)
        rv_map[sym] = daily_sigma * math.sqrt(TRADING_DAYS_PER_YEAR)
    return rv_map


IV_PCTILE_MIN_DAYS = 20      # need at least this many past sessions for a percentile
LIQ_THIN_VOL_LOTS = 50       # ATM day volume (lots) below this -> "THIN" flag
LIQ_THIN_OI_LOTS = 200       # ATM OI (lots) below this -> "THIN" flag


def _iv_hist_map(supabase, symbols, today_date):
    """{symbol: [past ATM IV % values]} from iv_history, excluding today.
    History only goes back to when iv_history started filling, so the
    caller reports the sample size next to any percentile."""
    cutoff = (today_date - timedelta(days=400)).isoformat()
    rows = _paginated_fetch(lambda lo, hi: supabase.from_("iv_history")
        .select("symbol,trade_date,atm_iv")
        .gte("trade_date", cutoff)
        .lt("trade_date", today_date.isoformat())
        .order("trade_date")
        .range(lo, hi), max_offset=100000)
    wanted = set(symbols)
    out: dict = {}
    for r in rows:
        sym = r.get("symbol")
        if sym not in wanted:
            continue
        try:
            v = float(r.get("atm_iv"))
        except (TypeError, ValueError):
            continue
        if v > 0:
            out.setdefault(sym, []).append(v)
    return out


_rvdist_cache = {"at": 0.0, "map": {}}
RVDIST_WINDOW = 20        # sessions per rolling realized-vol sample
RVDIST_MIN_SAMPLES = 60   # need at least this many samples for a usable range


def _rv_distribution_map(supabase, symbols, today_date, ttl=6 * 3600):
    """{symbol: [rolling 20-session annualised realized vol, past ~year]} from spot_daily_bars.
    Used as a stand-in IV percentile for stocks whose own IV history is still short.
    Cached for hours because it scans about a year of bars."""
    import time as _t
    if _rvdist_cache["map"] and _t.time() - _rvdist_cache["at"] < ttl:
        return _rvdist_cache["map"]
    cutoff = (today_date - timedelta(days=400)).isoformat()
    bars = _paginated_fetch(lambda lo, hi: supabase.from_("spot_daily_bars")
        .select("symbol,trade_date,close")
        .gte("trade_date", cutoff)
        .lt("trade_date", today_date.isoformat())
        .order("trade_date")
        .range(lo, hi), max_offset=120000)
    wanted = set(symbols)
    by_sym: dict = {}
    for r in bars:
        sym = r.get("symbol")
        c = r.get("close")
        if sym in wanted and c and c > 0:
            by_sym.setdefault(sym, []).append(float(c))
    out: dict = {}
    for sym, closes in by_sym.items():
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
        samples = []
        for i in range(RVDIST_WINDOW, len(rets) + 1):
            w = rets[i - RVDIST_WINDOW:i]
            m = sum(w) / len(w)
            var = sum((x - m) ** 2 for x in w) / (len(w) - 1)
            samples.append(math.sqrt(var) * math.sqrt(TRADING_DAYS_PER_YEAR))
        if len(samples) >= RVDIST_MIN_SAMPLES:
            out[sym] = samples
    _rvdist_cache["map"], _rvdist_cache["at"] = out, _t.time()
    return out


TERM_SPIKE = 1.15    # near IV / month IV at or above this -> front-month spike
TERM_CHEAP = 0.85    # at or below this -> front month cheap
MONTH_BASIS_DTE = 7  # within this many days of expiry, richness is judged on next-month IV


def _iv_month_hist_map(supabase, symbols, today_date):
    """{symbol: [past next-month ATM IV %]} from iv_month_history (filled daily from now on)."""
    cutoff = (today_date - timedelta(days=400)).isoformat()
    rows = _paginated_fetch(lambda lo, hi: supabase.from_("iv_month_history")
        .select("symbol,trade_date,atm_iv")
        .gte("trade_date", cutoff)
        .lt("trade_date", today_date.isoformat())
        .order("trade_date")
        .range(lo, hi), max_offset=100000)
    wanted = set(symbols)
    out: dict = {}
    for r in rows:
        if r.get("symbol") not in wanted:
            continue
        try:
            v = float(r.get("atm_iv"))
        except (TypeError, ValueError):
            continue
        if v > 0:
            out.setdefault(r["symbol"], []).append(v)
    return out


def _atm_iv_for_rows(rows, spot, T, forward=None):
    """ATM IV (avg of CE and PE) for one expiry's rows: the strike nearest spot with both sides priced."""
    by_k: dict = {}
    for r in rows:
        p = r.get("last_price") or 0
        opt = r.get("option_type")
        if p > 0 and opt in ("CE", "PE"):
            by_k.setdefault(float(r["strike"]), {})[opt] = p
    paired = [k for k, d in by_k.items() if "CE" in d and "PE" in d]
    if not paired or T <= 0:
        return None
    k = min(paired, key=lambda x: abs(x - spot))
    F = forward if (forward and forward > 0) else spot
    ivs = [implied_vol76(by_k[k][o], F, k, T, RISK_FREE_RATE, o) for o in ("CE", "PE")]
    ivs = [v for v in ivs if v]
    return sum(ivs) / len(ivs) if ivs else None


def _eligible_expiry_map(new_data_raw, today_date):
    nearest_expiry_map: dict = {}
    for r in new_data_raw:
        sym = r["symbol"]
        exp = r.get("expiry")
        opt = r.get("option_type", "")
        if opt not in ("CE", "PE"):
            continue
        if not exp or exp < today_date.isoformat():
            continue
        if sym not in nearest_expiry_map or exp < nearest_expiry_map[sym]:
            nearest_expiry_map[sym] = exp
    return nearest_expiry_map


def _resolve_gex_day(supabase, symbol: str, date: str = None):
    """Pick the day to compute on and that day's latest snapshot timestamp.
    FIX (Sep 26 2026): this used to read only today's UTC date, so on a
    weekend, holiday, or before the first capture of a trading day there was
    no data and the page came back empty (no all-stocks list). Now, with no
    explicit date, it rolls back to the most recent trading day that has
    data - same behaviour as the IV page. Returns (day_str, ts_or_None)."""
    def _latest_ts(day_str):
        r = supabase.from_("oi_snapshots")\
            .select("timestamp")\
            .eq("symbol", symbol)\
            .gte("timestamp", f"{day_str}T00:00:00+00:00")\
            .lt("timestamp",  f"{day_str}T23:59:59+00:00")\
            .order("timestamp", desc=True)\
            .limit(1).execute()
        return r.data[0]["timestamp"] if r.data else None

    if date:
        return date, _latest_ts(date)

    import datetime as _dt
    from utils.market_calendar import is_trading_day, today_ist
    cand = today_ist()
    fallback_day = cand.isoformat()
    for _ in range(10):
        if is_trading_day(cand):
            ts = _latest_ts(cand.isoformat())
            if ts:
                return cand.isoformat(), ts
        cand = cand - _dt.timedelta(days=1)
    return fallback_day, None


def get_gamma_exposure(date: str = None):
    """Serve the gamma-exposure snapshot. A background scheduler job
    (refresh_gamma_exposure_cache, wired up in main.py) keeps _gex_cache
    warm every few minutes, so this just serves whatever is cached — no
    request should ever pay for the full ~150-stock Black-Scholes scan
    inline. We only fall back to a synchronous compute in the narrow
    window right after a fresh deploy/restart, before the background
    job has run for the first time."""
    global _gex_cache, _gex_cache_time

    if _gex_cache:
        return _gex_cache

    try:
        return _compute_gamma_exposure(date)
    except Exception as e:
        # Supabase connection blips (RemoteProtocolError etc.) happen
        # intermittently under the pagination load this endpoint does.
        # _paginated_fetch already retries each page; if it still fails,
        # prefer serving the last good (even if stale) result over a 500 —
        # a few-minutes-old GEX snapshot is far more useful to the frontend
        # than "Failed to fetch".
        print(f"[gamma_exposure] compute failed: {e}")
        if _gex_cache:
            return _gex_cache
        raise


def refresh_gamma_exposure_cache():
    """Background job: recompute the gamma-exposure snapshot and update
    the module-level cache. Runs on a schedule from main.py so requests
    to /gamma-squeeze never trigger the slow ~150-stock scan themselves."""
    global _gex_cache, _gex_cache_time
    try:
        result = _compute_gamma_exposure()
        _gex_cache = result
        _gex_cache_time = time_module.time()
        print(f"[gamma_exposure] background refresh OK — {len(result.get('watchlist', []))} stocks")
    except Exception as e:
        print(f"[gamma_exposure] background refresh failed: {e}")


def _compute_gamma_exposure(date: str = None):
    supabase = get_supabase()
    post_market = is_post_market()

    # ── Latest capture timestamp (direct MAX query — see gamma_squeeze
    # .py for why .range() pagination on a tied-timestamp column is unsafe).
    # Rolls back to the last trading day when today has no data yet. ──
    today, ts_new = _resolve_gex_day(supabase, "NIFTY", date)

    if not ts_new:
        return {"symbols": [], "signals": [], "watchlist": [], "total": 0, "date": today, "as_of": None, "is_post_market": post_market}

    ts_new_dt = datetime.fromisoformat(ts_new.replace('+00:00', '')).replace(tzinfo=timezone.utc)
    window_start = ts_new_dt.isoformat()
    from datetime import timedelta
    window_start = (ts_new_dt - timedelta(minutes=7)).isoformat()

    rows = _paginated_fetch(lambda lo, hi: supabase.from_("oi_snapshots")
        .select("*")
        .gte("timestamp", window_start)
        .lte("timestamp", ts_new)
        .range(lo, hi))

    latest_by_key: dict = {}
    for r in rows:
        key = (r.get("symbol"), r.get("option_type"), r.get("strike"), r.get("expiry"))
        if key not in latest_by_key or r["timestamp"] > latest_by_key[key]["timestamp"]:
            latest_by_key[key] = r
    all_rows = list(latest_by_key.values())

    today_date = date_type.fromisoformat(today)
    nearest_expiry_map = _eligible_expiry_map(all_rows, today_date)
    eligible_symbols = set(nearest_expiry_map.keys())

    chain_rows = [
        r for r in all_rows
        if r["symbol"] in eligible_symbols
        and nearest_expiry_map.get(r["symbol"]) == r.get("expiry")
        and r.get("option_type") in ("CE", "PE")
        and (r.get("oi") or 0) >= MIN_OPEN_OI
    ]

    # ── Futures price per (symbol, expiry) -- Oct 2026: Indian options
    # platforms (Sensibull et al.) solve IV/Greeks off the FUTURES price,
    # not spot, because the futures price already has interest+dividend
    # carry baked in. We already capture FUT rows in oi_snapshots for
    # rollover tracking (see api/rollover.py) -- same window, just a
    # different option_type filter, so no new data source needed. Falls
    # back to spot (old behaviour) for whichever symbol/expiry combos
    # don't have a liquid futures print in this window (illiquid stock
    # futures, mainly).
    fut_map: dict = {}
    for r in all_rows:
        if r.get("option_type") != "FUT":
            continue
        key = (r.get("symbol"), r.get("expiry"))
        px = r.get("last_price")
        if px and px > 0:
            fut_map[key] = px

    rv_map = _realized_vol_map(supabase, eligible_symbols, today_date)

    # Next expiry (the one after the nearest) rows per symbol, for month IV / term structure
    _exps: dict = {}
    for _r in all_rows:
        _e = _r.get("expiry")
        if _e and _e > nearest_expiry_map.get(_r.get("symbol"), "9999"):
            if _e < _exps.get(_r.get("symbol"), "9999-99"):
                _exps[_r.get("symbol")] = _e
    next_rows_by_sym: dict = {}
    for _r in all_rows:
        if _exps.get(_r.get("symbol")) == _r.get("expiry") and _r.get("option_type") in ("CE", "PE"):
            next_rows_by_sym.setdefault(_r["symbol"], []).append(_r)
    try:
        ivm_hist_map = _iv_month_hist_map(supabase, eligible_symbols, today_date)
    except Exception as _e:
        print(f"[gamma_exposure] month IV history unavailable: {_e}")
        ivm_hist_map = {}
    month_rows_out = []
    try:
        rvdist_map = _rv_distribution_map(supabase, eligible_symbols, today_date)
    except Exception as _e:
        print(f"[gamma_exposure] rv distribution unavailable: {_e}")
        rvdist_map = {}
    try:
        from services.earnings_calendar import upcoming_results_map
        res_map = upcoming_results_map(today_date)
    except Exception as _e:
        print(f"[gamma_exposure] earnings map unavailable: {_e}")
        res_map = {}
    try:
        ivh_map = _iv_hist_map(supabase, eligible_symbols, today_date)
    except Exception as _e:
        print(f"[gamma_exposure] iv history unavailable: {_e}")
        ivh_map = {}

    # ── Spot price per symbol ───────────────────────────────────────────────
    cmp_raw = _paginated_fetch(lambda lo, hi: supabase.from_("cmp_prices")
        .select("*")
        .gte("timestamp", f"{today}T00:00:00+00:00")
        .order("timestamp", desc=True)
        .range(lo, hi), max_offset=10000)
    cmp_map, seen_cmp = {}, set()
    for c in cmp_raw:
        if c["symbol"] not in seen_cmp:
            cmp_map[c["symbol"]] = c["cmp"]
            seen_cmp.add(c["symbol"])

    # ── Range Confidence inputs (Oct 12 2026): a non-directional seller's
    # real risk isn't "will gamma amplify a move" (that's regime, above) --
    # it's "will today's move hold a direction long enough to breach my
    # strikes." These are the raw, cheap-to-compute signals a human seller
    # already eyeballs (VIX move, has the open broken and failed to
    # reclaim, is max pain crawling with spot, is OI building lopsided) --
    # returned as RAW fields, not pre-blended into a score, so the
    # frontend can combine/tune them the same way it already does for
    # vScore/tScore/gScore without a backend redeploy every time the
    # weighting changes. ───────────────────────────────────────────────────
    vix_change_pct = None
    try:
        _vix = supabase.from_("vix_snapshots").select("change_pct,timestamp") \
            .gte("timestamp", f"{today}T00:00:00+00:00").order("timestamp", desc=True) \
            .limit(1).execute()
        if _vix.data:
            vix_change_pct = float(_vix.data[0]["change_pct"])
    except Exception as _e:
        print(f"[gamma_exposure] vix snapshot unavailable: {_e}")

    # Opening-range (first 45 min) high/low + the day's very first print,
    # per symbol -- one batched query across the whole universe rather than
    # one per symbol (same perf lesson as the cmp_map fix above).
    OR_WINDOW_MIN = 45
    or_raw = _paginated_fetch(lambda lo, hi: supabase.from_("cmp_prices")
        .select("symbol,cmp,timestamp")
        .gte("timestamp", f"{today}T00:00:00+00:00")
        .lte("timestamp", (ts_new_dt - timedelta(hours=0)).isoformat())
        .order("timestamp")
        .range(lo, hi), max_offset=50000)
    or_map: dict = {}  # symbol -> {"open": float, "or_high": float, "or_low": float, "or_end_ts": str}
    for r in or_raw:
        sym_ = r.get("symbol")
        if sym_ not in eligible_symbols:
            continue
        px = r.get("cmp")
        if not px or px <= 0:
            continue
        px = float(px)
        slot = or_map.setdefault(sym_, {"open": px, "or_high": px, "or_low": px, "_open_ts": r["timestamp"]})
        if slot["open"] is None:
            slot["open"] = px
            slot["_open_ts"] = r["timestamp"]
        try:
            elapsed_min = (datetime.fromisoformat(r["timestamp"].replace("Z", "+00:00")) -
                           datetime.fromisoformat(slot["_open_ts"].replace("Z", "+00:00"))).total_seconds() / 60.0
        except Exception:
            elapsed_min = 0
        if elapsed_min <= OR_WINDOW_MIN:
            slot["or_high"] = max(slot["or_high"], px)
            slot["or_low"] = min(slot["or_low"], px)

    # ── Recent live Alerts-feed events, for confirming a squeeze with actual
    # order flow at its exact wall strike (not just the modeled gamma) ──────
    alert_cutoff = (ts_new_dt - timedelta(minutes=ALERT_LOOKBACK_MIN)).isoformat()
    alert_raw = _paginated_fetch(lambda lo, hi: supabase.from_("alert_log")
        .select("symbol,signal,strike,option_type,oi_pct,vol_pct,ltp,created_at")
        .gte("created_at", alert_cutoff)
        .order("created_at", desc=True)
        .range(lo, hi), max_offset=20000)
    alerts_by_strike: dict = {}
    for a in alert_raw:
        try:
            key = (a["symbol"], float(a["strike"]), a.get("option_type"))
        except (TypeError, ValueError):
            continue
        alerts_by_strike.setdefault(key, []).append(a)

    # ── Day's opening OI at each strike (for the OI-trend check below) —
    # only the nearest/eligible expiry per symbol, same filter as chain_rows,
    # so a symbol's two expiries never get mixed into one trend number ─────
    oi_open_raw = _paginated_fetch(lambda lo, hi: supabase.from_("oi_snapshots")
        .select("symbol,strike,option_type,expiry,timestamp,oi")
        .gte("timestamp", f"{today}T00:00:00+00:00")
        .lte("timestamp", ts_new)
        .order("timestamp")
        .range(lo, hi))
    oi_open_by_key: dict = {}
    for r in oi_open_raw:
        if nearest_expiry_map.get(r.get("symbol")) != r.get("expiry"):
            continue
        key = (r.get("symbol"), float(r["strike"]), r.get("option_type"))
        if key not in oi_open_by_key:   # ascending order -> first hit = day's open
            oi_open_by_key[key] = r.get("oi") or 0

    # Latest OI (raw, not gamma-weighted) per strike, same nearest-expiry
    # chain_rows already used for the gamma calc above.
    latest_oi_lookup: dict = {}
    for r in chain_rows:
        key = (r["symbol"], float(r["strike"]), r.get("option_type"))
        latest_oi_lookup[key] = r.get("oi") or 0

    # ── Group option-chain rows by symbol ──────────────────────────────────
    by_symbol: dict = {}
    for r in chain_rows:
        by_symbol.setdefault(r["symbol"], []).append(r)

    symbols_out = []
    signals = []

    for sym, chain in by_symbol.items():
        spot = cmp_map.get(sym)
        if not spot or spot <= 0:
            continue
        expiry = nearest_expiry_map.get(sym)
        try:
            expiry_date = date_type.fromisoformat(expiry)
            dte = (expiry_date - today_date).days
        except Exception:
            continue
        # 252-trading-day convention (Oct 2026 refinement) -- what Sensibull
        # and most Indian platforms use, instead of calendar-days/365, so
        # weekends/holidays between now and expiry don't inflate time value.
        trading_days_left = trading_days_between(today_date, expiry_date)
        T = max(trading_days_left, 0) / 252.0
        # Same-day expiry: give it a sliver of time value rather than 0 so
        # gamma doesn't blow up to infinity at the strike.
        if T <= 0:
            T = 0.25 / 252.0

        fut_price = fut_map.get((sym, expiry))
        # Dec 30 2026: weekly index expiries have no future. Spot in its place tilted call gamma against put gamma: the
        # short/long gamma label was wrong in 13 of 37 weekly Nifty/Sensex snapshots (walls were right).
        F = fut_price if (fut_price and fut_price > 0) else (implied_level(chain, T, RISK_FREE_RATE, spot) or spot)

        per_strike: dict = {}  # strike -> {"CE": gex, "PE": gex}
        iv_by_strike: dict = {}  # strike -> {"CE": iv, "PE": iv}
        theta_strike: dict = {}   # strike -> {"CE": Rs/day decaying, "PE": ...}  (|theta| x OI)
        vega_strike: dict = {}    # strike -> {"CE": Rs per 1 IV point, "PE": ...} (vega x OI)
        greek_by_strike: dict = {}  # strike -> {opt: (|theta|/share/day, vega/share/pt, premium)}
        delta_strike: dict = {}   # strike -> {"CE": +delta x OI, "PE": -delta x OI (signed)}
        for r in chain:
            strike = float(r["strike"])
            if abs(strike - spot) / spot > MAX_STRIKE_MONEYNESS:
                continue
            opt = r["option_type"]
            oi = r.get("oi") or 0
            premium = r.get("last_price") or 0
            if oi <= 0 or premium <= 0:
                continue
            iv = implied_vol76(premium, F, strike, T, RISK_FREE_RATE, opt)
            if iv is None:
                continue
            gamma = bs76_gamma(F, strike, T, RISK_FREE_RATE, iv)
            gex = gamma * oi  # unscaled (no lot size) — see module docstring
            per_strike.setdefault(strike, {"CE": 0.0, "PE": 0.0})
            per_strike[strike][opt] += gex
            iv_by_strike.setdefault(strike, {})[opt] = iv
            # DEX (delta exposure): signed delta x OI at this strike -- CE
            # delta is +ve, PE delta is already -ve, so summing CE+PE below
            # gives a signed net directional exposure (same OI-weighting
            # convention as net_gex, not an actual observed dealer book).
            dlt = bs76_delta(F, strike, T, RISK_FREE_RATE, iv, opt)
            delta_strike.setdefault(strike, {"CE": 0.0, "PE": 0.0})[opt] += dlt * oi
            # Theta / Vega on the same solved IV (Sep 26 2026). oi is in shares.
            _th = abs(bs76_theta_per_day(F, strike, T, RISK_FREE_RATE, iv, opt))
            _vg = bs76_vega_per_point(F, strike, T, RISK_FREE_RATE, iv)
            greek_by_strike.setdefault(strike, {})[opt] = (_th, _vg, premium)
            theta_strike.setdefault(strike, {"CE": 0.0, "PE": 0.0})[opt] += _th * oi
            vega_strike.setdefault(strike, {"CE": 0.0, "PE": 0.0})[opt] += _vg * oi

        if not per_strike:
            continue

        # ── ATM implied vol: average of CE/PE IV at the strike nearest
        # spot (whichever sides solved), vs. realized vol -> is the
        # market pricing in more move than the stock's actually been
        # making (IV rich -> likely event risk / expensive premium) or
        # about the same/less (IV fair-to-cheap -> the clean mechanical
        # squeeze setup)? ──────────────────────────────────────────────
        atm_strike = min(iv_by_strike.keys(), key=lambda k: abs(k - spot))
        atm_ivs = list(iv_by_strike[atm_strike].values())
        atm_iv = sum(atm_ivs) / len(atm_ivs) if atm_ivs else None
        realized_vol = rv_map.get(sym)
        iv_rv_ratio = round(atm_iv / realized_vol, 2) if atm_iv and realized_vol else None
        if iv_rv_ratio is None:
            iv_regime = None
        elif iv_rv_ratio >= IV_RICH_RATIO:
            iv_regime = "RICH"
        elif iv_rv_ratio <= IV_CHEAP_RATIO:
            iv_regime = "CHEAP"
        else:
            iv_regime = "FAIR"

        strikes_sorted = sorted(per_strike.keys())
        net_per_strike = {k: (v["CE"] - v["PE"]) for k, v in per_strike.items()}

        call_wall = max(per_strike.items(), key=lambda kv: kv[1]["CE"]) if any(v["CE"] > 0 for v in per_strike.values()) else None
        put_wall = max(per_strike.items(), key=lambda kv: kv[1]["PE"]) if any(v["PE"] > 0 for v in per_strike.values()) else None

        net_gex = sum(net_per_strike.values())

        # Rupee-scaled notional GEX -- None when we don't have a live lot
        # size for this symbol yet (never guess; fall back to null on the
        # frontend, not a wrong number).
        lot_size = LOT_SIZES.get(sym)
        RUPEE_SCALE = 1e7  # express in Rs. Crores for readability
        # NOTE: Kite's `oi` field (and therefore our `net_gex = gamma * oi`)
        # is already total open interest in SHARES, not in number of lots --
        # confirmed by the fact the existing relative Net GEX numbers only
        # make sense at share-quantity scale. So the rupee formula must NOT
        # multiply by lot_size again (that double-counts it and inflates
        # every figure by another factor of lot_size). lot_size is kept
        # around only to gate on "do we have a live lot size for this
        # symbol" -- it does not enter the math.
        net_gex_rupees_cr = (
            round(net_gex * spot * spot * 0.01 / RUPEE_SCALE, 2)
            if lot_size else None
        )

        # ── Regime (short/long gamma): driven by the LOCAL gamma balance
        # around spot (+-5% moneyness), not the full-chain cumulative sum.
        # Cumulative-from-the-lowest-strike is what public "gamma flip"
        # charts usually plot, but on real data it can cross sign once far
        # out in a thin, near-worthless tail strike and then never cross
        # again — comparing spot to THAT crossing mislabels the regime even
        # though the near-the-money gamma (the part that actually drives
        # dealer hedging flow) is unambiguous. The near-spot sign is the
        # reliable read of whether dealers are net short or long gamma
        # right now.
        LOCAL_BAND_PCT = 0.05
        local_net_gex = sum(
            v for k, v in net_per_strike.items() if abs(k - spot) / spot <= LOCAL_BAND_PCT
        )
        regime = "SHORT_GAMMA" if local_net_gex < 0 else "LONG_GAMMA"
        net_gex_near_spot_rupees_cr = (
            round(local_net_gex * spot * spot * 0.01 / RUPEE_SCALE, 2)
            if lot_size else None
        )

        # ── DEX (delta exposure): the companion number to GEX. GEX tells
        # you whether a move will accelerate (short gamma) or get damped
        # (long gamma); it says nothing about which direction the existing
        # option OI is already leaning, or whether fresh hedging flow from
        # a wall-break is genuine new pressure vs. just closing out delta
        # dealers already owed. net_dex is the same OI-weighted sum as
        # net_gex, swapping gamma for signed delta. Tracked over time (see
        # gex_regime_log persistence below) as "delta flow" -- a large
        # swing in net_dex while price crosses a wall is real hedge-driven
        # pressure; a flat net_dex despite the wall breaking means fresh
        # writing (reload) is absorbing it as fast as it comes, which is
        # the "squeeze through the wall, no rally" case from Oct 9 2026.
        net_dex_per_strike = {k: (v["CE"] + v["PE"]) for k, v in delta_strike.items()}
        net_dex = sum(net_dex_per_strike.values())
        local_net_dex = sum(
            v for k, v in net_dex_per_strike.items() if abs(k - spot) / spot <= LOCAL_BAND_PCT
        )

        # ── Flip point: walk strikes low -> high, collect every sign
        # crossing of the cumulative net GEX, then report whichever
        # crossing sits closest to spot (if any is within a plausible
        # range) — a real level, not just an artifact of chain noise.
        flip_point = None
        crossings = []
        cum = 0.0
        prev_strike, prev_cum = None, None
        for k in strikes_sorted:
            cum += net_per_strike[k]
            if prev_cum is not None and ((prev_cum < 0 <= cum) or (prev_cum > 0 >= cum)):
                span = k - prev_strike
                if span > 0 and (cum - prev_cum) != 0:
                    frac = (0 - prev_cum) / (cum - prev_cum)
                    crossings.append(round(prev_strike + frac * span, 2))
                else:
                    crossings.append(k)
            prev_strike, prev_cum = k, cum
        if crossings:
            nearest = min(crossings, key=lambda f: abs(f - spot))
            if abs(nearest - spot) / spot <= 0.06:  # only report a flip that's plausibly in play
                flip_point = nearest

        # ── Directional flip points: Oct 15 2026 addition. `flip_point`
        # above collapses every crossing down to a single "nearest to spot"
        # number, which hides the case where there's a real crossing on the
        # OTHER side of spot too (e.g. spot sitting between an upside and a
        # downside flip). Surface both sides explicitly so "what's the flip
        # zone below spot" doesn't require re-deriving it from the chain by
        # hand. Same 6% plausibility guard as flip_point, applied per side.
        upside_flip_point = None
        downside_flip_point = None
        above = [c for c in crossings if c > spot]
        below = [c for c in crossings if c < spot]
        if above:
            nearest_above = min(above, key=lambda f: f - spot)
            if (nearest_above - spot) / spot <= 0.06:
                upside_flip_point = nearest_above
        if below:
            nearest_below = max(below, key=lambda f: f - spot)  # closest from below = largest (least negative) gap
            if (spot - nearest_below) / spot <= 0.06:
                downside_flip_point = nearest_below

        # ── Local flip point: a second, looser number alongside the
        # cumulative one above. Instead of a running total across the whole
        # chain, this looks only at each strike's OWN net GEX (CE - PE at
        # that strike) and finds where that single-strike sign changes
        # nearest spot. This is the "nearest wall crossover" definition most
        # public GEX dashboards (e.g. Fyers' Gamma Flip) show, and it will
        # often report a value on days the stricter cumulative flip_point
        # stays null (e.g. a deep short-gamma day where far-OTM put OI keeps
        # the running total negative across the whole chain). It's noisier
        # strike-to-strike and is NOT used for regime classification -- it's
        # a display/comparison field only.
        local_flip_point = None
        local_crossings = []
        prev_k, prev_net = None, None
        for k in strikes_sorted:
            net = net_per_strike[k]
            if prev_net is not None and ((prev_net < 0 <= net) or (prev_net > 0 >= net)):
                span = k - prev_k
                if span > 0 and (net - prev_net) != 0:
                    frac = (0 - prev_net) / (net - prev_net)
                    local_crossings.append(round(prev_k + frac * span, 2))
                else:
                    local_crossings.append(k)
            prev_k, prev_net = k, net
        if local_crossings:
            local_flip_point = min(local_crossings, key=lambda f: abs(f - spot))

        call_wall_strike = call_wall[0] if call_wall else None
        call_wall_gamma_oi = round(call_wall[1]["CE"], 2) if call_wall else None
        put_wall_strike = put_wall[0] if put_wall else None
        put_wall_gamma_oi = round(put_wall[1]["PE"], 2) if put_wall else None

        # ── ATM +/-3 strike ladder: the full local neighborhood around spot,
        # not just the single biggest wall on each side. Deliberately
        # includes strikes already ITM (price has passed through them) --
        # that's exactly where "are writers still defending this level or
        # are they leaving" matters, and it's what a single call/put wall
        # number can't show. Each rung reuses the same day's-open OI
        # baseline and +/-45% BUILDING/STEADY/UNWINDING thresholds as the
        # existing single-strike OI-trend check above, just applied strike
        # by strike instead of only at squeeze_strike. ────────────────────
        atm_idx = strikes_sorted.index(atm_strike)
        strike_ladder = []
        for k in strikes_sorted[max(0, atm_idx - 3):atm_idx + 4]:
            rung = {
                "strike": k,
                "is_atm": k == atm_strike,
                "is_call_wall": call_wall_strike is not None and k == call_wall_strike,
                "is_put_wall": put_wall_strike is not None and k == put_wall_strike,
            }
            for opt, oi_key, trend_key, pct_key in (
                ("CE", "call_oi", "call_oi_trend_label", "call_oi_trend_pct"),
                ("PE", "put_oi", "put_oi_trend_label", "put_oi_trend_pct"),
            ):
                oi_now = latest_oi_lookup.get((sym, k, opt))
                oi_open_v = oi_open_by_key.get((sym, k, opt))
                rung[oi_key] = oi_now
                if oi_now and oi_open_v:
                    pct = round((oi_now - oi_open_v) / oi_open_v * 100, 1)
                    rung[pct_key] = pct
                    if pct <= -40:
                        rung[trend_key] = "UNWINDING"
                    elif pct >= 40:
                        rung[trend_key] = "BUILDING"
                    else:
                        rung[trend_key] = "STEADY"
                else:
                    rung[pct_key] = None
                    rung[trend_key] = None
            strike_ladder.append(rung)

        pct_to_call_wall = round((call_wall_strike - spot) / spot * 100, 2) if call_wall_strike else None
        pct_to_put_wall = round((spot - put_wall_strike) / spot * 100, 2) if put_wall_strike else None
        pct_to_flip = round((spot - flip_point) / flip_point * 100, 2) if flip_point else None

        squeeze = False
        stage = None       # "ACTIVE_SQUEEZE" | "ON_THE_VERGE"
        bias = None
        label = ""
        desc = ""
        squeeze_strike = None
        squeeze_option_type = None
        confirmations = []

        if regime == "SHORT_GAMMA":
            # pct_to_call_wall > 0  -> wall still above spot (approaching)
            # pct_to_call_wall < 0  -> spot already pushed past the wall (live squeeze)
            near_call_wall = pct_to_call_wall is not None and -BREAKOUT_RANGE_PCT <= pct_to_call_wall <= PROXIMITY_PCT
            near_put_wall = pct_to_put_wall is not None and -BREAKOUT_RANGE_PCT <= pct_to_put_wall <= PROXIMITY_PCT
            # If both walls are somehow in range (tight chain, walls close together),
            # prefer whichever is actually being broken right now over one merely approached.
            call_active = near_call_wall and pct_to_call_wall < 0
            put_active = near_put_wall and pct_to_put_wall < 0
            if call_active or (near_call_wall and not put_active):
                squeeze = True
                bias = "BULLISH"
                squeeze_strike, squeeze_option_type = call_wall_strike, "CE"
                stage = "ACTIVE_SQUEEZE" if call_active else "ON_THE_VERGE"
                if stage == "ACTIVE_SQUEEZE":
                    label = f"{sym}: ACTIVE squeeze — price already through the call wall ({call_wall_strike:g}) while dealers are net short gamma"
                    desc = "Dealers short gamma here means their hedging BUYS into strength as price keeps pushing up through this strike — the move can keep accelerating rather than stall."
                else:
                    label = f"{sym}: on the verge — pressing into the call wall ({call_wall_strike:g}) while dealers are net short gamma"
                    desc = "Dealers short gamma here means their hedging BUYS into strength as price approaches this strike — a break above can accelerate rather than stall."
            elif near_put_wall:
                squeeze = True
                bias = "BEARISH"
                squeeze_strike, squeeze_option_type = put_wall_strike, "PE"
                stage = "ACTIVE_SQUEEZE" if put_active else "ON_THE_VERGE"
                if stage == "ACTIVE_SQUEEZE":
                    label = f"{sym}: ACTIVE squeeze — price already through the put wall ({put_wall_strike:g}) while dealers are net short gamma"
                    desc = "Dealers short gamma here means their hedging SELLS into weakness as price keeps pushing down through this strike — the move can keep accelerating rather than find support."
                else:
                    label = f"{sym}: on the verge — pressing into the put wall ({put_wall_strike:g}) while dealers are net short gamma"
                    desc = "Dealers short gamma here means their hedging SELLS into weakness as price approaches this strike — a break below can accelerate rather than find support."

        # ── OI trend at the exact squeeze strike, single (nearest) expiry only:
        # is the wall being unwound (confirms the break, dealers/writers
        # capitulating) or still being built (fresh writing re-defending the
        # level -> watch for a trap/rebound rather than continuation)? ─────
        oi_open = None
        oi_current = None
        oi_trend_pct = None
        oi_trend_label = None
        if squeeze_strike is not None:
            oi_open = oi_open_by_key.get((sym, squeeze_strike, squeeze_option_type))
            oi_current = latest_oi_lookup.get((sym, squeeze_strike, squeeze_option_type))
            if oi_open and oi_current:
                oi_trend_pct = round((oi_current - oi_open) / oi_open * 100, 1)
                if oi_trend_pct <= -45:
                    oi_trend_label = "UNWINDING"   # OI draining out -> wall dissolving, break looks real
                elif oi_trend_pct >= 45:
                    oi_trend_label = "BUILDING"    # OI still being added -> wall being defended, rebound risk
                else:
                    oi_trend_label = "STEADY"

        # ── "Clear Runway": is there room to run past the wall that's being
        # broken, or is another wall parked right on top of it? Finds the
        # next major gamma-weighted wall beyond the squeeze strike, in the
        # direction of the move, and whether that gap is wide enough
        # (>=2% of spot) to call it clear rather than a trap.
        next_wall_strike = None
        next_wall_gamma_oi = None
        runway_pct = None
        runway_clear = None
        if squeeze_option_type == "CE" and call_wall_strike is not None:
            beyond = [(k, v["CE"]) for k, v in per_strike.items() if v["CE"] > 0 and k > call_wall_strike]
            if beyond:
                next_wall_strike, _next_gex = max(beyond, key=lambda kv: kv[1])
                next_wall_gamma_oi = round(_next_gex, 2)
                runway_pct = round((next_wall_strike - call_wall_strike) / spot * 100, 2)
        elif squeeze_option_type == "PE" and put_wall_strike is not None:
            beyond = [(k, v["PE"]) for k, v in per_strike.items() if v["PE"] > 0 and k < put_wall_strike]
            if beyond:
                next_wall_strike, _next_gex = max(beyond, key=lambda kv: kv[1])
                next_wall_gamma_oi = round(_next_gex, 2)
                runway_pct = round((put_wall_strike - next_wall_strike) / spot * 100, 2)
        if runway_pct is not None:
            runway_clear = runway_pct >= 2.0

        if squeeze_strike is not None:
            matches = alerts_by_strike.get((sym, squeeze_strike, squeeze_option_type), [])
            confirmations = [
                {
                    "signal": a.get("signal"),
                    "oi_pct": a.get("oi_pct"),
                    "vol_pct": a.get("vol_pct"),
                    "ltp": a.get("ltp"),
                    "created_at": a.get("created_at"),
                }
                for a in matches[:3]
            ]

        # ── Theta / Vega summary (OI-weighted estimates of the chain, not a
        # statement about who holds the positions) ─────────────────────────
        _RS = 1e7
        _t_ce = sum(v["CE"] for v in theta_strike.values())
        _t_pe = sum(v["PE"] for v in theta_strike.values())
        _v_ce = sum(v["CE"] for v in vega_strike.values())
        _v_pe = sum(v["PE"] for v in vega_strike.values())
        _t_peak = max(theta_strike.items(), key=lambda kv: kv[1]["CE"] + kv[1]["PE"]) if theta_strike else None
        _v_peak = max(vega_strike.items(), key=lambda kv: kv[1]["CE"] + kv[1]["PE"]) if vega_strike else None
        _g = greek_by_strike.get(atm_strike, {})
        _atm_th = sum(x[0] for x in _g.values())
        _atm_vg = sum(x[1] for x in _g.values())
        _atm_prem = sum(x[2] for x in _g.values())
        # ── Natenberg-style extras (Sep 26 2026): IV percentile vs own
        # history, one-standard-deviation expected move with the first
        # strikes beyond it, and ATM liquidity. ─────────────────────────
        _cl = {(float(_r["strike"]), _r.get("option_type")): _r for _r in chain}
        # Month IV (next expiry) and term structure: near IV / month IV
        iv_month = iv_month_expiry = iv_month_dte = None
        _nx = _exps.get(sym)
        if _nx:
            try:
                _nx_date = date_type.fromisoformat(_nx)
                iv_month_dte = (_nx_date - today_date).days
                _nx_T = max(trading_days_between(today_date, _nx_date), 1) / 252.0
                _nx_fut = fut_map.get((sym, _nx))
                iv_month = _atm_iv_for_rows(next_rows_by_sym.get(sym, []), spot, _nx_T, forward=_nx_fut)
                iv_month_expiry = _nx
            except Exception:
                iv_month = None
        term_ratio = round(atm_iv / iv_month, 2) if (atm_iv and iv_month) else None
        term_state = None
        if term_ratio is not None:
            term_state = "FRONT_SPIKE" if term_ratio >= TERM_SPIKE else ("FRONT_CHEAP" if term_ratio <= TERM_CHEAP else "NORMAL")
        use_month = bool(iv_month and dte <= MONTH_BASIS_DTE)
        iv_basis = "month" if use_month else "near"
        basis_iv = iv_month if use_month else atm_iv
        iv_rv_basis = round(basis_iv / realized_vol, 2) if (basis_iv and realized_vol) else None
        if iv_month:
            month_rows_out.append({"trade_date": today, "symbol": sym, "expiry": iv_month_expiry,
                                   "dte": iv_month_dte, "atm_iv": round(iv_month * 100, 2)})

        _hist = ivm_hist_map.get(sym, []) if use_month else ivh_map.get(sym, [])
        _cur_iv_pct = basis_iv * 100 if basis_iv else None
        iv_pctile = None
        if _cur_iv_pct and len(_hist) >= IV_PCTILE_MIN_DAYS:
            iv_pctile = round(100.0 * sum(1 for h in _hist if h <= _cur_iv_pct) / len(_hist))
        iv_pctile_basis = "iv_history" if iv_pctile is not None else None
        if iv_pctile is None and basis_iv:
            _dist = rvdist_map.get(sym)
            if _dist:
                iv_pctile = round(100.0 * sum(1 for v in _dist if v <= basis_iv) / len(_dist))
                iv_pctile_basis = "realized_range"
        em = em_pct = em_low = em_high = None
        if atm_iv:
            em = spot * atm_iv * math.sqrt(T)
            em_pct = round(atm_iv * math.sqrt(T) * 100, 2)
            em_low, em_high = round(spot - em, 2), round(spot + em, 2)

        def _beyond(opt):
            if em is None:
                return {}
            cands = [k for k, d in iv_by_strike.items() if opt in d and ((k >= spot + em) if opt == "CE" else (k <= spot - em))]
            if not cands:
                return {}
            k = min(cands) if opt == "CE" else max(cands)
            sig = iv_by_strike[k][opt]
            # Black-76 d2 (no separate drift term -- carry's already in F).
            d2 = (math.log(F / k) - 0.5 * sig * sig * T) / (sig * math.sqrt(T))
            prob = _norm_cdf(d2) if opt == "CE" else _norm_cdf(-d2)
            prem = (_cl.get((k, opt)) or {}).get("last_price") or 0
            return {"strike": k, "premium": round(prem, 2),
                    "prob_itm": round(prob * 100, 1),
                    "premium_per_lot": round(prem * lot_size, 0) if lot_size else None}
        _bc, _bp = _beyond("CE"), _beyond("PE")

        _atm_rows = [_cl.get((atm_strike, o)) for o in ("CE", "PE")]
        _atm_oi = sum((x.get("oi") or 0) for x in _atm_rows if x)
        _atm_vol = sum((x.get("volume") or 0) for x in _atm_rows if x)
        atm_oi_lots = round(_atm_oi / lot_size) if lot_size else None
        atm_vol_lots = round(_atm_vol / lot_size) if lot_size else None
        liq_thin = bool(lot_size and (atm_vol_lots < LIQ_THIN_VOL_LOTS or atm_oi_lots < LIQ_THIN_OI_LOTS))
        natenberg_fields = {
            "iv_pctile": iv_pctile, "iv_pctile_basis": iv_pctile_basis, "iv_hist_days": len(_hist),
            "iv_month": round(iv_month * 100, 1) if iv_month else None, "iv_month_expiry": iv_month_expiry,
            "term_ratio": term_ratio, "term_state": term_state, "iv_basis": iv_basis, "iv_rv_basis": iv_rv_basis,
            "em_pct": em_pct, "em_low": em_low, "em_high": em_high,
            "call_1sd_strike": _bc.get("strike"), "call_1sd_premium": _bc.get("premium"),
            "call_1sd_prob_itm": _bc.get("prob_itm"), "call_1sd_per_lot": _bc.get("premium_per_lot"),
            "put_1sd_strike": _bp.get("strike"), "put_1sd_premium": _bp.get("premium"),
            "put_1sd_prob_itm": _bp.get("prob_itm"), "put_1sd_per_lot": _bp.get("premium_per_lot"),
            "atm_oi_lots": atm_oi_lots, "atm_vol_lots": atm_vol_lots, "liq_thin": liq_thin,
        }

        greek_fields = {
            **natenberg_fields,
            "result_date": (res_map.get(sym).isoformat() if res_map.get(sym) else None),
            "days_to_result": ((res_map.get(sym) - today_date).days if res_map.get(sym) else None),
            "result_before_expiry": bool(res_map.get(sym) and res_map.get(sym) <= date_type.fromisoformat(expiry)),
            "theta_total_cr": round((_t_ce + _t_pe) / _RS, 2),
            "theta_ce_cr": round(_t_ce / _RS, 2),
            "theta_pe_cr": round(_t_pe / _RS, 2),
            "theta_peak_strike": _t_peak[0] if _t_peak else None,
            "atm_strike": atm_strike,
            "atm_sides": len(_g),
            "atm_straddle_premium": round(_atm_prem, 2) if _atm_prem else None,
            "atm_theta": round(_atm_th, 2) if _atm_th else None,
            "atm_theta_pct": round(_atm_th / _atm_prem * 100, 2) if _atm_prem and _atm_th else None,
            "atm_theta_per_lot": round(_atm_th * lot_size, 0) if (_atm_th and lot_size) else None,
            "vega_total_cr": round((_v_ce + _v_pe) / _RS, 2),
            "vega_ce_cr": round(_v_ce / _RS, 2),
            "vega_pe_cr": round(_v_pe / _RS, 2),
            "vega_peak_strike": _v_peak[0] if _v_peak else None,
            "vega_pe_ce_ratio": round(_v_pe / _v_ce, 2) if _v_ce > 0 else None,
            "atm_vega": round(_atm_vg, 2) if _atm_vg else None,
            "atm_vega_per_lot": round(_atm_vg * lot_size, 0) if (_atm_vg and lot_size) else None,
            "iv_crush_watch": bool(iv_regime == "RICH" and dte <= 10),
        }

        # ── Range Confidence raw inputs (Oct 12 2026) ───────────────────────
        # 1. Opening-range status: has spot broken the first-45-min range and
        #    failed to reclaim it? Either side (above OR below) is bad for a
        #    non-directional seller -- both mean the day is trending, not
        #    ranging.
        _or = or_map.get(sym)
        or_status = None
        or_pct_outside = None
        if _or and _or["or_high"] > _or["or_low"]:
            if spot > _or["or_high"]:
                or_status = "ABOVE"
                or_pct_outside = round((spot - _or["or_high"]) / spot * 100, 2)
            elif spot < _or["or_low"]:
                or_status = "BELOW"
                or_pct_outside = round((_or["or_low"] - spot) / spot * 100, 2)
            else:
                or_status = "INSIDE"
                or_pct_outside = 0.0

        # 2. OI skew: CE vs PE %OI-change-since-open, near spot only (same
        #    +/-5% band as the gamma regime read) -- a lopsided build on one
        #    side (independent of who initiated it -- see the Oct 12 2026
        #    scoping note on why naive Flow isn't directional on its own)
        #    is still a legitimate "something one-sided is happening" flag.
        _ce_open = _ce_now = _pe_open = _pe_now = 0
        for k in strikes_sorted:
            if abs(k - spot) / spot > LOCAL_BAND_PCT:
                continue
            for opt, acc_open, acc_now in (("CE", "_ce_open", "_ce_now"), ("PE", "_pe_open", "_pe_now")):
                now_oi = latest_oi_lookup.get((sym, k, opt)) or 0
                open_oi = oi_open_by_key.get((sym, k, opt)) or 0
                if opt == "CE":
                    _ce_open += open_oi; _ce_now += now_oi
                else:
                    _pe_open += open_oi; _pe_now += now_oi
        ce_oi_chg_pct = round((_ce_now - _ce_open) / _ce_open * 100, 1) if _ce_open else None
        pe_oi_chg_pct = round((_pe_now - _pe_open) / _pe_open * 100, 1) if _pe_open else None
        oi_skew_pct = (
            round(ce_oi_chg_pct - pe_oi_chg_pct, 1)
            if ce_oi_chg_pct is not None and pe_oi_chg_pct is not None else None
        )  # positive = calls building faster (bearish-tilt flag), negative = puts building faster (bullish-tilt flag)

        # 3. Max pain drift: is the max-pain strike crawling in the same
        #    direction as spot since the open, or staying put? Reuses the
        #    same loss-minimization formula as /max-pain. Approximated over
        #    this function's own chain (already filtered to >=MIN_OPEN_OI,
        #    within MAX_STRIKE_MONEYNESS of spot) rather than the fully
        #    unfiltered chain /max-pain uses -- close enough for a drift
        #    *direction* read, cheap, no extra query.
        def _max_pain(oi_lookup_fn):
            min_loss, mp = float("inf"), None
            for s in strikes_sorted:
                loss = 0.0
                for k in strikes_sorted:
                    if s > k:
                        loss += (s - k) * (oi_lookup_fn(k, "CE") or 0)
                    elif s < k:
                        loss += (k - s) * (oi_lookup_fn(k, "PE") or 0)
                if loss < min_loss:
                    min_loss, mp = loss, s
            return mp
        max_pain_now = _max_pain(lambda k, o: latest_oi_lookup.get((sym, k, o)))
        max_pain_open = _max_pain(lambda k, o: oi_open_by_key.get((sym, k, o)))
        spot_open = _or["open"] if _or else None
        max_pain_drift_confirms = None
        if max_pain_now is not None and max_pain_open is not None and spot_open and max_pain_now != max_pain_open:
            mp_dir = max_pain_now - max_pain_open
            spot_dir = spot - spot_open
            max_pain_drift_confirms = bool(mp_dir * spot_dir > 0)  # same sign -> drifting with price

        # or_width_pct: OR_high/OR_low spread as a % of the opening print --
        # exposed so a consumer can tell a 1% opening range apart from a 5%
        # one instead of treating every midpoint-contained stock the same
        # (V2.1 design note, Oct 12 2026). _open_ts is the first-tick
        # timestamp the 45-min OR window was built from; exposed so a
        # consumer can confirm the OR itself was actually formed (not a
        # degenerate single-print window) before trusting distance-from-it.
        or_high = _or["or_high"] if _or else None
        or_low = _or["or_low"] if _or else None
        or_width_pct = (
            round((or_high - or_low) / spot_open * 100, 2)
            if (_or and spot_open and or_high > or_low) else None
        )

        range_confidence_inputs = {
            "vix_change_pct": vix_change_pct,  # market-wide, same for every symbol this refresh
            "or_status": or_status,            # "INSIDE" | "ABOVE" | "BELOW" | None (no data yet)
            "or_pct_outside": or_pct_outside,
            # NOTE: or_pct_outside is 0.0 whenever or_status == "INSIDE" --
            # it carries no information on *where* inside the range price
            # sits. or_high/or_low/spot_open below let a consumer compute
            # real distance-from-boundary continuously, including "inside".
            "or_high": or_high,
            "or_low": or_low,
            "or_width_pct": or_width_pct,
            "spot_open": spot_open,
            # Not yet exposed: repeated boundary re-entries/challenges over
            # the full day. or_map only scans the first OR_WINDOW_MIN=45min
            # window, so this dict has no way to say "price touched the
            # boundary 4 times" vs "price touched it once" -- that needs new
            # full-day scanning logic, scoped separately, not built here.
            "oi_skew_pct": oi_skew_pct,
            "ce_oi_chg_pct": ce_oi_chg_pct,
            "pe_oi_chg_pct": pe_oi_chg_pct,
            "max_pain_now": max_pain_now,
            "max_pain_open": max_pain_open,
            "max_pain_drift_confirms": max_pain_drift_confirms,
        }

        row_out = {
            **greek_fields,
            **range_confidence_inputs,
            "symbol": sym,
            "cmp": spot,
            "expiry": expiry,
            "days_to_expiry": dte,
            "call_wall_strike": call_wall_strike,
            "call_wall_gamma_oi": call_wall_gamma_oi,
            "put_wall_strike": put_wall_strike,
            "put_wall_gamma_oi": put_wall_gamma_oi,
            "strike_ladder": strike_ladder,
            "flip_point": flip_point,
            "upside_flip_point": upside_flip_point,
            "downside_flip_point": downside_flip_point,
            "local_flip_point": local_flip_point,
            "net_gex": round(net_gex, 2),
            "net_gex_near_spot": round(local_net_gex, 2),
            "net_dex": round(net_dex, 2),
            "net_dex_near_spot": round(local_net_dex, 2),
            "lot_size": lot_size,
            "net_gex_rupees_cr": net_gex_rupees_cr,
            "net_gex_near_spot_rupees_cr": net_gex_near_spot_rupees_cr,
            "regime": regime,
            "atm_iv": round(atm_iv * 100, 1) if atm_iv else None,
            "realized_vol": round(realized_vol * 100, 1) if realized_vol else None,
            "iv_rv_ratio": iv_rv_ratio,
            "iv_regime": iv_regime,
            "pct_to_call_wall": pct_to_call_wall,
            "pct_to_put_wall": pct_to_put_wall,
            "pct_to_flip": pct_to_flip,
            "squeeze": squeeze,
            "stage": stage,
            "squeeze_strike": squeeze_strike,
            "squeeze_option_type": squeeze_option_type,
            "confirmed_by_alerts": len(confirmations) > 0,
            "confirmations": confirmations,
            "oi_open": oi_open,
            "oi_current": oi_current,
            "oi_trend_pct": oi_trend_pct,
            "oi_trend_label": oi_trend_label,
            "next_wall_strike": next_wall_strike,
            "next_wall_gamma_oi": next_wall_gamma_oi,
            "runway_pct": runway_pct,
            "runway_clear": runway_clear,
            "bias": bias,
            "label": label,
            "desc": desc,
        }
        symbols_out.append(row_out)
        if squeeze:
            signals.append(row_out)

    # Watchlist ranked so the most "live" setups surface first: squeeze
    # candidates first, then by closeness to whichever wall is nearer.
    def _sort_key(r):
        closest = min(
            [abs(v) for v in (r["pct_to_call_wall"], r["pct_to_put_wall"]) if v is not None] or [999]
        )
        stage_rank = 0 if r["stage"] == "ACTIVE_SQUEEZE" else 1 if r["stage"] == "ON_THE_VERGE" else 2
        return (stage_rank, closest)
    symbols_out.sort(key=_sort_key)

    try:
        if month_rows_out:
            for _i in range(0, len(month_rows_out), 500):
                supabase.from_("iv_month_history").upsert(month_rows_out[_i:_i + 500], on_conflict="trade_date,symbol").execute()
    except Exception as _e:
        print(f"[gamma_exposure] month IV persist failed: {_e}")

    as_of_dt = ts_new_dt + timedelta(hours=5, minutes=30)  # display in IST
    result = {
        "date": today,
        "as_of": as_of_dt.strftime("%H:%M"),
        "total": len(signals),
        "signals": signals,
        "watchlist": symbols_out,
        "is_post_market": post_market,
    }

    # ── Persist every squeeze-relevant row to gex_signal_log so history
    # doesn't just vanish with the next 4-min cache refresh — needed for
    # after-the-fact case studies ("what did the tool actually show at
    # the time?") rather than relying on alert_log alone. Best-effort:
    # never let a logging failure break the live page. ────────────────
    try:
        log_rows = [
            {
                "as_of_data_ts": ts_new,
                "symbol": r["symbol"],
                "cmp": r["cmp"],
                "expiry": r["expiry"],
                "days_to_expiry": r["days_to_expiry"],
                "call_wall_strike": r["call_wall_strike"],
                "put_wall_strike": r["put_wall_strike"],
                "flip_point": r["flip_point"],
                "net_gex": r["net_gex"],
                "net_gex_near_spot": r["net_gex_near_spot"],
                "regime": r["regime"],
                "pct_to_call_wall": r["pct_to_call_wall"],
                "pct_to_put_wall": r["pct_to_put_wall"],
                "stage": r["stage"],
                "squeeze_strike": r["squeeze_strike"],
                "squeeze_option_type": r["squeeze_option_type"],
                "bias": r["bias"],
                "confirmed_by_alerts": r["confirmed_by_alerts"],
                "oi_open": r["oi_open"],
                "oi_current": r["oi_current"],
                "oi_trend_pct": r["oi_trend_pct"],
                "oi_trend_label": r["oi_trend_label"],
            }
            for r in symbols_out
            if r["stage"] is not None
        ]
        if log_rows:
            supabase.from_("gex_signal_log").insert(log_rows).execute()
    except Exception as e:
        print(f"[gex_signal_log] failed to persist snapshot: {e}")

    # ── Always-on regime log for the three indices (Oct 8 2026): unlike
    # gex_signal_log above, this is NOT gated on squeeze stage — it writes
    # every refresh cycle regardless of whether the symbol is near a wall,
    # so a long-gamma stretch (where stage stays None for the whole period)
    # still leaves a trail of how regime/net_gex/walls drifted. That's what
    # gex_signal_log can't show: it only has rows for squeeze-candidate
    # moments, so an index sitting in LONG_GAMMA for hours/days is invisible
    # in it. Scoped to the indices only -- cheap, and these are the
    # ones worth a regime history for. MIDCPNIFTY and SENSEX added Oct 10
    # 2026 (SENSEX trades on BFO, not NFO, but this log only reads the
    # already-computed symbols_out rows -- no segment-specific code here).
    INDEX_SYMBOLS = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"}
    try:
        regime_rows = [
            {
                "as_of_data_ts": ts_new,
                "symbol": r["symbol"],
                "cmp": r["cmp"],
                "expiry": r["expiry"],
                "days_to_expiry": r["days_to_expiry"],
                "regime": r["regime"],
                "net_gex": r["net_gex"],
                "net_gex_near_spot": r["net_gex_near_spot"],
                "net_dex": r["net_dex"],
                "net_dex_near_spot": r["net_dex_near_spot"],
                "call_wall_strike": r["call_wall_strike"],
                "put_wall_strike": r["put_wall_strike"],
                "flip_point": r["flip_point"],
                "upside_flip_point": r["upside_flip_point"],
                "downside_flip_point": r["downside_flip_point"],
                "pct_to_call_wall": r["pct_to_call_wall"],
                "pct_to_put_wall": r["pct_to_put_wall"],
            }
            for r in symbols_out
            if r["symbol"] in INDEX_SYMBOLS
        ]
        if regime_rows:
            supabase.from_("gex_regime_log").insert(regime_rows).execute()
    except Exception as e:
        print(f"[gex_regime_log] failed to persist snapshot: {e}")

    _gex_cache = result
    _gex_cache_time = time_module.time()
    return result


# Oct 9 2026: "wall velocity" — Manish's own read on why NIFTY's short-gamma
# squeeze into the 22,500 call wall this morning didn't turn into a gamma
# rally: the squeeze strength badge (STEADY -19%) was already fading, but
# nothing on the page showed whether the Call Wall strike itself was
# rebuilding at the same level (writers reloading -> squeeze absorbed) vs.
# genuinely retreating (writers backing off -> real squeeze). gex_regime_log
# already captures call_wall_strike/put_wall_strike/net_gex every 3-min
# refresh cycle for the three indices (see the "always-on regime log" block
# above) -- this just reads that existing history back out instead of
# needing a new table or a new capture job.
WALL_TREND_SYMBOLS = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"}


def get_wall_trend(symbol: str = "NIFTY", date: str = None, limit: int = 60):
    """Session history of Call Wall / Put Wall strikes and Net GEX for one
    index, from gex_regime_log. Powers the wall-velocity sparkline + trend
    arrow on the Option Sellers / Gamma Exposure page: a flat wall strike
    across multiple points means writers are re-anchoring the wall right
    where price tests it (squeeze likely to get absorbed); a wall strike
    that steps away from spot after a cross means the squeeze is real.
    Scoped to WALL_TREND_SYMBOLS, matching gex_regime_log."""
    symbol = symbol.upper()
    if symbol not in WALL_TREND_SYMBOLS:
        return {"symbol": symbol, "points": [], "error": f"wall trend is only tracked for {'/'.join(sorted(WALL_TREND_SYMBOLS))}"}

    supabase = get_supabase()
    today, _ts = _resolve_gex_day(supabase, symbol, date)

    rows = (
        supabase.from_("gex_regime_log")
        .select("as_of_data_ts,cmp,regime,net_gex,net_gex_near_spot,net_dex,net_dex_near_spot,call_wall_strike,put_wall_strike")
        .eq("symbol", symbol)
        .gte("as_of_data_ts", f"{today}T00:00:00+00:00")
        .lt("as_of_data_ts", f"{today}T23:59:59+00:00")
        .order("as_of_data_ts", desc=False)
        .limit(limit)
        .execute()
        .data or []
    )

    points = [
        {
            "t": r["as_of_data_ts"],
            "cmp": r.get("cmp"),
            "regime": r.get("regime"),
            "net_gex": r.get("net_gex"),
            "net_gex_near_spot": r.get("net_gex_near_spot"),
            "net_dex_near_spot": r.get("net_dex_near_spot"),
            "call_wall_strike": r.get("call_wall_strike"),
            "put_wall_strike": r.get("put_wall_strike"),
        }
        for r in rows
    ]

    def _trend(values):
        """'flat' | 'up' | 'down' | None — compares the oldest and newest
        non-null reading in the window, ignoring None gaps."""
        vals = [v for v in values if v is not None]
        if len(vals) < 2:
            return None
        first, last = vals[0], vals[-1]
        if last == first:
            return "flat"
        return "up" if last > first else "down"

    def _dex_trend(values, flat_frac: float = 0.15):
        """Like _trend, but for a continuous float where exact equality
        never happens -- 'flat' means the move from first to last is small
        relative to the swing seen across the whole window (not a fixed
        absolute threshold, since DEX scale varies a lot by symbol/day)."""
        vals = [v for v in values if v is not None]
        if len(vals) < 2:
            return None
        first, last = vals[0], vals[-1]
        span = max(vals) - min(vals)
        if span == 0:
            return "flat"
        if abs(last - first) / span < flat_frac:
            return "flat"
        return "up" if last > first else "down"

    call_walls = [p["call_wall_strike"] for p in points]
    put_walls = [p["put_wall_strike"] for p in points]
    net_gex_vals = [p["net_gex_near_spot"] for p in points]
    net_dex_vals = [p["net_dex_near_spot"] for p in points]
    net_dex_trend = _dex_trend(net_dex_vals)

    # ── Delta flow classification (Oct 9 2026): the GEX+DEX combo meant to
    # answer "price crossed the wall and dealers are short gamma -- so why
    # didn't it rally?" directly, instead of needing a one-off diagnostic.
    # A real squeeze needs BOTH short gamma (dealers forced to chase) AND
    # a genuine swing in net_dex near spot (actual fresh directional hedge
    # flow, not just existing delta being closed out). If the call wall is
    # pinned/reloading at the same strike while net_dex barely moves, that's
    # writers absorbing the move as fast as it comes -- the Oct 9 case.
    dex_vals_clean = [v for v in net_dex_vals if v is not None]
    dex_swing = (max(dex_vals_clean) - min(dex_vals_clean)) if len(dex_vals_clean) >= 2 else None
    call_wall_pinned_count = (
        sum(1 for v in call_walls if v is not None and v == call_walls[-1])
        if call_walls and call_walls[-1] is not None else 0
    )
    latest_regime = points[-1]["regime"] if points else None

    delta_flow = None  # "building" | "absorbed" | None (not enough data / not short gamma)
    if latest_regime == "SHORT_GAMMA" and net_dex_trend is not None:
        # Wall reloading at the same strike while delta barely shifts ->
        # absorbed. Wall moving/thinning while delta genuinely swings in
        # the direction of the move -> building (real squeeze fuel).
        if call_wall_pinned_count >= max(3, len(points) // 2) and net_dex_trend == "flat":
            delta_flow = "absorbed"
        elif net_dex_trend != "flat":
            delta_flow = "building"
        else:
            delta_flow = "absorbed"

    return {
        "symbol": symbol,
        "date": today,
        "points": points,
        "call_wall_trend": _trend(call_walls),
        "put_wall_trend": _trend(put_walls),
        "net_gex_trend": _trend(net_gex_vals),
        "net_dex_trend": net_dex_trend,
        "net_dex_swing": round(dex_swing, 2) if dex_swing is not None else None,
        "delta_flow": delta_flow,
        # how many of the last readings sat at the SAME call-wall strike as
        # the most recent one -- a high count here is the "writers reloading
        # at the same level" signal even while price keeps testing it.
        "call_wall_pinned_count": call_wall_pinned_count,
    }


# Oct 13 2026: Session Replay -- born from Manish asking, after Oct 13's
# surprise NIFTY move, "could we have comprehended this from our own data"
# and then "are we missing this because we only show JUST DATA, not a
# visualization." The forensic answer that day used three sources (live
# API, gex_regime_log time series, alert_log hourly counts) that all
# independently pointed at the same 1:30-3:00pm window -- this endpoint is
# that same cross-check, made into a reusable full-day replay instead of a
# one-off set of SQL queries. Research into Indian competitors (Sensibull,
# Opstra, QuantsApp, StockEdge, broker-native tools) found none of them
# ship an intraday GEX/DEX-over-time chart with price overlay -- the
# closest confirmed pattern anywhere is SpotGamma's HIRO (global tool),
# which this borrows the *shape* of (price + exposure sharing a time axis,
# named wall/flip levels, alert markers) while computing a different
# underlying metric: classical chain-aggregated Net GEX/DEX recalculated
# each capture cycle (gex_regime_log), not a flow-derived rolling signal.
def get_session_replay(symbol: str = "NIFTY", date: str = None):
    """Full-day replay for one index: Net GEX / Net DEX / spot price time
    series (from gex_regime_log) plus hourly bullish/bearish alert counts
    (from alert_log) and day-level summary stats. Powers the Session Replay
    page -- a post-mortem view of how the session actually unfolded, not a
    live/current snapshot like /gamma-squeeze or /gamma-by-strike."""
    symbol = symbol.upper()
    if symbol not in WALL_TREND_SYMBOLS:
        return {
            "symbol": symbol, "date": date, "points": [], "alert_hourly": [],
            "summary": None,
            "error": f"Session Replay is only available for {'/'.join(sorted(WALL_TREND_SYMBOLS))}",
        }

    supabase = get_supabase()
    today, _ts = _resolve_gex_day(supabase, symbol, date)

    rows = (
        supabase.from_("gex_regime_log")
        .select("as_of_data_ts,cmp,regime,net_gex,net_gex_near_spot,net_dex,"
                "net_dex_near_spot,call_wall_strike,put_wall_strike,flip_point,"
                "upside_flip_point,downside_flip_point")
        .eq("symbol", symbol)
        .gte("as_of_data_ts", f"{today}T00:00:00+00:00")
        .lt("as_of_data_ts", f"{today}T23:59:59+00:00")
        .order("as_of_data_ts", desc=False)
        .limit(2000)  # a full trading day at ~1.2-3min cadence is ~150-300
                      # rows; 2000 leaves headroom without risking the
                      # token-limit issue hit earlier pulling raw rows. Also
                      # has to absorb the duplicate-insert bug noted below.
        .execute()
        .data or []
    )

    # ── Dedupe by exact as_of_data_ts (Oct 13 2026: found live -- the final
    # capture of the day got inserted ~190x with an identical timestamp,
    # which flattened the end of the replay chart into a long repeated-label
    # tail). This is a defensive fix on the READ side, same spirit as the
    # earlier "exact-timestamp match instead of a window" class of bugs in
    # this codebase; the INSERT-side root cause (why one cycle wrote itself
    # 190 times) is still open -- see the note left in main.py's capture
    # scheduler job for Manish to track separately, since it's also bloating
    # gex_regime_log's row count (relevant to the pending DB-size cleanup).
    seen_ts = set()
    deduped_rows = []
    for r in rows:
        ts = r["as_of_data_ts"]
        if ts in seen_ts:
            continue
        seen_ts.add(ts)
        deduped_rows.append(r)
    rows = deduped_rows

    points = [
        {
            "t": r["as_of_data_ts"],
            "cmp": r.get("cmp"),
            "regime": r.get("regime"),
            "net_gex": r.get("net_gex"),
            "net_gex_near_spot": r.get("net_gex_near_spot"),
            "net_dex": r.get("net_dex"),
            "net_dex_near_spot": r.get("net_dex_near_spot"),
            "call_wall_strike": r.get("call_wall_strike"),
            "put_wall_strike": r.get("put_wall_strike"),
            "flip_point": r.get("flip_point"),
            "upside_flip_point": r.get("upside_flip_point"),
            "downside_flip_point": r.get("downside_flip_point"),
        }
        for r in rows
    ]

    # ── Hourly bullish/bearish alert counts, same IST-day-boundary logic
    # as the /alerts endpoint, aggregated server-side (not raw rows --
    # alert_log for a busy day can run large; see the oi/alert_log size
    # issues hit earlier this conversation).
    from datetime import datetime, timezone, timedelta
    try:
        target = datetime.strptime(today, "%Y-%m-%d")
    except ValueError:
        target = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    ist_day_start_utc = target.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5, minutes=30)
    ist_day_end_utc = ist_day_start_utc + timedelta(hours=24)

    alert_rows = (
        supabase.from_("alert_log")
        .select("created_at,bias")
        .eq("symbol", symbol)
        .gte("created_at", ist_day_start_utc.isoformat())
        .lt("created_at", ist_day_end_utc.isoformat())
        .in_("bias", ["BULLISH", "BEARISH"])
        .execute()
        .data or []
    )

    hourly: dict = {}
    for r in alert_rows:
        try:
            ts_utc = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00"))
        except Exception:
            continue
        ist_hour = (ts_utc + timedelta(hours=5, minutes=30)).hour
        bucket = hourly.setdefault(ist_hour, {"bull": 0, "bear": 0})
        if r.get("bias") == "BULLISH":
            bucket["bull"] += 1
        elif r.get("bias") == "BEARISH":
            bucket["bear"] += 1

    alert_hourly = [
        {"hour": h, "bull": hourly[h]["bull"], "bear": hourly[h]["bear"]}
        for h in sorted(hourly.keys())
    ]

    # ── Day-level summary. Open/close come from the regime log's own cmp
    # readings (first/last of the day) rather than a separate price table,
    # so this stays self-contained to one table's data.
    summary = None
    cmps = [p["cmp"] for p in points if p.get("cmp") is not None]
    if points and cmps:
        gex_vals = [(p["net_gex_near_spot"], p["t"]) for p in points if p.get("net_gex_near_spot") is not None]
        dex_vals = [(p["net_dex_near_spot"], p["t"]) for p in points if p.get("net_dex_near_spot") is not None]
        peak_gex = min(gex_vals, key=lambda x: x[0]) if gex_vals else (None, None)
        peak_dex = max(dex_vals, key=lambda x: abs(x[0])) if dex_vals else (None, None)
        open_cmp, close_cmp = cmps[0], cmps[-1]
        summary = {
            "open": open_cmp,
            "close": close_cmp,
            "day_move": round(close_cmp - open_cmp, 2),
            "day_move_pct": round((close_cmp - open_cmp) / open_cmp * 100, 2) if open_cmp else None,
            "regime_close": points[-1].get("regime"),
            "peak_net_gex": peak_gex[0],
            "peak_net_gex_time": peak_gex[1],
            "peak_net_dex": peak_dex[0],
            "peak_net_dex_time": peak_dex[1],
        }

    return {
        "symbol": symbol,
        "date": today,
        "points": points,
        "alert_hourly": alert_hourly,
        "summary": summary,
    }


def get_gex_by_strike(symbol: str = "NIFTY", date: str = None):
    """Per-strike GEX breakdown for one symbol's nearest expiry — powers the
    GEX-by-strike chart. Reuses the same IV-solve + Black-Scholes gamma
    approach as _compute_gamma_exposure, scoped to a single symbol so it's
    cheap to call directly (no multi-symbol pagination)."""
    supabase = get_supabase()
    symbol = symbol.upper()
    today, ts_new = _resolve_gex_day(supabase, symbol, date)
    today_date = date_type.fromisoformat(today)

    if not ts_new:
        return {"symbol": symbol, "strikes": [], "spot": None, "error": "no data"}

    chain_raw = supabase.from_("oi_snapshots")\
        .select("strike,option_type,expiry,oi,last_price")\
        .eq("symbol", symbol)\
        .eq("timestamp", ts_new)\
        .execute().data or []

    expiries = sorted(set(
        r["expiry"] for r in chain_raw
        if r.get("expiry") and r["expiry"] >= today_date.isoformat()
    ))
    if not expiries:
        return {"symbol": symbol, "strikes": [], "spot": None, "error": "no active expiry"}
    expiry = expiries[0]

    # Oct 16 2026 FIX: this used to have no upper bound on the timestamp
    # filter, so for a HISTORICAL `date` it silently returned the latest
    # cmp_prices row overall (i.e. today's current spot) instead of that
    # day's own spot -- harmless for the live "today" caller this was
    # originally written for, but it quietly broke get_gamma_history's
    # day-by-day reconstruction (every day's regime got computed against
    # today's spot, not its own). Bounding to the same day fixes both.
    cmp_q = supabase.from_("cmp_prices")\
        .select("cmp")\
        .eq("symbol", symbol)\
        .gte("timestamp", f"{today}T00:00:00+00:00")\
        .lt("timestamp",  f"{today}T23:59:59+00:00")\
        .order("timestamp", desc=True)\
        .limit(1).execute()
    spot = float(cmp_q.data[0]["cmp"]) if cmp_q.data else None
    if not spot:
        return {"symbol": symbol, "strikes": [], "spot": None, "error": "no spot price"}

    try:
        expiry_date = date_type.fromisoformat(expiry)
        dte = (expiry_date - today_date).days
    except Exception:
        expiry_date = today_date
        dte = 0
    T = max(trading_days_between(today_date, expiry_date), 0) / 252.0
    if T <= 0:
        T = 0.25 / 252.0

    fut_price = next(
        (r.get("last_price") for r in chain_raw
         if r.get("expiry") == expiry and r.get("option_type") == "FUT" and (r.get("last_price") or 0) > 0),
        None,
    )
    F = fut_price if fut_price else (  # weekly expiry: same rule as _compute_gamma_exposure
        implied_level([r for r in chain_raw if r.get("expiry") == expiry], T, RISK_FREE_RATE, spot) or spot)

    per_strike: dict = {}
    for r in chain_raw:
        if r.get("expiry") != expiry or r.get("option_type") not in ("CE", "PE"):
            continue
        strike = float(r["strike"])
        if abs(strike - spot) / spot > MAX_STRIKE_MONEYNESS:
            continue
        opt = r["option_type"]
        oi = r.get("oi") or 0
        premium = r.get("last_price") or 0
        if oi <= 0 or premium <= 0:
            continue
        iv = implied_vol76(premium, F, strike, T, RISK_FREE_RATE, opt)
        if iv is None:
            continue
        gamma = bs76_gamma(F, strike, T, RISK_FREE_RATE, iv)
        gex = gamma * oi
        per_strike.setdefault(strike, {"CE": 0.0, "PE": 0.0})
        per_strike[strike][opt] += gex

    if not per_strike:
        return {"symbol": symbol, "strikes": [], "spot": spot, "error": "no strikes solved"}

    strikes_sorted = sorted(per_strike.keys())
    net_per_strike = {k: (v["CE"] - v["PE"]) for k, v in per_strike.items()}

    call_wall = max(per_strike.items(), key=lambda kv: kv[1]["CE"]) if any(v["CE"] > 0 for v in per_strike.values()) else None
    put_wall = max(per_strike.items(), key=lambda kv: kv[1]["PE"]) if any(v["PE"] > 0 for v in per_strike.values()) else None

    LOCAL_BAND_PCT = 0.05
    local_net_gex = sum(v for k, v in net_per_strike.items() if abs(k - spot) / spot <= LOCAL_BAND_PCT)
    regime = "SHORT_GAMMA" if local_net_gex < 0 else "LONG_GAMMA"

    flip_point = None
    crossings = []
    cum = 0.0
    prev_strike, prev_cum = None, None
    for k in strikes_sorted:
        cum += net_per_strike[k]
        if prev_cum is not None and ((prev_cum < 0 <= cum) or (prev_cum > 0 >= cum)):
            span = k - prev_strike
            if span > 0 and (cum - prev_cum) != 0:
                frac = (0 - prev_cum) / (cum - prev_cum)
                crossings.append(round(prev_strike + frac * span, 2))
            else:
                crossings.append(k)
        prev_strike, prev_cum = k, cum
    if crossings:
        nearest = min(crossings, key=lambda f: abs(f - spot))
        if abs(nearest - spot) / spot <= 0.06:
            flip_point = nearest

    # Directional flip points -- see the matching comment in _compute_gamma_exposure.
    upside_flip_point = None
    downside_flip_point = None
    above = [c for c in crossings if c > spot]
    below = [c for c in crossings if c < spot]
    if above:
        nearest_above = min(above, key=lambda f: f - spot)
        if (nearest_above - spot) / spot <= 0.06:
            upside_flip_point = nearest_above
    if below:
        nearest_below = max(below, key=lambda f: f - spot)
        if (spot - nearest_below) / spot <= 0.06:
            downside_flip_point = nearest_below

    # Local flip point -- see the matching comment in _compute_gamma_exposure.
    local_flip_point = None
    local_crossings = []
    prev_k, prev_net = None, None
    for k in strikes_sorted:
        net = net_per_strike[k]
        if prev_net is not None and ((prev_net < 0 <= net) or (prev_net > 0 >= net)):
            span = k - prev_k
            if span > 0 and (net - prev_net) != 0:
                frac = (0 - prev_net) / (net - prev_net)
                local_crossings.append(round(prev_k + frac * span, 2))
            else:
                local_crossings.append(k)
        prev_k, prev_net = k, net
    if local_crossings:
        local_flip_point = min(local_crossings, key=lambda f: abs(f - spot))

    strikes_out = [
        {
            "strike": k,
            "ce_gex": round(per_strike[k]["CE"], 2),
            "pe_gex": round(-per_strike[k]["PE"], 2),
            "net_gex": round(net_per_strike[k], 2),
        }
        for k in strikes_sorted
    ]

    return {
        "symbol": symbol,
        "expiry": expiry,
        "days_to_expiry": dte,
        "spot": spot,
        "regime": regime,
        "local_net_gex": round(local_net_gex, 2),  # Oct 16 2026: exposed for
        # get_gamma_history below -- was already computed here to pick the
        # regime, just never returned to callers before.
        "call_wall_strike": call_wall[0] if call_wall else None,
        "put_wall_strike": put_wall[0] if put_wall else None,
        "flip_point": flip_point,
        "upside_flip_point": upside_flip_point,
        "downside_flip_point": downside_flip_point,
        "local_flip_point": local_flip_point,
        "strikes": strikes_out,
        "as_of": ts_new,
    }


def get_gamma_history(symbol: str = "NIFTY", days: int = 20):
    """Day-by-day gamma-regime + wall-migration history for ANY F&O symbol --
    stocks included, not just the 5 WALL_TREND_SYMBOLS indices that
    gex_regime_log/get_wall_trend/get_session_replay are scoped to.

    Oct 16 2026: built for the Strategy Builder's gamma-history panel, after
    a TCS case-study reconstruction (spot 2100->2467, stayed LONG_GAMMA the
    whole move) showed this was useful beyond the 5 indices. Deliberately
    computed ON DEMAND per call -- re-running get_gex_by_strike's exact
    same, already-tested per-symbol logic for each trading day -- rather
    than extending the continuous gex_regime_log capture job to the full
    130+ symbol F&O universe. That would multiply the regime-computation
    job's load ~25x+ and add meaningfully to Supabase storage that's
    already over the Pro-plan allowance (see greeknova.md). No new table,
    no new capture job -- just reads oi_snapshots, which already captures
    every symbol every ~5 min.
    """
    symbol = symbol.upper()

    import datetime as _dt
    from utils.market_calendar import is_trading_day, today_ist

    cand = today_ist()
    days_found = []
    tries = 0
    while len(days_found) < days and tries < days * 4:
        tries += 1
        if is_trading_day(cand):
            days_found.append(cand.isoformat())
        cand = cand - _dt.timedelta(days=1)
    days_found.reverse()  # chronological order for the chart

    points = []
    for d in days_found:
        try:
            r = get_gex_by_strike(symbol, d)
        except Exception:
            continue
        if r.get("error") or not r.get("spot"):
            continue
        points.append({
            "date": d,
            "spot": r["spot"],
            "regime": r["regime"],
            "local_net_gex": r.get("local_net_gex"),
            "call_wall_strike": r.get("call_wall_strike"),
            "put_wall_strike": r.get("put_wall_strike"),
            "expiry": r.get("expiry"),
        })

    return {"symbol": symbol, "points": points}


VRP_LOOKBACK_MINUTES = 60   # "sudden spike" window -- how far back we look
                            # to measure how much a strike's IV has jumped
VRP_MIN_OI = 500            # ignore illiquid strikes -- a "spike" on 2 lots
                            # of OI isn't a real sellable opportunity
VRP_ZONE_PCT = 0.07         # Oct 8 2026: the actual scan universe -- the
                            # realistic weekly-OTM-selling band. Wider than
                            # this and premium gets too thin to matter;
                            # ranking purely by VRP inside a too-wide band
                            # (the old MAX_STRIKE_MONEYNESS=35%) always
                            # drifted to its outer edge, because IV rises
                            # with distance from spot from normal skew
                            # alone -- that's not a real opportunity, just
                            # market structure. We show the WHOLE ladder in
                            # this tighter zone (not a skew-biased top-N),
                            # so near-ATM strikes are visible too.
VRP_NEAR_MAX_POP = 70.0     # Dec 30 2026: strikes are grouped by PoP - near (< 70), middle (70-85), far (> 85) - so a
VRP_MIDDLE_MAX_POP = 85.0   # near strike is compared with near strikes, not with the far edge.
VRP_HISTORY_SESSIONS = 400  # closes read for realized vol and past moves


def _index_closes(supabase, symbol, before_day):
    """Daily closes before `before_day`, oldest first."""
    rows = supabase.from_("spot_daily_bars").select("trade_date,close").eq("symbol", symbol).lt("trade_date", before_day)\
        .order("trade_date", desc=True).limit(VRP_HISTORY_SESSIONS).execute().data or []
    return [float(r["close"]) for r in reversed(rows) if r.get("close") and float(r["close"]) > 0]


def _rv_from_closes(closes, sessions):
    """Annualised close-to-close volatility of the last `sessions` moves; same maths as _realized_vol_map."""
    c = closes[-(sessions + 1):]
    rets = [math.log(b / a) for a, b in zip(c, c[1:])]
    if len(rets) < max(RV_MIN_SESSIONS, sessions * 0.6):
        return None
    m = sum(rets) / len(rets)
    return math.sqrt(sum((x - m) ** 2 for x in rets) / (len(rets) - 1)) * math.sqrt(TRADING_DAYS_PER_YEAR)


def _share_beyond(closes, days, pct):
    """% of past `days`-long stretches that finished beyond a move of `pct` (up if positive, down if negative)."""
    moves = [(b / a - 1) * 100 for a, b in zip(closes, closes[days:])]
    if len(moves) < 60:
        return None
    return round(sum(1 for m in moves if (m > pct if pct >= 0 else m < pct)) / len(moves) * 100, 1)


IV_PCTILE_PER_STRIKE_MIN_SESSIONS = 10   # below this, report "collecting
                                          # history" rather than a number --
                                          # a percentile off 2-3 points is
                                          # noise, not signal
IV_PCTILE_PER_STRIKE_LOOKBACK = 30       # sessions of strike_iv_daily history
                                          # to rank today's IV against


def _strike_iv_history_map(supabase, symbol, strikes_and_types):
    """Batched version of the per-strike history lookup -- one query for
    every (strike, option_type) in strikes_and_types instead of one query
    per strike, so scanning a ~20-strike zone doesn't fire 20+ round trips.
    Returns {(strike, option_type): [iv, iv, ...]} (most recent first,
    capped at IV_PCTILE_PER_STRIKE_LOOKBACK per strike -- good enough since
    we only need the count and the comparison, not exact ordering)."""
    strikes = sorted({s for s, _ in strikes_and_types})
    if not strikes:
        return {}
    try:
        rows = supabase.from_("strike_iv_daily")\
            .select("strike,option_type,iv,trade_date,expiry")\
            .eq("symbol", symbol)\
            .in_("strike", strikes)\
            .order("trade_date", desc=True)\
            .limit(IV_PCTILE_PER_STRIKE_LOOKBACK * len(strikes) * 2)\
            .execute().data or []
    except Exception as e:
        print(f"[strike_iv_pctile] batched lookup failed: {e}")
        return {}
    by_key: dict = {}
    for r in rows:
        if r.get("expiry") and str(r["expiry"])[:10] <= str(r["trade_date"])[:10]:
            continue  # saved minutes before that contract expired: no time value left, so its IV means nothing
        key = (float(r["strike"]), r["option_type"])
        bucket = by_key.setdefault(key, [])
        if len(bucket) < IV_PCTILE_PER_STRIKE_LOOKBACK:
            bucket.append(float(r["iv"]))
    return by_key


def _iv_percentile_from_history(hist_ivs, today_iv):
    """Oct 8 2026 addition: where does TODAY's IV for this exact strike sit
    versus its own recent history? This is an IV percentile, not a true VRP
    percentile -- a real VRP percentile would need the realized-vol figure
    from each HISTORICAL day too (RV changes day to day), which strike_iv_
    daily doesn't capture per-row. IV percentile is the honest, buildable
    version of the same idea: "is today's richness for THIS strike unusual
    for it, or just average" -- context for the trader's own judgment, not
    a verdict.

    Deliberately not scoped to one expiry: weekly strikes roll over every
    Thursday, and restricting to a single expiry would mean almost no
    history ever accumulates. Mixing expiries is fine here because a
    strike only ever gets captured while it's inside the VRP scan zone
    (see capture_strike_iv_daily) -- so the history is self-pruning to
    periods when that literal strike number was actually close to spot,
    which is exactly when its IV is comparable.

    Returns (percentile_0_100_or_None, sessions_found)."""
    sessions = len(hist_ivs)
    if sessions < IV_PCTILE_PER_STRIKE_MIN_SESSIONS:
        return None, sessions
    below_or_equal = sum(1 for v in hist_ivs if v <= today_iv)
    pctile = round(below_or_equal / sessions * 100, 0)
    return pctile, sessions


def capture_strike_iv_daily(symbol: str = "NIFTY"):
    """EOD job (see main.py's strike_iv_capture cron): persists today's
    VRP-scan-zone strike IVs to strike_iv_daily, one row per (symbol,
    expiry, strike, option_type, trade_date). Feeds _strike_iv_percentile
    above. Reuses get_vrp_scan's own candidate computation so the stored
    IVs always match exactly what the scanner showed that day -- no
    separate/divergent calculation path to keep in sync."""
    supabase = get_supabase()
    scan = get_vrp_scan(symbol)  # nearest expiry, the one that matters most
    if scan.get("error") or not scan.get("as_of"):
        return 0
    trade_date = scan["as_of"][:10]
    expiry = scan["expiry"]
    rows = [
        {
            "trade_date": trade_date,
            "symbol": symbol,
            "expiry": expiry,
            "strike": c["strike"],
            "option_type": c["option_type"],
            "iv": c["iv"],
            "pct_from_spot": c["pct_from_spot"],
        }
        for c in (scan["ce_candidates"] + scan["pe_candidates"])
    ]
    if not rows:
        return 0
    try:
        supabase.from_("strike_iv_daily")\
            .upsert(rows, on_conflict="trade_date,symbol,expiry,strike,option_type")\
            .execute()
    except Exception as e:
        print(f"[strike_iv_daily] upsert failed for {symbol}: {e}")
        return 0
    return len(rows)


def get_vrp_scan(symbol: str = "NIFTY", expiry: str = None):
    """VRP (Volatility Risk Premium) scanner for weekly index strikes.

    Oct 2026: built per Manish's request -- for someone looking to SHORT
    weekly NIFTY/BANKNIFTY/FINNIFTY options, this ranks strikes by how
    rich the premium looks *right now*, combining two signals:

      1. VRP = IV - Realized Vol. When IV sits well above what the
         underlying has actually been realizing, premium sellers are
         historically being overpaid for the risk they're taking on.
      2. IV spike = how much that strike's IV has jumped in the last
         VRP_LOOKBACK_MINUTES, re-solving IV from the option's OWN price
         history (oi_snapshots) rather than needing a separate time-series
         table. A fresh spike (news, a sudden order, a wall shift) that
         hasn't been "earned" by a matching realized-vol move is exactly
         the kind of thing that tends to mean-revert -- a classic weekly
         short-strike setup.

    Both signals use the same Black-76 engine as gamma_exposure/vega
    (futures-based IV, 252-trading-day T) so numbers here agree with what
    those pages show for the same strike.
    """
    supabase = get_supabase()
    symbol = symbol.upper()
    today, ts_new = _resolve_gex_day(supabase, symbol)
    if not ts_new:
        return {"symbol": symbol, "candidates": [], "error": "no data"}
    today_date = date_type.fromisoformat(today)

    chain_raw = supabase.from_("oi_snapshots")\
        .select("strike,option_type,expiry,oi,last_price")\
        .eq("symbol", symbol)\
        .eq("timestamp", ts_new)\
        .execute().data or []

    expiries = sorted(set(
        r["expiry"] for r in chain_raw
        if r.get("expiry") and r["expiry"] >= today
    ))
    if not expiries:
        return {"symbol": symbol, "candidates": [], "error": "no active expiry"}
    # After the close on expiry day that contract is finished: start from the next one
    if len(expiries) > 1 and expiries[0] == today and session_left(ts_new) <= 0:
        expiries = expiries[1:]
    nearest_expiry = expiries[0]
    # Oct 8 2026: scan ANY available expiry, not just the nearest weekly --
    # per Manish's request, so a quiet weekly doesn't mean "nothing to
    # see" when a further-out expiry might be showing real VRP. Falls
    # back to nearest if an invalid/missing expiry is requested.
    expiry = expiry if expiry in expiries else nearest_expiry
    expiry_date = date_type.fromisoformat(expiry)
    dte = (expiry_date - today_date).days

    cmp_q = supabase.from_("cmp_prices")\
        .select("cmp").eq("symbol", symbol)\
        .gte("timestamp", f"{today}T00:00:00+00:00")\
        .order("timestamp", desc=True).limit(1).execute()
    spot = float(cmp_q.data[0]["cmp"]) if cmp_q.data else None
    if not spot:
        return {"symbol": symbol, "candidates": [], "error": "no spot price"}

    trading_days_left = trading_days_between(today_date, expiry_date)
    T = years_left(ts_new, expiry_date)
    # Dec 30 2026: weeklies have no future; spot in its place made calls look rich and puts cheap (see utils/option_level.py)
    F, level_source = option_level([r for r in chain_raw if r.get("expiry") == expiry], T, RISK_FREE_RATE, spot)

    # ── Weekend theta flag -- classic Indian weekly-seller point: a seller
    # collects decay for every CALENDAR day to expiry, but only takes on
    # market-move RISK for the TRADING days in between. When a weekend (or
    # holiday) falls inside that gap, the ratio of "decay earned" to "risk
    # taken" jumps for that stretch -- worth flagging explicitly rather
    # than leaving the trader to notice the calendar gap themselves.
    calendar_days_left = (expiry_date - today_date).days
    weekend_gap_days = calendar_days_left - trading_days_left
    weekend_theta_note = None
    if trading_days_left > 0 and weekend_gap_days > 0:
        weekend_theta_note = (
            f"{calendar_days_left} calendar day(s) to expiry but only "
            f"{trading_days_left} trading day(s) of market risk -- "
            f"{weekend_gap_days} non-trading day(s) of decay in between."
        )

    # ── Wall-holding check, from the always-on gex_regime_log (Oct 8 2026
    # addition) -- is the nearby wall this strike leans on actually
    # defending its level, or quietly eroding toward spot? A strike with
    # great VRP sitting behind a melting wall is a worse bet than a lower-
    # VRP strike behind a wall that's holding.
    # gex_regime_log only ever logs the NEAREST expiry's gamma walls, so
    # showing a wall reading against a far-dated expiry would be
    # misleading -- only populate these when scanning the nearest expiry.
    call_wall_status = put_wall_status = None
    call_wall_now = put_wall_now = None
    if expiry == nearest_expiry:
        try:
            regime_rows = supabase.from_("gex_regime_log")\
                .select("captured_at,call_wall_strike,put_wall_strike")\
                .eq("symbol", symbol)\
                .order("captured_at", desc=True)\
                .limit(10).execute().data or []
            if len(regime_rows) >= 2:
                newest, oldest = regime_rows[0], regime_rows[-1]
                call_wall_now = newest.get("call_wall_strike")
                put_wall_now = newest.get("put_wall_strike")
                cw_old, pw_old = oldest.get("call_wall_strike"), oldest.get("put_wall_strike")
                WALL_DRIFT_PCT = 0.3  # % move in the wall itself to call it "eroding"
                if call_wall_now and cw_old:
                    drift = (cw_old - call_wall_now) / cw_old * 100  # positive = wall moved DOWN toward spot
                    call_wall_status = "ERODING" if drift > WALL_DRIFT_PCT else "HOLDING"
                if put_wall_now and pw_old:
                    drift = (put_wall_now - pw_old) / pw_old * 100  # positive = wall moved UP toward spot
                    put_wall_status = "ERODING" if drift > WALL_DRIFT_PCT else "HOLDING"
            elif len(regime_rows) == 1:
                call_wall_now = regime_rows[0].get("call_wall_strike")
                put_wall_now = regime_rows[0].get("put_wall_strike")
        except Exception as e:
            print(f"[vrp_scan] wall-holding check unavailable: {e}")

    closes = _index_closes(supabase, symbol, today)
    rv = _rv_from_closes(closes, RV_LOOKBACK_SESSIONS)
    rv_20 = _rv_from_closes(closes, 20)
    lot_size = LOT_SIZES.get(symbol)
    MARGIN_PCT_ESTIMATE = 0.12  # rough SPAN+exposure approximation for a
                                 # short index option near the money --
                                 # NOT a real margin calc, flagged as such
                                 # in the API response and the UI.

    # ── Past snapshot, ~VRP_LOOKBACK_MINUTES back, same expiry -- to
    # measure how much each strike's IV has moved, not just where it sits.
    ts_new_dt = datetime.fromisoformat(ts_new.replace('+00:00', '')).replace(tzinfo=timezone.utc)
    past_cutoff = (ts_new_dt - timedelta(minutes=VRP_LOOKBACK_MINUTES)).isoformat()
    past_ts_q = supabase.from_("oi_snapshots")\
        .select("timestamp").eq("symbol", symbol)\
        .lte("timestamp", past_cutoff)\
        .order("timestamp", desc=True).limit(1).execute()
    past_chain: dict = {}
    past_F, past_T, past_raw_today = None, T, []
    if past_ts_q.data:
        past_ts = past_ts_q.data[0]["timestamp"]
        past_T = years_left(past_ts, expiry_date)
        past_raw = supabase.from_("oi_snapshots")\
            .select("strike,option_type,last_price,oi")\
            .eq("symbol", symbol).eq("timestamp", past_ts).eq("expiry", expiry)\
            .execute().data or []
        # Priced on the level of THAT moment. It used to fall back to the current spot, so when Nifty fell 120 points in an
        # hour every call seemed to lose 6 points of IV and every put to gain 3.
        past_F, _src = option_level(past_raw, past_T, RISK_FREE_RATE, None)
        if str(past_ts)[:10] != today:
            past_F = None  # first hour of the day: "60 minutes ago" would be yesterday's close
            past_raw_today = []
        else:
            past_raw_today = past_raw
        for r in past_raw:
            if r.get("option_type") in ("CE", "PE") and (r.get("last_price") or 0) > 0:
                past_chain[(float(r["strike"]), r["option_type"])] = r["last_price"]

    # Past moves over the same number of trading days, for "how often has it finished beyond the breakeven"
    hist_days = trading_days_left if trading_days_left < 1 else max(1, round(days_left(ts_new, expiry_date)))
    candidates = []
    for r in chain_raw:
        if r.get("expiry") != expiry or r.get("option_type") not in ("CE", "PE"):
            continue
        strike = float(r["strike"])
        pct_from_spot = (strike - spot) / spot
        if abs(pct_from_spot) > VRP_ZONE_PCT:
            continue
        opt = r["option_type"]
        # OTM only (Oct 8 2026 fix) -- a premium SELLER shorts the strike
        # that's out of the money (defined, collectable credit); an ITM
        # strike's quoted premium is mostly intrinsic value and its IV
        # tends to be noisy/unreliable on top of being the wrong trade
        # entirely. Was letting deep-ITM strikes (thin OI, inflated-looking
        # IV off stale ITM pricing) crowd out the real OTM candidates.
        if (opt == "CE" and strike < spot) or (opt == "PE" and strike > spot):
            continue
        oi = r.get("oi") or 0
        premium = r.get("last_price") or 0
        if oi < VRP_MIN_OI or premium <= 0:
            continue
        iv = implied_vol76(premium, F, strike, T, RISK_FREE_RATE, opt)
        if iv is None:
            continue

        vrp_pts = round((iv - rv) * 100, 2) if rv else None

        iv_change_pts = None
        past_premium = past_chain.get((strike, opt))
        if past_premium and past_F:
            past_iv = implied_vol76(past_premium, past_F, strike, past_T, RISK_FREE_RATE, opt)
            if past_iv:
                iv_change_pts = round((iv - past_iv) * 100, 2)

        # Probability of Profit (risk-neutral): for a short option, the
        # chance it expires worthless -- N(-d2) for a call (spot ends
        # below strike), N(d2) for a put (spot ends above strike). Same
        # Black-76 d2 as the flip-point/runway calc above.
        pop = None
        if T > 0 and iv > 0:
            d2 = (math.log(F / strike) - 0.5 * iv * iv * T) / (iv * math.sqrt(T))
            pop = round((_norm_cdf(-d2) if opt == "CE" else _norm_cdf(d2)) * 100, 1)

        # Rough ROI estimate -- premium collected vs an ESTIMATED margin
        # (not a real SPAN+exposure calc; flagged as such in the response
        # and the UI). Still useful for comparing strikes against each
        # other even if the absolute number is approximate.
        roi_pct = annualized_roi_pct = margin_estimate = None
        if lot_size:
            margin_estimate = round(spot * lot_size * MARGIN_PCT_ESTIMATE, 0)
            if margin_estimate > 0:
                roi_pct = round(premium * lot_size / margin_estimate * 100, 2)
                if calendar_days_left > 0:
                    annualized_roi_pct = round(roi_pct * (365 / calendar_days_left), 1)

        # Dec 30 2026: the gap in rupees. IV rises with distance (normal skew), so VRP points always favour the far edge;
        # the same gap is worth about 10x more money on a near strike. Shown together they tell the whole story.
        extra = round(premium - bs76_price(F, strike, T, RISK_FREE_RATE, rv, opt), 1) if rv else None
        breakeven = strike + premium if opt == "CE" else strike - premium
        be_pct = (breakeven / spot - 1) * 100
        beyond = _share_beyond(closes, hist_days, be_pct) if hist_days else None

        candidates.append({
            "strike": strike,
            "option_type": opt,
            "premium": premium,
            "pct_from_spot": round(pct_from_spot * 100, 2),
            "oi": oi,
            "iv": round(iv * 100, 2),
            "vrp": vrp_pts,
            "iv_change_60m": iv_change_pts,
            "pop": pop,
            "roi_pct": roi_pct,
            "annualized_roi_pct": annualized_roi_pct,
            "extra_premium": extra,
            "breakeven": round(breakeven, 1),
            "breakeven_pct": round(be_pct, 2),
            "past_beyond_pct": beyond,
            "group": None if pop is None else ("near" if pop < VRP_NEAR_MAX_POP else "middle" if pop <= VRP_MIDDLE_MAX_POP else "far"),
        })

    # IV percentile per strike (see _iv_percentile_from_history) -- one
    # batched history fetch for every strike in the zone, not a query per
    # strike. Gated to IV_PCTILE_PER_STRIKE_MIN_SESSIONS; below that it
    # reports the session count so the UI can show "collecting history"
    # instead of a misleadingly precise number.
    hist_map = _strike_iv_history_map(
        supabase, symbol, [(c["strike"], c["option_type"]) for c in candidates]
    )
    for c in candidates:
        hist_ivs = hist_map.get((c["strike"], c["option_type"]), [])
        pctile, sessions = _iv_percentile_from_history(hist_ivs, c["iv"])
        c["iv_percentile"] = pctile
        c["iv_percentile_sessions"] = sessions

    levels = None
    try:
        levels = oi_levels([r for r in chain_raw if r.get("expiry") == expiry], past_raw_today, spot)
    except Exception as e:
        print(f"[vrp_scan] OI levels left out: {e}")

    # Full ladder per side, ordered by distance from spot (near-ATM first)
    # -- not pre-filtered to a skew-biased top-N, so the real spread across
    # the sellable zone is visible, not just its outer edge.
    ce_side = sorted([c for c in candidates if c["option_type"] == "CE"], key=lambda c: c["strike"])
    pe_side = sorted([c for c in candidates if c["option_type"] == "PE"], key=lambda c: c["strike"], reverse=True)

    # Dec 30 2026: the single "best pick" per side is gone. Ranked on VRP points it always landed on the last strike above
    # Rs 5, and it read like a recommendation. Strikes are grouped by PoP instead. No strike is singled out inside a group:
    # on 10 days of Nifty chains no strike's IV stood more than 0.11 points above its two neighbours, so a mark would be noise.
    def _groups(side):
        out = {}
        for g in ("near", "middle", "far"):
            rows = [c for c in side if c["group"] == g]
            ex = [c["extra_premium"] for c in rows if c["extra_premium"] is not None]
            out[g] = {"strikes": len(rows), "extra_min": min(ex) if ex else None, "extra_max": max(ex) if ex else None}
        return out

    return {
        "symbol": symbol,
        "expiry": expiry,
        "available_expiries": expiries,
        "days_to_expiry": dte,
        "spot": spot,
        "futures": round(F, 2),
        "level_source": level_source,   # "implied" (from option prices) | "futures" | "spot"
        "realized_vol": round(rv * 100, 2) if rv else None,
        "realized_vol_20": round(rv_20 * 100, 2) if rv_20 else None,
        "ce_groups": _groups(ce_side),
        "pe_groups": _groups(pe_side),
        "past_window_days": hist_days or None,
        "past_windows": max(len(closes) - hist_days, 0) if hist_days else None,
        "lookback_minutes": VRP_LOOKBACK_MINUTES,
        "zone_pct": round(VRP_ZONE_PCT * 100, 1),
        "weekend_theta_note": weekend_theta_note,
        "oi_levels": levels,
        "oi_levels_past": OI_LEVEL_PAST.get(symbol) if expiry == nearest_expiry else None,
        "call_wall": call_wall_now,
        "call_wall_status": call_wall_status,   # "HOLDING" | "ERODING" | None (not enough history yet)
        "put_wall": put_wall_now,
        "put_wall_status": put_wall_status,
        "margin_estimate_note": "Margin is a rough ~12% of notional estimate, not a real SPAN+exposure figure -- check your broker's margin calculator before sizing a trade." if lot_size else None,
        "as_of": ts_new,
        "ce_candidates": ce_side,
        "pe_candidates": pe_side,
    }


VOL_SMILE_ZONE_PCT = 0.15  # wider than the VRP sellable zone (7%) -- this
                           # is for understanding WHY a strike is rich, not
                           # for picking a strike to sell, so it's fine (even
                           # useful) to show strikes outside the sellable
                           # band too.


def get_vol_surface(symbol: str = "NIFTY", expiry: str = None):
    """Oct 8 2026 addition: raw IV-by-strike (the "smile") for one expiry,
    plus ATM IV across every available expiry (the "term structure") -- so
    a seller can SEE why the VRP scanner ranked a strike the way it did
    (a kink in the smile, a jump in the term structure) instead of taking
    the scanner's VRP number on faith. Context for the trader's own
    judgment, not another auto-generated verdict.

    Reuses the exact same Black-76/252-day engine as the VRP scanner and
    gamma-squeeze page, so IVs here agree with what those pages show.
    """
    supabase = get_supabase()
    symbol = symbol.upper()
    today, ts_new = _resolve_gex_day(supabase, symbol)
    if not ts_new:
        return {"symbol": symbol, "smile": [], "term_structure": [], "error": "no data"}
    today_date = date_type.fromisoformat(today)

    chain_raw = supabase.from_("oi_snapshots")\
        .select("strike,option_type,expiry,oi,last_price")\
        .eq("symbol", symbol)\
        .eq("timestamp", ts_new)\
        .execute().data or []

    expiries = sorted(set(
        r["expiry"] for r in chain_raw
        if r.get("expiry") and r["expiry"] >= today
    ))
    if not expiries:
        return {"symbol": symbol, "smile": [], "term_structure": [], "error": "no active expiry"}
    if len(expiries) > 1 and expiries[0] == today and session_left(ts_new) <= 0:
        expiries = expiries[1:]  # finished contract
    nearest_expiry = expiries[0]
    expiry = expiry if expiry in expiries else nearest_expiry
    expiry_date = date_type.fromisoformat(expiry)

    cmp_q = supabase.from_("cmp_prices")\
        .select("cmp").eq("symbol", symbol)\
        .gte("timestamp", f"{today}T00:00:00+00:00")\
        .order("timestamp", desc=True).limit(1).execute()
    spot = float(cmp_q.data[0]["cmp"]) if cmp_q.data else None
    if not spot:
        return {"symbol": symbol, "smile": [], "term_structure": [], "error": "no spot price"}

    by_expiry: dict = {}
    for r in chain_raw:
        by_expiry.setdefault(r.get("expiry"), []).append(r)

    # ── Smile: IV across the strike ladder for the selected expiry, both
    # sides, OTM only (ITM premium is mostly intrinsic value and its
    # back-solved IV is noisy -- same reasoning as the VRP scanner).
    rows = by_expiry.get(expiry, [])
    T = years_left(ts_new, expiry_date)
    F, _src = option_level(rows, T, RISK_FREE_RATE, spot)

    smile = []
    for r in rows:
        if r.get("option_type") not in ("CE", "PE"):
            continue
        strike = float(r["strike"])
        pct_from_spot = (strike - spot) / spot
        if abs(pct_from_spot) > VOL_SMILE_ZONE_PCT:
            continue
        opt = r["option_type"]
        if (opt == "CE" and strike < spot) or (opt == "PE" and strike > spot):
            continue  # OTM only, same reasoning as the VRP scanner
        premium = r.get("last_price") or 0
        if premium <= 0:
            continue
        iv = implied_vol76(premium, F, strike, T, RISK_FREE_RATE, opt)
        if iv is None:
            continue
        smile.append({
            "strike": strike,
            "option_type": opt,
            "pct_from_spot": round(pct_from_spot * 100, 2),
            "iv": round(iv * 100, 2),
        })
    smile.sort(key=lambda c: c["strike"])

    # ── Term structure: ATM IV at every available expiry, so a jump
    # between two expiries (e.g. an event sitting between them) is visible
    # at a glance rather than inferred from scanning each one separately.
    term_structure = []
    for exp in expiries:
        exp_date = date_type.fromisoformat(exp)
        exp_rows = by_expiry.get(exp, [])
        exp_T = years_left(ts_new, exp_date)
        exp_fut, _src = option_level(exp_rows, exp_T, RISK_FREE_RATE, spot)
        atm_iv = _atm_iv_for_rows(exp_rows, spot, exp_T, forward=exp_fut)
        term_structure.append({
            "expiry": exp,
            "days_to_expiry": (exp_date - today_date).days,
            "atm_iv": round(atm_iv * 100, 2) if atm_iv is not None else None,
        })

    return {
        "symbol": symbol,
        "expiry": expiry,
        "available_expiries": expiries,
        "spot": spot,
        "futures": round(F, 2),
        "zone_pct": round(VOL_SMILE_ZONE_PCT * 100, 1),
        "as_of": ts_new,
        "smile": smile,
        "term_structure": term_structure,
    }


GAP_SPIKE_MIN_GAP_PCT = 0.4       # |open vs prev close| %, below this it's
                                   # just normal day-to-day drift, not a gap
GAP_SPIKE_MIN_IV_PCTILE = 75.0    # a strike's IV needs to sit at/above this
                                   # percentile of its OWN recent history
                                   # (see _iv_percentile_from_history) to
                                   # count as "spiked", not just "a bit rich"


def get_gap_iv_scan(symbol: str = "NIFTY"):
    """Oct 8 2026 addition: passive detector for Manish's gap-down (or
    gap-up) IV-spike-selling idea -- "sell into the spike, let IV crush
    mean-revert." This does NOT place or suggest a trade; it surfaces the
    two facts a seller would check by hand before deciding anything:

      1. Has the index moved meaningfully away from yesterday's close --
         either at the open (the classic "gap") OR by drifting there
         later in the session? Tracked as TWO separate numbers:
         "gap_pct" (open vs prev close, fixed once the day's open tick
         lands) and "move_from_close_pct" (CURRENT spot vs prev close,
         updates every call) -- so a quiet open that slides into a real
         move by noon still counts, not just a move visible at 9:15am.
         Either one crossing GAP_SPIKE_MIN_GAP_PCT counts as "moved".
      2. Is any strike's IV actually elevated *for that strike*, not just
         elevated in absolute terms? Reuses the per-strike IV percentile
         already computed by get_vrp_scan/_iv_percentile_from_history, so
         "spiked" means "unusually rich for THIS strike's own history",
         the same honest percentile the VRP scanner already shows.

    Meant to be polled through the day (the frontend does, every few
    minutes) -- spike_detected can flip true well after the open if IV
    genuinely spikes later, not just in the first few minutes.

    Deliberately does not attempt to predict/backtest the IV-crush pattern
    yet -- strike_iv_daily only started capturing Oct 8 2026, so there
    isn't enough history for an honest "after past moves like this, IV
    typically fell by X% over Y sessions" statistic. That can be added once
    enough sessions have accumulated; showing it earlier would mean
    showing a stat built on noise.
    """
    supabase = get_supabase()
    symbol = symbol.upper()
    today, ts_new = _resolve_gex_day(supabase, symbol)
    if not ts_new:
        return {"symbol": symbol, "error": "no data"}

    prev_bar_q = supabase.from_("spot_daily_bars")\
        .select("trade_date,close").eq("symbol", symbol)\
        .lt("trade_date", today)\
        .order("trade_date", desc=True).limit(1).execute()
    prev_close = float(prev_bar_q.data[0]["close"]) if prev_bar_q.data else None

    open_q = supabase.from_("cmp_prices")\
        .select("cmp,timestamp").eq("symbol", symbol)\
        .gte("timestamp", f"{today}T00:00:00+00:00")\
        .order("timestamp", desc=False).limit(1).execute()
    today_open = float(open_q.data[0]["cmp"]) if open_q.data else None

    gap_pct = None
    if prev_close and today_open:
        gap_pct = round((today_open - prev_close) / prev_close * 100, 2)

    # Reuses the exact same VRP-scan candidates (nearest expiry) so the IV
    # percentile shown here always matches what the VRP scanner itself
    # shows for that strike -- no second, divergent calculation. Also
    # gives us the live spot for move_from_close_pct below.
    scan = get_vrp_scan(symbol)
    if scan.get("error"):
        return {
            "symbol": symbol, "prev_close": prev_close, "today_open": today_open,
            "gap_pct": gap_pct, "error": scan["error"],
        }

    spot = scan["spot"]
    move_from_close_pct = None
    if prev_close and spot:
        move_from_close_pct = round((spot - prev_close) / prev_close * 100, 2)

    candidates = scan["ce_candidates"] + scan["pe_candidates"]
    ranked = sorted(
        (c for c in candidates if c.get("iv_percentile") is not None),
        key=lambda c: c["iv_percentile"], reverse=True,
    )
    top_spiked = ranked[:6]

    # "Moved" if EITHER the open gap OR where spot sits right now vs
    # yesterday's close crosses the threshold -- catches both a gap that
    # was visible at 9:15am and a quiet open that slides into a real move
    # later in the session.
    biggest_move_pct = max(
        (v for v in (gap_pct, move_from_close_pct) if v is not None),
        key=abs, default=None,
    )
    moved_down = biggest_move_pct is not None and biggest_move_pct <= -GAP_SPIKE_MIN_GAP_PCT
    moved_up = biggest_move_pct is not None and biggest_move_pct >= GAP_SPIKE_MIN_GAP_PCT
    iv_spike_present = any(c["iv_percentile"] >= GAP_SPIKE_MIN_IV_PCTILE for c in top_spiked)
    spike_detected = (moved_down or moved_up) and iv_spike_present

    return {
        "symbol": symbol,
        "as_of": scan["as_of"],
        "expiry": scan["expiry"],
        "spot": spot,
        "prev_close": prev_close,
        "today_open": today_open,
        "gap_pct": gap_pct,
        "move_from_close_pct": move_from_close_pct,
        "move_direction": "DOWN" if moved_down else ("UP" if moved_up else "FLAT"),
        "gap_threshold_pct": GAP_SPIKE_MIN_GAP_PCT,
        "iv_pctile_threshold": GAP_SPIKE_MIN_IV_PCTILE,
        "spike_detected": spike_detected,
        "candidates": top_spiked,
        "note": "Context only -- not a buy/sell signal. Check the strike's own PoP/premium before deciding anything.",
    }
