"""
oi_buildup_period.py
Rolling weekly (5 trading days) and monthly (current series) FUT OI buildup
ranking — reuses daily_oi_summary.fut_oi_chg_pct, compounded across the
window to get a true cumulative change (not a simple sum, since daily %
changes compound rather than add).

"Monthly" means "since the current F&O series started", NOT a blind rolling
20-day window — a rolling window can cross a monthly rollover, where FUT OI
resets to a new contract. That produces one artificially huge daily % change
(comparing fresh low OI against the old expiring contract) which then wrecks
the whole cumulative figure once compounded. Weekly stays a simple rolling
window since a week rarely crosses rollover.

Also computes avg_daily_fut_vol as a RATIO vs the equivalent previous period
(prior 5 trading days for weekly, prior series for monthly), not a raw
absolute number — e.g. "1.2x" meaning 20% more daily volume than last period.
"""
from datetime import datetime, timedelta

PERIOD_DAYS = {"weekly": 5, "monthly": 20}
NEW_FNO_DAYS = 45   # stocks this new to F&O started from very little OI, so their % growth looks huge


def stealth_tier(oi_pct, price_pct):
    """Dec 30 2026: OI added while the price ended close to where it began. Same bands the page always used, but worked out here for
    every stock: the page used to look for it only inside the 30 biggest OI moves, where the price has nearly always run already.
    Only rising OI counts; a quiet price with OI leaving is not a build-up."""
    p = abs(price_pct)
    if oi_pct >= 10 and p <= 1.0:
        return "Elite"
    if oi_pct >= 6 and p <= 2.0:
        return "Strong"
    if oi_pct >= 4 and p <= 3.0:
        return "Watch"
    return None


def _new_to_fno(supabase, today):
    """{symbol: first F&O day} for recent additions. Empty on any problem: it is only a label."""
    try:
        rows = supabase.from_("fno_universe_state").select("symbol,first_seen") \
            .gte("first_seen", (today - timedelta(days=NEW_FNO_DAYS)).isoformat()).limit(300).execute().data or []
        return {r["symbol"].upper(): str(r["first_seen"])[:10] for r in rows} if len(rows) <= 40 else {}
    except Exception as e:
        print(f"[OIBuildup] new-to-F&O lookup failed (labels left out): {e}")
        return {}


def classify(oi_pct, price_pct):
    MIN = 0.3
    if oi_pct > 0 and price_pct >= MIN:
        return "LONG_BUILDUP", "Long Buildup"
    if oi_pct > 0 and price_pct <= -MIN:
        return "SHORT_BUILDUP", "Short Buildup"
    if oi_pct < 0 and price_pct >= MIN:
        return "SHORT_COVERING", "Short Covering"
    if oi_pct < 0 and price_pct <= -MIN:
        return "LONG_UNWINDING", "Long Unwinding"
    return "NEUTRAL", "Neutral"


def oi_months(start, end):
    """Which two contract months are added together from `start` to `end`: one part, or two when an expiry falls in between.
    [{"to": last day, "months": "December + January"}]. Only for the note on the page: [] on any problem."""
    try:
        from utils.oi_math import is_real_expiry_day
        d, last = datetime.strptime(start, "%Y-%m-%d").date(), datetime.strptime(end, "%Y-%m-%d").date()

        def near_month(day):
            while not is_real_expiry_day(day):
                day += timedelta(days=1)
            return day
        parts = []
        while d <= last and len(parts) < 4:
            exp = near_month(d)
            nxt = (exp.replace(day=1) + timedelta(days=32)).replace(day=1)
            parts.append({"to": min(exp, last).isoformat(), "months": f"{exp:%B} + {nxt:%B}"})
            d = exp + timedelta(days=1)
        return parts
    except Exception as e:
        print(f"[OIBuildup] contract months for the note failed: {e}")
        return []


def _prev_month_series_start(today):
    """Get the series_start of the PREVIOUS monthly F&O series."""
    from api.positional_radar import get_monthly_expiry, get_series_start
    prev_month = today.month - 1
    prev_year = today.year
    if prev_month == 0:
        prev_month = 12
        prev_year -= 1
    prev_expiry = get_monthly_expiry(prev_year, prev_month)
    return get_series_start(prev_expiry)


