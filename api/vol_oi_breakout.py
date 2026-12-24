"""
vol_oi_breakout.py - Volume + OI Breakout scanner
Persists EOD snapshot to Supabase so it survives Railway restarts.
Fixes:
- Price change now uses prev close → current (not FUT open → now)
- ±0.3% threshold applied before classifying signal direction

Known issue (Jul 14): the EOD save can catch a price the instant before
market close settles fully, permanently freezing a slightly-stale number
for the rest of the day. Restarting the process (this comment triggers a
redeploy) clears the in-memory cache and forces a fresh recompute from
daily_oi_summary, which always has the correct settled close.
"""
import time as time_module
from datetime import datetime, timezone, timedelta

_breakout_cache = {}
_breakout_cache_time = 0.0

def _attach_adx(supabase, signals):
    """Adds ADX(14) trend-strength data to each signal — 'trending' means a
    genuine directional move is underway (ADX >= 25), not just noise, even
    if the OI/volume numbers look identical to a choppier stock."""
    if not signals:
        return signals
    try:
        # Hourly, not daily — see adx_analysis.py's get_combined_adx_map
        # docstring for why daily is disabled until symbols have more history.
        from api.adx_analysis import get_hourly_adx_map
        symbols = [s["symbol"] for s in signals]
        adx_map = get_hourly_adx_map(supabase, symbols=symbols)
        for s in signals:
            adx_data = adx_map.get(s["symbol"])
            s["adx"] = adx_data["adx"] if adx_data else None
            s["adx_trending"] = adx_data["trending"] if adx_data else None
            s["adx_watch"] = adx_data["watch"] if adx_data else None
    except Exception as e:
        print(f"[VOL_OI_BREAKOUT] ADX attach failed (non-fatal): {e}")
        for s in signals:
            s.setdefault("adx", None)
            s.setdefault("adx_trending", None)
            s.setdefault("adx_watch", None)
    return signals

def is_market_hours():
    import pytz
    ist = pytz.timezone('Asia/Kolkata')
    now = datetime.now(ist)
    if now.weekday() >= 5:
        return False
    from utils.market_calendar import is_nse_weekday_holiday_today
    if is_nse_weekday_holiday_today():
        return False
    mins = now.hour * 60 + now.minute
    # BUG FIX (Aug 3 2026): was <= 930 (15:30) — CAS goes live today,
    # F&O trades until 15:40 (940 mins) now.
    return 555 <= mins <= 940

def is_weekday():
    import pytz
    ist = pytz.timezone('Asia/Kolkata')
    return datetime.now(ist).weekday() < 5

def get_price_context(cmp, day_high, day_low, signal_type=None):
    if day_high <= day_low or day_high == 0:
        return {"label": "Mid Range", "color": "GRAY"}
    day_range = day_high - day_low
    pct_from_high = round((day_high - cmp) / day_high * 100, 2)
    pct_from_low  = round((cmp - day_low) / day_low * 100, 2)
    range_pos     = (cmp - day_low) / day_range * 100

    if pct_from_high <= 0.3:
        return {"label": "At Day High", "color": "EMERALD"}
    elif pct_from_low <= 0.3:
        return {"label": "At Day Low", "color": "RED"}

    # For Short Buildup — highlight recovery from lows as a caution signal
    # Any position above 30% of day range = not at lows = caution for bears
    if signal_type == "SHORT_BUILDUP" and range_pos >= 30:
        return {"label": f"Recovered +{pct_from_low}% from Low ⚠️", "color": "AMBER"}

    elif pct_from_high > 1.5:
        return {"label": f"Off High -{pct_from_high}%", "color": "AMBER"}
    elif pct_from_low > 1.5 and range_pos <= 40:
        return {"label": f"Off Low +{pct_from_low}%", "color": "CYAN"}
    elif range_pos >= 60:
        return {"label": f"Off High -{pct_from_high}%", "color": "AMBER"}
    elif range_pos <= 40:
        return {"label": f"Off Low +{pct_from_low}%", "color": "CYAN"}
    else:
        return {"label": "Mid Range", "color": "GRAY"}