def _get_net_delta_map(supabase):
    """
    PE OI minus CE OI at ATM±5 strikes, from the latest available options
    snapshot. Same pattern as positional_intelligence.py's stealth buildup
    net delta — tells you whether today's buildup is put-writing-heavy
    (support building below) or call-writing-heavy (resistance above),
    NOT averaged/summed across the week/month — a point-in-time reading,
    same as everywhere else this metric is shown.
    """
    net_delta_map: dict = {}
    try:
        import pytz
        ist = pytz.timezone("Asia/Kolkata")
        now_ist = datetime.now(ist)
        today_str = now_ist.date().isoformat()

        from utils.market_calendar import is_trading_day
        check = now_ist.date()
        if not is_trading_day(check):
            check -= timedelta(days=1)
            while not is_trading_day(check):
                check -= timedelta(days=1)
        last_trading_day = check.isoformat()

        cmp_res = supabase.from_("cmp_prices") \
            .select("symbol, cmp") \
            .gte("timestamp", f"{last_trading_day}T00:00:00+00:00") \
            .lte("timestamp", f"{last_trading_day}T23:59:59+00:00") \
            .order("timestamp", desc=True) \
            .limit(500).execute()
        cmp_map: dict = {}
        seen = set()
        for r in (cmp_res.data or []):
            if r["symbol"] not in seen:
                cmp_map[r["symbol"]] = float(r["cmp"])
                seen.add(r["symbol"])

        latest_snap = supabase.from_("oi_snapshots") \
            .select("timestamp") \
            .gte("timestamp", f"{last_trading_day}T03:45:00+00:00") \
            .lt("timestamp", f"{last_trading_day}T11:00:00+00:00") \
            .order("timestamp", desc=True) \
            .limit(1).execute()
        if not latest_snap.data:
            return net_delta_map
        latest_ts = latest_snap.data[0]["timestamp"]

        options_res = supabase.from_("oi_snapshots") \
            .select("symbol, option_type, strike, oi") \
            .eq("timestamp", latest_ts) \
            .in_("option_type", ["CE", "PE"]) \
            .limit(40000).execute()  # one capture is ~19,200 option rows

        sym_options: dict = {}
        for r in (options_res.data or []):
            sym_options.setdefault(r["symbol"], []).append(r)

        for sym, opts in sym_options.items():
            cmp_price = cmp_map.get(sym, 0)
            if cmp_price <= 0:
                continue
            strikes = sorted(set(float(r["strike"]) for r in opts if r.get("strike")))
            if not strikes:
                continue
            atm = min(strikes, key=lambda x: abs(x - cmp_price))
            atm_idx = strikes.index(atm)
            atm_range = strikes[max(0, atm_idx - 5): atm_idx + 6]
            pe_oi = sum(int(r.get("oi") or 0) for r in opts if float(r.get("strike") or 0) in atm_range and r["option_type"] == "PE")
            ce_oi = sum(int(r.get("oi") or 0) for r in opts if float(r.get("strike") or 0) in atm_range and r["option_type"] == "CE")
            net_delta_map[sym] = pe_oi - ce_oi
    except Exception as e:
        print(f"[OIBuildup] Net delta fetch failed (non-fatal): {e}")

    return net_delta_map