def classify_signal(oi_chg_pct, price_chg):
    """Classify signal with ±0.3% price threshold to avoid flat-price misfires."""
    if oi_chg_pct > 0 and price_chg >= 0.3:
        return "LONG_BUILDUP", "Long Buildup"
    elif oi_chg_pct > 0 and price_chg <= -0.3:
        return "SHORT_BUILDUP", "Short Buildup"
    elif oi_chg_pct < 0 and price_chg >= 0.3:
        return "SHORT_COVERING", "Short Covering"
    elif oi_chg_pct < 0 and price_chg <= -0.3:
        return "LONG_UNWINDING", "Long Unwinding"
    else:
        return None, None  # flat price — skip

def _load_from_supabase(supabase):
    """Load last saved EOD snapshot from Supabase."""
    try:
        result = supabase.from_("vol_oi_breakout_cache")\
            .select("*")\
            .eq("id", 1)\
            .limit(1)\
            .execute()
        print(f"[VOL_OI_BREAKOUT] Supabase load: {len(result.data) if result.data else 0} rows")
        if result.data:
            row = result.data[0]
            signals = row.get("signals", [])
            if isinstance(signals, str):
                import json
                signals = json.loads(signals)
            total = row.get("total", len(signals))
            print(f"[VOL_OI_BREAKOUT] Loaded {len(signals)} signals for {row.get('trade_date')}")
            return {
                "signals":         signals,
                "total":           total,
                "date":            str(row.get("trade_date", "")),
                "is_eod_snapshot": True,
            }
    except Exception as e:
        import traceback
        print(f"[VOL_OI_BREAKOUT] Supabase load failed: {e}")
        traceback.print_exc()
    return None

def _save_to_supabase(supabase, signals, total, trade_date):
    """Persist EOD snapshot to Supabase — survives Railway restarts."""
    try:
        supabase.from_("vol_oi_breakout_cache")\
            .upsert({
                "id":         1,
                "signals":    signals,
                "total":      total,
                "trade_date": trade_date,
                "computed_at": datetime.now(timezone.utc).isoformat(),
            })\
            .execute()
        print(f"[VOL_OI_BREAKOUT] EOD snapshot saved to Supabase — {total} signals")
    except Exception as e:
        print(f"[VOL_OI_BREAKOUT] Supabase save failed: {e}")

def _resolve_eod_trade_date(now_ist):
    """The trading session an off-hours EOD snapshot should represent --
    today if market closed for the day (after 3:40 PM) but today was itself
    a trading day, otherwise the most recent prior trading day. Shared by
    get_vol_oi_breakout()'s cache-date checks and _get_eod_from_summary()'s
    own query so the two can never disagree about which day is "today" --
    see the Oct 24 2026 fix note below for what happens when they do.
    """
    check = now_ist.date()
    # Post-market: use today if after 3:40 PM, else use previous trading day
    # BUG FIX (Aug 3 2026): was 15:30 — CAS goes live today, F&O trades
    # until 15:40 now.
    if not is_market_hours():
        market_closed_today = now_ist.hour > 15 or (now_ist.hour == 15 and now_ist.minute >= 40)
        if not market_closed_today:
            check -= timedelta(days=1)
            while check.weekday() >= 5:
                check -= timedelta(days=1)
    # Nov 21 2026: a Saturday/Sunday is never a session. After 3:40 PM on a weekend this used to resolve to the weekend
    # date itself, which saved an empty snapshot over Friday's signals.
    while check.weekday() >= 5:
        check -= timedelta(days=1)
    # Dec 24 2026: expiry week -> stay on the last day confirmed by NSE's final files until today's are in, like Positional
    if not is_market_hours():
        try:
            from utils.db import get_supabase
            from utils.expiry_week import expiry_week_state
            st = expiry_week_state(get_supabase(), use_cache=False)
            if st.get("hold") and st.get("data_date") and st["data_date"] < check.isoformat():
                return st["data_date"]
        except Exception as e:
            print(f"[VOL_OI_BREAKOUT] expiry-week check failed (no hold): {e}")
    return check.isoformat()

def _in_rollover_window(day):
    """True when `day` is in the last days before the monthly expiry, when positions move to the next month."""
    try:
        from services.fut_oi_final import ROLLOVER_DAYS
        from api.positional_intelligence import _get_expiry_and_series
        d = datetime.strptime(str(day)[:10], "%Y-%m-%d").date()
        exp = datetime.strptime(str(_get_expiry_and_series(d)[0])[:10], "%Y-%m-%d").date()
        return 0 <= (exp - d).days <= ROLLOVER_DAYS
    except Exception as e:
        print(f"[VOL_OI_BREAKOUT] rollover check failed (near month used): {e}")
        return False

def _get_eod_from_summary(supabase, now_ist):
    """Fallback: compute Vol+OI breakout from daily_oi_summary when cache is stale."""
    from collections import defaultdict
    trade_date = _resolve_eod_trade_date(now_ist)

    rows = supabase.from_("daily_oi_summary")\
        .select("symbol, fut_vol, oi_chg_pct, fut_oi_chg_pct, fut_oi_chg_pct_next, fut_oi_close, fut_oi_close_next, price_chg_pct, fut_price_chg_pct, close_price")\
        .eq("trade_date", trade_date)\
        .gt("fut_vol", 0)\
        .limit(500)\
        .execute()

    # Dec 24 2026: only the last 5 sessions are used; 35 days had grown past the 5,000-row limit and could lose recent days
    hist_start = (now_ist.date() - timedelta(days=18)).isoformat()
    hist = supabase.from_("daily_oi_summary")\
        .select("symbol, trade_date, fut_vol, fut_oi_close, fut_oi_close_next")\
        .gte("trade_date", hist_start)\
        .lt("trade_date", trade_date)\
        .gt("fut_vol", 0)\
        .limit(5000)\
        .execute()

    # Dec 24 2026: expiry week -> near + next month OI together. On the near month alone every stock reads Short Covering or
    # Long Unwinding, which is only rollover (AXISBANK 23 Dec: near -39%, both months +3.5%).
    from utils.oi_math import combined_oi_pct, is_real_expiry_day, totals_change_pct
    rollover = _in_rollover_window(trade_date) or _in_rollover_window(now_ist.date())  # same rule as Positional
    expiry_day = rollover and is_real_expiry_day(datetime.strptime(trade_date, "%Y-%m-%d").date())
    last_row = {}
    for r in (hist.data or []):
        p = last_row.get(r["symbol"])
        if p is None or str(r["trade_date"]) > str(p["trade_date"]):
            last_row[r["symbol"]] = r

    sym_hist = defaultdict(list)
    for r in (hist.data or []):
        sym_hist[r["symbol"]].append((r.get("trade_date"), int(r.get("fut_vol") or 0)))

    # Dec 23 2026: around a split / bonus the shares are a different size, so volume, OI and price can't be compared across it
    try:
        from utils.corp_action import flagged_days
        _ca = flagged_days(supabase)
    except Exception:
        _ca = frozenset()

    signals = []
    for r in (rows.data or []):
        sym = r["symbol"]
        vol_today = int(r.get("fut_vol") or 0)
        recent5 = sorted(sym_hist[sym], key=lambda x: x[0], reverse=True)[:5]
        if recent5 and any(s == sym.upper() and str(recent5[-1][0])[:10] < d <= trade_date for (s, d) in _ca):
            continue
        hist_vols = [v for _, v in recent5]
        avg_5d = sum(hist_vols) / len(hist_vols) if hist_vols else 0
        vol_ratio = round(vol_today / avg_5d, 2) if avg_5d > 0 else 0
        if vol_ratio < 1.5:
            continue
        fut_oi_chg = float(r.get("fut_oi_chg_pct") or 0)
        if rollover:
            comb = totals_change_pct(r, last_row[sym]) if (expiry_day and sym in last_row) else None
            if comb is None:
                comb = combined_oi_pct(r.get("fut_oi_close"), r.get("fut_oi_chg_pct"), r.get("fut_oi_close_next"), r.get("fut_oi_chg_pct_next"))
            if comb is not None:
                fut_oi_chg = comb
        using_fut_oi = fut_oi_chg != 0 or rollover
        oi_chg = round(fut_oi_chg if using_fut_oi else float(r.get("oi_chg_pct") or 0), 2)
        if abs(oi_chg) < 2.0:
            continue
        # BUG FIX (Oct 18 2026): reverting the Oct 15 2026 change above.
        # fut_price_chg_pct is the FUT contract's own TODAY-ONLY open->close
        # move and hides overnight gaps -- see api/positional_intelligence.py's
        # Oct 18 2026 fix for the full writeup. EOD uses prev_close -> close
        # (cash price_chg_pct) for both the options-OI and futures-OI cases;
        # that's the correct "did the price actually move today" basis.
        price_chg = round(float(r.get("price_chg_pct") or 0), 2)
        cmp = float(r.get("close_price") or 0)

        sig_type, sig_label = classify_signal(oi_chg, price_chg)
        if sig_type is None:
            continue  # flat price — skip

        # Use saved day_high/day_low from daily_oi_summary if available
        # Get intraday high/low from cmp_prices for today
        day_high = cmp
        day_low  = cmp
        try:
            hl_res = supabase.from_("cmp_prices")\
                .select("cmp")\
                .eq("symbol", sym)\
                .gte("timestamp", f"{trade_date}T03:45:00+00:00")\
                .lte("timestamp", f"{trade_date}T10:00:00+00:00")\
                .execute()
            if hl_res.data:
                prices = [float(r["cmp"]) for r in hl_res.data]
                day_high = max(prices)
                day_low  = min(prices)
        except:
            pass
        # Use actual H/L from cmp_prices for proper context
        price_ctx = get_price_context(cmp, day_high, day_low, sig_type)

        signals.append({
            "symbol":          sym,
            "cmp":             cmp,
            "day_high":        day_high,
            "day_low":         day_low,
            "oi_chg_pct":      oi_chg,
            "price_chg_pct":   price_chg,
            "vol_latest":      vol_today,
            "vol_avg_5d":      round(avg_5d),
            "vol_ratio":       vol_ratio,
            "signal_type":     sig_type,
            "signal_label":    sig_label,
            "oi_basis":        "near_next" if rollover else "near",
            "price_context":   price_ctx["label"],
            "price_ctx_color": price_ctx["color"],
            "cpr_position":    None,
            "cpr_width_label": None,
            "cpr_width_emoji": None,
        })

    signals = _attach_adx(supabase, signals)
    signals.sort(key=lambda x: (x["vol_ratio"], abs(x["oi_chg_pct"])), reverse=True)
    return {
        "signals":         signals[:10],
        "total":           len(signals),
        "date":            trade_date,
        "is_eod_snapshot": True,
        "oi_basis":        "near_next" if rollover else "near",
    }