def get_oi_buildup_period(supabase, period: str = "weekly", only_symbol: str = None, sector: str = None,
                          stealth: bool = False, everything: bool = False) -> dict:
    # stealth: every stock with a stealth_tier, biggest OI first (Dec 30 2026)
    # everything: no top-30 cut; used by services/cumulative_check.py
    # Nov 30 2026: only_symbol = look up ONE stock (the page's search box). That stock is returned even when its
    # move is under the +/-2% cut-off or Neutral, and outside the top 30, so a member can check any stock.
    only_symbol = (only_symbol or "").strip().upper() or None
    days = PERIOD_DAYS.get(period, 5)
    today = datetime.now().date()

    # BUG FIX (Aug 29 2026): series_start was only looked up for
    # "monthly" -- but a plain 5-trading-day rolling window for
    # "weekly" can ALSO cross a series rollover whenever expiry falls
    # within the last 5 trading days (same artificial-huge-single-day-%
    # problem the monthly path was already protected against, just
    # rarer). Confirmed live: Aug's series expired inside the
    # 24-28 Aug weekly window, showing ~-50 to -60% "OI collapse" on
    # many stocks simultaneously that was really just the new
    # September contract's naturally-low starting OI being compared
    # against August's built-up OI, not genuine unwinding. Now looked
    # up for both periods; used below to trim (not just anchor) the
    # weekly window so it never straddles two different contracts.
    series_start = None
    try:
        from api.positional_radar import get_current_expiry, get_series_start
        expiry = get_current_expiry(today)
        series_start = get_series_start(expiry)
    except Exception as e:
        print(f"[OIBuildup] Series start lookup failed, falling back to rolling window: {e}")

    # Nov 21 2026: rollover week. In the last days before near-month expiry, near-month OI drains into the
    # next month, so a near-only cumulative OI change reads as huge unwinding / short covering on almost every
    # stock (seen live: 84% short covering, 1 short buildup). The honest measure then is the change in near +
    # next month OI together. Outside rollover week nothing changes.
    rollover = False
    try:
        from services.fut_oi_final import ROLLOVER_DAYS
        from api.positional_radar import get_current_expiry as _gce
        _exp = datetime.strptime(_gce(today), "%Y-%m-%d").date()
        rollover = 0 <= (_exp - today).days <= ROLLOVER_DAYS
    except Exception as e:
        print(f"[OIBuildup] Rollover check failed (non-fatal, near-month basis used): {e}")

    # Nov 22 2026: first days of a new series. Right after expiry the new series has too few trading days for
    # these views, so they would be blank for days. In that window the view bridges across the expiry using
    # near + next month combined (rollover-neutral), so fetch a normal look-back instead of series-start only.
    recent_series = False
    try:
        recent_series = bool(series_start) and 0 <= (today - datetime.strptime(series_start, "%Y-%m-%d").date()).days <= 10
    except Exception:
        recent_series = False
    any_bridge = False

    if period == "monthly" and series_start and not recent_series:
        lookback_start = series_start
    elif period == "monthly" and recent_series:
        lookback_start = (today - timedelta(days=32)).isoformat()  # ~21 trading days, stays under the row limit
    else:
        lookback_start = (today - timedelta(days=int(days * 4.4) + 7)).isoformat()

    try:
        rows_res = supabase.from_("daily_oi_summary") \
            .select("symbol, trade_date, fut_oi_chg_pct, fut_oi_chg_pct_next, price_chg_pct, fut_price_chg_pct, close_price, fut_vol, fut_oi_close, fut_oi_close_next") \
            .gte("trade_date", lookback_start) \
            .order("trade_date", desc=False) \
            .limit(10000).execute()
    except Exception as e:
        return {"error": str(e), "results": []}

    by_symbol: dict = {}
    for r in (rows_res.data or []):
        by_symbol.setdefault(r["symbol"], []).append(r)

    # Nov 30 2026: a stock with a split / bonus / demerger day inside the window cannot be compared across it
    # (contracts and price are rescaled), so it is left out of this view rather than shown with a fake move.
    try:
        from utils.corp_action import flagged_symbols_since
        ca_syms = flagged_symbols_since(supabase, lookback_start)
    except Exception:
        ca_syms = frozenset()

    prev_by_symbol: dict = {}
    if period == "monthly" and series_start:
        try:
            prev_start = _prev_month_series_start(today)
            prev_end = (datetime.strptime(series_start, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
            prev_res = supabase.from_("daily_oi_summary") \
                .select("symbol, trade_date, fut_vol") \
                .gte("trade_date", prev_start) \
                .lte("trade_date", prev_end) \
                .limit(10000).execute()
            for r in (prev_res.data or []):
                prev_by_symbol.setdefault(r["symbol"], []).append(r)
        except Exception as e:
            print(f"[OIBuildup] Previous series fetch failed (non-fatal, ratio will be omitted): {e}")

    net_delta_map = _get_net_delta_map(supabase)

    # Earliest trading day in this look-back. A stock whose first stored day is later than this AND falls
    # inside its own window has no real baseline (newly added to F&O, e.g. CUB / KARURVYSYA on 28 Oct).
    earliest_date = min((r["trade_date"] for r in (rows_res.data or [])), default=None)

    new_fno = _new_to_fno(supabase, today)
    results = []
    for sym, rows in by_symbol.items():
        if only_symbol and sym != only_symbol:
            continue
        if sym.upper() in ca_syms:
            continue
        rows_sorted = sorted(rows, key=lambda r: r["trade_date"])
        if series_start:
            same_series_rows = [r for r in rows_sorted if r["trade_date"] >= series_start]
        else:
            same_series_rows = rows_sorted
        if period == "monthly":
            window = same_series_rows
            min_days = 3
        else:
            # BUG FIX (Aug 29 2026): was rows_sorted[-days:] with no
            # series awareness -- trim to same-series rows first, THEN
            # take the last `days` of those. Right after a rollover this
            # naturally yields a shorter-than-5-day window (all from the
            # new series) instead of a 5-day window that silently spans
            # two different contracts.
            window = same_series_rows[-days:]
            # Nov 26 2026: in the first days of a new series, bridge across the expiry (near + next month together)
            # so the weekly view still covers 5 real sessions instead of only the days since the new series began.
            min_days = days if recent_series else 2
        bridged = False
        if len(window) < min_days:
            if not recent_series:
                continue
            window = rows_sorted[-(PERIOD_DAYS["monthly"] if period == "monthly" else days):]
            if len(window) < min_days:
                continue
            bridged = True
            any_bridge = True

        # Nov 26 2026: a stock newly added to F&O starts from a near-zero contract, so its cumulative OI change
        # (+3223% KARURVYSYA, +716% CUB) is growth from nothing, not a real buildup. Leave it out until it has a
        # baseline from before the window.
        if earliest_date and rows_sorted[0]["trade_date"] > earliest_date and rows_sorted[0]["trade_date"] >= window[0]["trade_date"]:
            continue

        # BUG FIX (Oct 18 2026): reverting the Oct 15 2026 change above.
        # fut_price_chg_pct is each day's FUT open->close move only, so
        # compounding it across the window silently drops every overnight
        # gap in that window -- worse than the single-day version of this
        # bug fixed the same day in api/positional_intelligence.py (see
        # that fix for the full writeup: a FUT contract that gaps down hard
        # and then sits flat intraday shows ~0% here even though the stock
        # really moved several %). Cash price_chg_pct is close-to-close, so
        # compounding it across consecutive days correctly reconstructs the
        # window's real cumulative move.
        oi_factor = 1.0
        price_factor = 1.0
        vol_total = 0
        for r in window:
            oi_pct = float(r.get("fut_oi_chg_pct") or 0)
            price_pct = float(r.get("price_chg_pct") or 0)
            oi_factor *= (1 + oi_pct / 100)
            price_factor *= (1 + price_pct / 100)
            vol_total += int(r.get("fut_vol") or 0)

        cumulative_oi_pct = round((oi_factor - 1) * 100, 2)
        cumulative_price_pct = round((price_factor - 1) * 100, 2)

        # Dec 4 2026: the compounding above trusts every day's stored % change. LODHA had one stored close ~12%
        # too high (27 Nov) with the next day's change not matching it, so the window showed +35% for a real ~+15%.
        # Inside one series the near-month contract is the same on both sides of every day, so each day's close
        # must match the previous day's close once that day's own % change is applied. If any day disagrees by
        # more than 8%, use the plain start-to-end change (last close vs the close implied before the first day),
        # which does not depend on the days in between.
        if not (rollover or bridged):
            try:
                _bad = False
                for _a, _b in zip(window, window[1:]):
                    _ca, _cb, _chg = float(_a["fut_oi_close"]), float(_b["fut_oi_close"]), float(_b["fut_oi_chg_pct"])
                    if _ca <= 0 or _cb <= 0 or _chg <= -100:
                        continue
                    if abs(_ca / (_cb / (1 + _chg / 100)) - 1) > 0.08:
                        _bad = True
                        break
                if _bad:
                    _c0, _chg0 = float(window[0]["fut_oi_close"]), float(window[0]["fut_oi_chg_pct"])
                    if _c0 > 0 and _chg0 > -100:
                        cumulative_oi_pct = round((float(window[-1]["fut_oi_close"]) / (_c0 / (1 + _chg0 / 100)) - 1) * 100, 2)
            except (TypeError, ValueError, ZeroDivisionError, KeyError):
                pass

        if rollover or bridged:
            # Change in TOTAL (near + next) closing OI: end of the window vs the day before it. When the window
            # starts on the first day of the series, the day before belongs to the expired contract, so that
            # first day's own close is the baseline and the price move is counted from the day after it.
            def _tot(row):
                n, x = row.get("fut_oi_close"), row.get("fut_oi_close_next")
                if n is None or x is None:
                    return None
                n, x = float(n), float(x)
                return n + x if n > 0 and x > 0 else None

            def _implied_prev(row):
                # yesterday's total OI as implied by today's own close and % changes
                try:
                    n, x = float(row["fut_oi_close"]), float(row["fut_oi_close_next"])
                    pn, px = float(row["fut_oi_chg_pct"]), float(row["fut_oi_chg_pct_next"])
                    if n <= 0 or x <= 0 or pn <= -100 or px <= -100:
                        return None
                    return n / (1 + pn / 100) + x / (1 + px / 100)
                except Exception:
                    return None

            first_idx = rows_sorted.index(window[0])
            if first_idx > 0 and (bridged or not series_start or rows_sorted[first_idx - 1]["trade_date"] >= series_start):
                base_row, calc_rows = rows_sorted[first_idx - 1], window
            else:
                base_row, calc_rows = window[0], window[1:]
            if not calc_rows:
                continue
            base_tot, end_tot = _tot(base_row), _tot(window[-1])
            if not end_tot:
                continue
            # Guard against a single bad stored close (IDEA 13 Nov held ~1.7B instead of ~6B, which showed a
            # fake +189%): if the baseline disagrees with what the next day's own % change implies by more
            # than 25%, trust the implied figure; if the last close disagrees with the day before it, skip.
            imp = _implied_prev(calc_rows[0])
            if imp and (not base_tot or abs(base_tot / imp - 1) > 0.25):
                base_tot = imp
            if not base_tot:
                continue
            if len(window) >= 2:
                prev_tot, last_imp = _tot(window[-2]), _implied_prev(window[-1])
                if prev_tot and last_imp and abs(prev_tot / last_imp - 1) > 0.25 and abs(end_tot / last_imp - 1) > 0.25:
                    continue
            if not rollover:
                try:
                    _li = rows_sorted.index(window[-1])
                    if _li > 0 and (not series_start or rows_sorted[_li - 1]["trade_date"] >= series_start):
                        _pc, _c, _chg = float(rows_sorted[_li - 1]["fut_oi_close"]), float(window[-1]["fut_oi_close"]), float(window[-1]["fut_oi_chg_pct"])
                        if _pc > 0 and abs((_c / _pc - 1) * 100 - _chg) > max(8.0, abs(_chg) * 0.5):
                            continue  # latest stored OI does not match its own % change: leave the symbol out rather than show a fake move
                except (TypeError, ValueError, KeyError):
                    pass
            cumulative_oi_pct = round((end_tot / base_tot - 1) * 100, 2)
            # Nov 30 2026: when the window crosses an expiry, near+next is a DIFFERENT pair of contracts before and
            # after it (the third month, ~25-40% of total OI, enters "next" only after expiry), so end/base over-states
            # the change (RELIANCE showed +38% for a real ~+16%). Chain each day's own total change instead, using
            # that day's implied previous total (same contracts on both sides), starting from the baseline day.
            try:
                _chain, _prev_tot = 1.0, base_tot
                _ok = True
                for _r in calc_rows:
                    _t, _ip = _tot(_r), _implied_prev(_r)
                    if not _t:
                        _ok = False
                        break
                    _den = _ip if _ip else _prev_tot
                    if not _den:
                        _ok = False
                        break
                    _chain *= _t / _den
                    _prev_tot = _t
                if _ok:
                    cumulative_oi_pct = round((_chain - 1) * 100, 2)
                # Dec 4 2026: the chain trusts every day's stored % change. If one day inside the window disagrees
                # with the stored closes (LODHA: 27 Nov close ~12% too high and the 30 Nov change did not match it,
                # which showed +35% for a real ~+15%), the bad day is carried into the total. Days right after an
                # expiry are skipped (a new contract pair enters then, so a gap there is normal). When any other
                # day disagrees by more than 8%, fall back to the plain start-to-end change in total OI, which does
                # not depend on the days in between.
                if _ok:
                    _inconsistent = False
                    for _r in calc_rows:
                        _i = rows_sorted.index(_r)
                        if _i == 0:
                            continue
                        _pr = rows_sorted[_i - 1]
                        if series_start and _pr["trade_date"] < series_start:
                            continue
                        _pt, _ip = _tot(_pr), _implied_prev(_r)
                        if _pt and _ip and abs(_pt / _ip - 1) > 0.08:
                            _inconsistent = True
                            break
                    if _inconsistent:
                        cumulative_oi_pct = round((end_tot / base_tot - 1) * 100, 2)
            except (TypeError, ValueError, ZeroDivisionError):
                pass
            price_factor = 1.0
            for r in calc_rows:
                price_factor *= (1 + float(r.get("price_chg_pct") or 0) / 100)
            cumulative_price_pct = round((price_factor - 1) * 100, 2)

        if abs(cumulative_oi_pct) < 2.0 and not only_symbol:
            continue

        sig_type, sig_label = classify(cumulative_oi_pct, cumulative_price_pct)
        tier = stealth_tier(cumulative_oi_pct, cumulative_price_pct)
        # OI well up with the price almost unchanged is "neutral" for the four labels, but it is exactly what Stealth looks for
        if sig_type == "NEUTRAL" and not only_symbol and not tier:
            continue

        actual_days = len(window)
        avg_vol = vol_total / actual_days if actual_days else 0

        prev_avg_vol = None
        if period == "monthly" and series_start:
            prev_rows = prev_by_symbol.get(sym, [])
            if prev_rows:
                prev_total = sum(int(r.get("fut_vol") or 0) for r in prev_rows)
                prev_avg_vol = prev_total / len(prev_rows) if prev_rows else None
        else:
            prev_window = rows_sorted[-(2 * days):-days] if len(rows_sorted) >= 2 * days else []
            if prev_window:
                prev_total = sum(int(r.get("fut_vol") or 0) for r in prev_window)
                prev_avg_vol = prev_total / len(prev_window)

        vol_ratio = round(avg_vol / prev_avg_vol, 2) if prev_avg_vol and prev_avg_vol > 0 else None

        # Dec 4 2026: short-term visibility. A monthly label is the NET of the whole window, so a stock can read
        # Long Buildup while its last few sessions went the other way (LODHA: +2% over the window, but price down
        # and OI up for the last 4 sessions). Report the last up-to-5 sessions separately. Only same-series rows
        # whose closes agree with each day's own % change are used, so one bad stored day never feeds the number.
        recent = None
        if period == "monthly" and not (rollover or bridged):
            try:
                tail = same_series_rows[-6:]
                k = 0
                for _i in range(len(tail) - 1, 0, -1):
                    _ca, _cb, _chg = float(tail[_i - 1]["fut_oi_close"]), float(tail[_i]["fut_oi_close"]), float(tail[_i]["fut_oi_chg_pct"])
                    if _ca <= 0 or _cb <= 0 or _chg <= -100 or abs(_ca / (_cb / (1 + _chg / 100)) - 1) > 0.08:
                        break
                    k += 1
                if k >= 3:
                    _seg = tail[-(k + 1):]
                    _oi = (float(_seg[-1]["fut_oi_close"]) / float(_seg[0]["fut_oi_close"]) - 1) * 100
                    _pf = 1.0
                    for _r in _seg[1:]:
                        _pf *= 1 + float(_r.get("price_chg_pct") or 0) / 100
                    _px = (_pf - 1) * 100
                    _pu = "up" if _px > 0.3 else "down" if _px < -0.3 else "flat"
                    _ou = "up" if _oi > 2 else "down" if _oi < -2 else "flat"
                    _sig = {("up", "up"): "LONG_BUILDUP", ("down", "up"): "SHORT_BUILDUP",
                            ("up", "down"): "SHORT_COVERING", ("down", "down"): "LONG_UNWINDING"}.get((_pu, _ou))
                    recent = {"sessions": k, "oi_pct": round(_oi, 2), "price_pct": round(_px, 2), "signal_type": _sig}
            except (TypeError, ValueError, ZeroDivisionError, KeyError):
                recent = None

        results.append({
            "recent": recent,
            "symbol": sym,
            "period": period,
            "trading_days": actual_days,
            "start_date": window[0]["trade_date"],
            "end_date": window[-1]["trade_date"],
            "cumulative_oi_pct": cumulative_oi_pct,
            "cumulative_price_pct": cumulative_price_pct,
            "close_price": float(window[-1].get("close_price") or 0),
            "avg_daily_fut_vol": round(avg_vol),
            "vol_ratio": vol_ratio,
            "net_delta": net_delta_map.get(sym),
            "signal_type": sig_type,
            "signal_label": sig_label,
            "stealth_tier": tier,
            "new_fno": new_fno.get(sym.upper()),
        })

    results.sort(key=lambda x: -abs(x["cumulative_oi_pct"]))

    # Dec 4 2026: every row carries its sector, and the page can ask for ONE sector. The sector filter
    # is applied before the top-30 cut, so a sector's stocks are never hidden behind other sectors' bigger moves.
    from services.sector_map import SYMBOL_SECTOR
    for r in results:
        r["sector"] = SYMBOL_SECTOR.get(r["symbol"])
    if sector and not only_symbol:
        results = [r for r in results if r.get("sector") == sector]
    stealth_total = sum(1 for r in results if r["stealth_tier"])
    if stealth and not only_symbol:
        results = [r for r in results if r["stealth_tier"]]  # before the top-30 cut, like the sector filter
    elif not only_symbol:
        results = [r for r in results if r["signal_type"] != "NEUTRAL"]

    # Days actually covered (the weekly view is shorter than 5 days right after a new series starts),
    # so the page header says what the numbers really span.
    shown_days = max((r["trading_days"] for r in results), default=days)

    return {
        "period": period,
        "trading_days": shown_days,
        "total": len(results),
        "rollover_week": rollover,
        "series_bridge": any_bridge,
        "oi_months": oi_months(results[0]["start_date"][:10], results[0]["end_date"][:10]) if any_bridge and results else [],
        "results": results if (only_symbol or sector or stealth or everything) else results[:30],
        "stealth": stealth,
        "stealth_total": stealth_total,
        "sector": sector,
        "searched_symbol": only_symbol,
        "corp_action_skipped": bool(only_symbol and only_symbol in ca_syms),
        # Nov 30 2026: when nothing matches the exact symbol, offer close matches ("APOLLO" -> APOLLOHOSP, APOLLOTYRE)
        "suggestions": ([] if (not only_symbol or results) else sorted(x for x in by_symbol if only_symbol in x)[:8]),
        "long_bias": sum(1 for r in results if r["signal_type"] == "LONG_BUILDUP"),
        "short_bias": sum(1 for r in results if r["signal_type"] == "SHORT_BUILDUP"),
    }