def get_vol_oi_breakout(supabase):
    global _breakout_cache, _breakout_cache_time

    import pytz
    ist = pytz.timezone('Asia/Kolkata')
    now_ist = datetime.now(ist)
    today = now_ist.strftime('%Y-%m-%d')

    # Post-market or weekend: serve EOD snapshot
    if not is_market_hours():
        # BUG FIX (Oct 24 2026): "Vol+OI Breakout stuck loading" -- every
        # one of these cache checks compared against calendar "today", but
        # on a non-trading day (weekend/holiday, or before 3:40 PM on a day
        # that's still "today" chronologically but the session hasn't
        # closed) the EOD snapshot this endpoint actually serves is dated
        # the PREVIOUS trading day via _resolve_eod_trade_date() below --
        # e.g. "today"=Saturday but the computed snapshot's date=Friday.
        # That mismatch meant fresh.get("date") == today was always False
        # on a weekend, so the freshly-computed result was never written to
        # either the in-memory cache or the vol_oi_breakout_cache table --
        # every single request recomputed the full thing from scratch
        # (including the per-symbol cmp_prices lookups in
        # _get_eod_from_summary), measured on Railway at a consistent ~30s
        # per call. Compare against the actual resolved trade date instead.
        expected_date = _resolve_eod_trade_date(now_ist)
        # Dec 24 2026: a copy worked out on the other basis (near month only vs near + next) is not reused either
        want_basis = "near_next" if (_in_rollover_window(expected_date) or _in_rollover_window(now_ist.date())) else "near"
        def _same_basis(c):
            return all((x.get("oi_basis") or "near") == want_basis for x in (c.get("signals") or []))
        # Invalidate cache if stale date
        if _breakout_cache.get("date") != expected_date or not _same_basis(_breakout_cache):
            _breakout_cache = {}
            _breakout_cache_time = 0.0
        # Check if today's snapshot exists in cache
        if _breakout_cache.get("signals") and _breakout_cache.get("date") == expected_date:
            return dict(_breakout_cache, is_eod_snapshot=True)
        saved = _load_from_supabase(supabase)
        # Only serve saved data if it's from the expected trading day
        if saved and saved.get("date") == expected_date and _same_basis(saved):
            saved["oi_basis"] = want_basis
            _breakout_cache = saved
            return saved
        # Today's data not yet saved — compute fresh from the fully-settled
        # daily_oi_summary table (reliable source), then persist THIS result
        # so subsequent requests today load fast without recomputing.
        fresh = _get_eod_from_summary(supabase, now_ist)
        if fresh.get("signals") is not None and fresh.get("date") == expected_date:
            try:
                _save_to_supabase(supabase, fresh["signals"], fresh["total"], fresh["date"])
                _breakout_cache = fresh
                _breakout_cache_time = time_module.time()
            except Exception as e:
                print(f"[VOL_OI_BREAKOUT] Failed to persist EOD snapshot: {e}")
        return fresh

    # ── MARKET HOURS ONLY BELOW THIS LINE ────────────────────────────────
    # During market hours NEVER serve EOD snapshot from Supabase
    # Always compute live from oi_snapshots

    # During market hours: use in-memory cache (5 min TTL)
    # Invalidate cache if it contains stale date (yesterday's data)
    if _breakout_cache and _breakout_cache.get("date") != today:
        print(f"[VOL_OI_BREAKOUT] Cache date mismatch — clearing stale cache")
        _breakout_cache = {}
        _breakout_cache_time = 0.0
    if _breakout_cache and (time_module.time() - _breakout_cache_time) < 300:
        return _breakout_cache
    # Never load from Supabase during market hours — always compute live
    print(f"[VOL_OI_BREAKOUT] Market hours — computing live data for {today}")

    try:
        # ── Step 1: Today's FUT snapshots ─────────────────────────────────
        # BUG FIX (Jul 20 2026): limit(10000) sorted oldest-first meant that
        # once today's row count passed 10k (~11:30 AM on a normal day), the
        # query silently stopped seeing anything captured after that point —
        # "latest" oi/vol/price was frozen at whatever existed at the 10k
        # mark, growing more stale as the day went on. At ~75 rows/min this
        # blind spot only gets worse as symbol count/capture frequency grow.
        # Raised to 50000 (full day ≈ 28k rows at current pace) so "latest"
        # always reflects genuinely live data through market close.
        today_rows = supabase.from_("oi_snapshots")\
            .select("symbol, timestamp, oi, volume, last_price, expiry")\
            .eq("option_type", "FUT")\
            .gte("timestamp", f"{today}T00:00:00+00:00")\
            .order("timestamp", desc=False)\
            .limit(50000)\
            .execute()

        if not today_rows.data:
            return {"signals": [], "total": 0}

        # ── Step 2: Build per-symbol data (nearest expiry only) ───────────
        sym_data = {}
        for r in today_rows.data:
            sym    = r["symbol"]
            expiry = str(r.get("expiry") or "")
            oi     = int(r.get("oi") or 0)
            vol    = int(r.get("volume") or 0)
            price  = float(r.get("last_price") or 0)

            if sym not in sym_data:
                sym_data[sym] = {"expiry": expiry, "oi": [], "volume": [], "prices": []}

            cur_expiry = sym_data[sym]["expiry"]
            if cur_expiry and expiry and expiry > cur_expiry:
                continue
            if expiry and expiry != cur_expiry:
                sym_data[sym]["expiry"] = expiry
                sym_data[sym]["oi"] = []
                sym_data[sym]["volume"] = []
                sym_data[sym]["prices"] = []

            sym_data[sym]["oi"].append(oi)
            sym_data[sym]["volume"].append(vol)
            sym_data[sym]["prices"].append(price)

       # ── Step 3: 5-day historical volume from daily_oi_summary ─────────
        hist_start = (datetime.now(timezone.utc) - timedelta(days=10)).strftime('%Y-%m-%d')
        hist_rows = supabase.from_("daily_oi_summary")\
            .select("symbol, trade_date, fut_vol")\
            .gte("trade_date", hist_start)\
            .lt("trade_date", today)\
            .gt("fut_vol", 0)\
            .limit(1000)\
            .execute()

        from collections import defaultdict
        sym_date_vol = defaultdict(list)
        for r in (hist_rows.data or []):
            sym = r["symbol"]
            vol = int(r.get("fut_vol") or 0)
            if vol > 0:
                sym_date_vol[sym].append((r.get("trade_date"), vol))

        hist_avg_vol = {}
        for sym, entries in sym_date_vol.items():
            recent5 = sorted(entries, key=lambda x: x[0], reverse=True)[:5]
            vols = [v for _, v in recent5]
            if vols:
                hist_avg_vol[sym] = sum(vols) / len(vols)

        # ── Step 4: CPR levels ────────────────────────────────────────────
        cpr_rows = supabase.from_("cpr_levels")\
            .select("symbol, tc, bc, width_label, width_emoji, prev_close")\
            .eq("trade_date", today)\
            .execute()
        cpr_map = {r["symbol"]: r for r in (cpr_rows.data or [])}

        # ── Step 5: Prev close prices (for accurate price change) ─────────
        # BUG FIX (Oct 5 2026), part 1: prev-trading-day date selection was
        # weekend-only (weekday<5), not NSE-holiday aware -- same
        # duplicated-date-logic bug already fixed in api/cpr.py and
        # api/oi_pulse.py. Delegate to the shared helper.
        #
        # BUG FIX (Oct 5 2026), part 2 -- the bigger one: prev_close was
        # sourced from cmp_prices' last intraday LTP poll of the prev day,
        # which is NOT the exchange's official closing price (NSE's close
        # is set by a post-15:30 closing auction and can differ meaningfully
        # from the last continuous-session LTP -- confirmed live, a ~2.5%
        # gap for ANGELONE). cpr_levels.prev_close (already queried above
        # for tc/bc) is sourced from Kite's official daily candle and is the
        # correct value -- use it first, falling back to the cmp_prices
        # approximation only for a symbol cpr_levels doesn't have yet.
        prev_close_map = {}
        for sym, row in cpr_map.items():
            if row.get("prev_close") is not None:
                prev_close_map[sym] = float(row["prev_close"])

        from datetime import datetime as _dt
        from utils.market_calendar import get_prev_trading_day
        prev_date = get_prev_trading_day(_dt.strptime(today, '%Y-%m-%d').date()).strftime('%Y-%m-%d')

        prev_cmp_res = supabase.from_("cmp_prices")\
            .select("symbol, cmp")\
            .gte("timestamp", f"{prev_date}T00:00:00+00:00")\
            .lte("timestamp", f"{prev_date}T23:59:59+00:00")\
            .order("timestamp", desc=True)\
            .limit(500)\
            .execute()

        seen_prev = set()
        for row in (prev_cmp_res.data or []):
            sym = row["symbol"]
            if sym not in prev_close_map and sym not in seen_prev:
                prev_close_map[sym] = float(row["cmp"])
                seen_prev.add(sym)

        # ── Step 6: Compute signals ────────────────────────────────────────
        signals = []
        for sym, d in sym_data.items():
            oi_list    = d["oi"]
            vol_list   = d["volume"]
            price_list = d["prices"]

            if len(oi_list) < 3:
                continue

            oi_open  = oi_list[1]
            vol_open = vol_list[1]
            oi_now   = oi_list[-1]
            vol_now  = vol_list[-1]
            cmp      = price_list[-1]

            if not oi_open or not vol_open or not cmp:
                continue

            oi_chg_pct = round((oi_now - oi_open) / oi_open * 100, 2)
            avg_vol_5d = hist_avg_vol.get(sym, 0)
            vol_ratio  = round(vol_now / avg_vol_5d, 2) if avg_vol_5d > 0 else 0

            if vol_ratio < 1.5:
                continue
            if abs(oi_chg_pct) < 2.0:
                continue

            # Use prev close → current CMP for price change (consistent with Market Pulse)
            prev_close = prev_close_map.get(sym, 0)
            if prev_close > 0:
                price_chg = round((cmp - prev_close) / prev_close * 100, 2)
            else:
                # Fallback to intraday if no prev close available
                price_open = price_list[1] if len(price_list) >= 2 else price_list[0]
                price_chg = round((cmp - price_open) / price_open * 100, 2) if price_open else 0

            sig_type, sig_label = classify_signal(oi_chg_pct, price_chg)
            if sig_type is None:
                continue  # flat price — skip

            valid_prices = [p for p in price_list if p > 0]
            day_high = max(valid_prices) if valid_prices else cmp
            day_low  = min(valid_prices) if valid_prices else cmp
            price_ctx = get_price_context(cmp, day_high, day_low, sig_type)

            cpr = cpr_map.get(sym, {})
            cpr_position = None
            if cpr:
                tc = float(cpr.get("tc") or 0)
                bc = float(cpr.get("bc") or 0)
                if tc and bc:
                    cpr_position = "Above CPR" if cmp > tc else "Below CPR" if cmp < bc else "Inside CPR"

            signals.append({
                "symbol":          sym,
                "cmp":             cmp,
                "day_high":        day_high,
                "day_low":         day_low,
                "oi_chg_pct":      oi_chg_pct,
                "price_chg_pct":   price_chg,
                "vol_latest":      vol_now,
                "vol_avg_5d":      round(avg_vol_5d),
                "vol_ratio":       vol_ratio,
                "signal_type":     sig_type,
                "signal_label":    sig_label,
                "price_context":   price_ctx["label"],
                "price_ctx_color": price_ctx["color"],
                "cpr_position":    cpr_position,
                "cpr_width_label": cpr.get("width_label"),
                "cpr_width_emoji": cpr.get("width_emoji"),
            })

        signals = _attach_adx(supabase, signals)
        signals.sort(key=lambda x: (x["vol_ratio"], abs(x["oi_chg_pct"])), reverse=True)
        top_signals = signals[:10]

        result = {
            "signals":         top_signals,
            "total":           len(signals),
            "date":            today,
            "is_eod_snapshot": False,
        }

        # BUG FIX (Jul 19): used to save straight to Supabase here the moment
        # any request landed at/after 3:30pm, using whatever the LIVE intraday
        # computation looked like at that exact instant — which could be a
        # split-second before the true final numbers settled (same root cause
        # as the Jul 14 DIVISLAB incident). That flawed snapshot would then get
        # served for the rest of the day with no way to self-correct. Now the
        # only thing ever persisted is the result of _get_eod_from_summary(),
        # which reads from the fully-settled daily_oi_summary table instead —
        # see the persistence call in get_vol_oi_breakout()'s post-market path.

        _breakout_cache.update(result)
        _breakout_cache_time = time_module.time()
        print(f"[VOL_OI_BREAKOUT] {len(signals)} signals computed")
        return result

    except Exception as e:
        import traceback
        traceback.print_exc()
        print(f"[VOL_OI_BREAKOUT] Error: {e}")
        saved = _load_from_supabase(supabase)
        if saved:
            return saved
        return {"signals": [], "total": 0, "error": str(e)}
