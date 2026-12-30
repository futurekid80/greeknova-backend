"""Bring the daily summary and the next day's CPR in line with NSE's official figures, for EVERY stock.

Why: the 16:45 IST jobs read the last 5-minute price (about 15:36). That is not NSE's official close, which is set in
the closing session. Dec 19 2026 this corrected only gaps above 0.5%, which was wrong: small misses on two days add up
in the day's % change (KOTAKBANK 22 Dec: -1.00% shown, -1.48% official) and moved stocks across tier limits.

Dec 22 2026 rules:
- close AND % change both come from NSE's own cash file for that day (CLOSE_PRICE against PREV_CLOSE). We never use
  our own previous day for the % change: it can be an uncorrected price, or a price history adjusted for a dividend
  (GAIL 22 Dec). No threshold: any difference is corrected.
- fut_signal is worked out again for a corrected stock, with the same OI basis the daily job uses.
- the next day's CPR row is rebuilt from the official high / low / close.
- corporate-action days (corporate_action_days) are left as they were set by hand. Indices are not in the file.
Safe to run any number of times. Runs 19:30 / 21:30 after bars_final and again just before the evening and morning
data checks, because a summary rebuilt after a restart would bring the 15:36 price back."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from api.cpr import compute_cpr, get_cpr_label, get_cpr_trend


def _rows(sb, table, cols, **eq):
    q = sb.from_(table).select(cols)
    for k, v in eq.items():
        q = q.eq(k, v)
    return q.range(0, 999).execute().data or []


# NSE's previous close for these days belongs to a special session we hold no row for (Muhurat, Sun 8 Nov 2026). Using it
# would drop that session's move out of the weekly and monthly totals, so the stored Friday-to-Monday change stays.
KEEP_AS_STORED = {"2026-11-09"}


def _signal_bases(row, prev_row):
    """The three OI figures a day's buildup label has been judged on over time: near month, near + next, real totals."""
    from utils.oi_math import combined_oi_pct, totals_change_pct
    near = row.get("fut_oi_chg_pct")
    return {"near": near,
            "combined": combined_oi_pct(row.get("fut_oi_close"), near, row.get("fut_oi_close_next"), row.get("fut_oi_chg_pct_next")),
            "totals": totals_change_pct(row, prev_row or {})}


def _day_basis(cur, old, prices, signal):
    """Which basis that day's stored labels were made with (rollover weeks differ). None if no basis explains them."""
    hit, n = {"near": 0, "combined": 0, "totals": 0}, 0
    for sym, r in cur.items():
        p = prices.get(sym)
        if r.get("fut_signal") is None or p is None or r.get("fut_oi_chg_pct") is None:
            continue
        n += 1
        for k, v in _signal_bases(r, old.get(sym)).items():
            if v is not None and signal(float(v), float(p)) == r["fut_signal"]:
                hit[k] += 1
    if not n:
        return None
    best = max(hit, key=hit.get)
    return best if hit[best] >= 0.8 * n else None


def official_change(x):
    return round((x["CLOSE_PRICE"] - x["PREV_CLOSE"]) / x["PREV_CLOSE"] * 100, 2)


def compare_with_nse(sb, trade_date, nse=None):
    """Read-only: [(symbol, stored close, official close, stored %, official %)] for every stock that differs."""
    from services.bars_check import _nse_cash
    from utils.corp_action import flagged_days
    if trade_date in KEEP_AS_STORED:
        return [], 0
    nse = nse or _nse_cash(date.fromisoformat(trade_date))
    if not nse:
        return None, 0
    ca = flagged_days(sb)
    bad, n = [], 0
    for r in _rows(sb, "daily_oi_summary", "symbol,close_price,price_chg_pct", trade_date=trade_date):
        x = nse.get(r["symbol"].upper())
        if not x or not x.get("PREV_CLOSE") or (r["symbol"].upper(), trade_date) in ca:
            continue
        n += 1
        c, p, op = r.get("close_price"), r.get("price_chg_pct"), official_change(x)
        if c is None or p is None or abs(float(c) - x["CLOSE_PRICE"]) > 0.011 or abs(float(p) - op) > 0.011:
            bad.append((r["symbol"], c, x["CLOSE_PRICE"], p, op))
    return bad, n


INDEX_KEYS = {"NIFTY": "NSE:NIFTY 50", "BANKNIFTY": "NSE:NIFTY BANK", "FINNIFTY": "NSE:NIFTY FIN SERVICE",
              "MIDCPNIFTY": "NSE:NIFTY MID SELECT", "SENSEX": "BSE:SENSEX"}


def official_index_prices(sb, trade_date, quotes, now):
    """{index: (high, low, close, previous close)} for today after the closing auction, or for the last trading day before the open.

    Zerodha's quote carries both: last_price is the final value once the auction is over, ohlc.close is the previous day's. The
    daily candle is no use the same evening: on 30 Dec 2026 it still said 25149.35 at 19:40 while Nifty had closed at 25078.65."""
    from utils.market_calendar import get_prev_trading_day
    day, today = date.fromisoformat(trade_date), now.date()
    bars = {}
    for r in sb.from_("spot_daily_bars").select("symbol,trade_date,high,low,close").in_("symbol", list(INDEX_KEYS)) \
            .gte("trade_date", (day - timedelta(days=12)).isoformat()).lte("trade_date", trade_date).limit(200).execute().data or []:
        bars.setdefault(r["symbol"], {})[str(r["trade_date"])[:10]] = r
    out = {}
    for sym, key in INDEX_KEYS.items():
        q = (quotes or {}).get(key) or {}
        o, last, ts = q.get("ohlc") or {}, float(q.get("last_price") or 0), str(q.get("timestamp") or "")[:10]
        if day == today and (now.hour, now.minute) >= (16, 15):
            h, l, p = (float(o.get(k) or 0) for k in ("high", "low", "close"))
            c = last
            if ts != trade_date:
                continue
        elif day == get_prev_trading_day(today) and (now.hour, now.minute) < (9, 15):
            b = bars.get(sym, {}).get(trade_date)
            before = [d for d in sorted(bars.get(sym, {})) if d < trade_date]
            if not b or not before:
                continue
            # Before the open the quote may still be yesterday's (final value = last_price) or already today's (= ohlc.close)
            c = last if ts == trade_date else float(o.get("close") or 0) if ts == today.isoformat() else 0
            p = float(bars[sym][before[-1]]["close"])
            h, l = max(float(b["high"]), c), min(float(b["low"]), c)
        else:
            continue
        # Never trade a slightly old price for a wrong one
        if min(h, l, c, p) <= 0 or not (l - 0.011 <= c <= h + 0.011) or abs(c / p - 1) > 0.15 or h / l > 1.2:
            continue
        out[sym] = (h, l, c, p)
    return out


def sync_index_close(sb, trade_date, basis=None, dry_run=False, quotes=None, now=None):
    """Indices are not in NSE's cash file, so until Dec 30 2026 nothing corrected them: the summary and the next day's CPR kept the
    15:37 price (Nifty 25148 against 25078.65 on 30 Dec). Same three places as for stocks, plus the daily bar."""
    from datetime import datetime
    import pytz
    from services.fut_history_backfill import _signal
    from utils.market_calendar import is_trading_day
    now = now or datetime.now(pytz.timezone("Asia/Kolkata"))
    if quotes is None:
        from services.kite_auth import get_kite_client
        quotes = get_kite_client().quote(list(INDEX_KEYS.values()))
    px = official_index_prices(sb, trade_date, quotes, now)
    if not px:
        return {"checked": 0}
    d, one = date.fromisoformat(trade_date), timedelta(days=1)
    nxt, prev = d + one, d - one
    while not is_trading_day(nxt):
        nxt += one
    while not is_trading_day(prev):
        prev -= one
    cols = "symbol,close_price,price_chg_pct,fut_signal,fut_oi_chg_pct,fut_oi_chg_pct_next,fut_oi_close,fut_oi_close_next"
    cur = {r["symbol"]: r for r in _rows(sb, "daily_oi_summary", cols, trade_date=trade_date) if r["symbol"] in px}
    old = {r["symbol"]: r for r in _rows(sb, "daily_oi_summary", cols, trade_date=prev.isoformat()) if r["symbol"] in px}
    cpr = {r["symbol"]: r for r in _rows(sb, "cpr_levels", "symbol,prev_high,prev_low,prev_close,prev_tc,prev_bc", trade_date=nxt.isoformat()) if r["symbol"] in px}
    bars = {r["symbol"]: r for r in _rows(sb, "spot_daily_bars", "symbol,high,low,close", trade_date=trade_date) if r["symbol"] in px}
    changed, failed = [], []

    def write(table, day, sym, upd):
        changed.append(f"{sym} {table}")
        if not dry_run:
            try:
                sb.from_(table).update(upd).eq("trade_date", day).eq("symbol", sym).execute()
            except Exception as e:
                failed.append(f"{table} {sym}: {e}")

    def same(row, want):
        return all(row.get(k) is not None and abs(float(row[k]) - v) <= 0.011 for k, v in want.items())
    for sym, (h, l, c, p) in px.items():
        pct = round((c - p) / p * 100, 2)
        row = cur.get(sym)
        if row and not same(row, {"close_price": c, "price_chg_pct": pct}):
            upd = {"close_price": c, "price_chg_pct": pct}
            # Sensex expires on another day than the NSE contracts, so its label always goes by near + next month together
            oi = _signal_bases(row, old.get(sym)).get("combined" if sym == "SENSEX" else basis or "near")
            if row.get("fut_signal") is not None and oi is not None:
                upd["fut_signal"] = _signal(float(oi), pct)
            write("daily_oi_summary", trade_date, sym, upd)
        if sym in bars and not same(bars[sym], {"high": h, "low": l, "close": c}):
            write("spot_daily_bars", trade_date, sym, {"high": h, "low": l, "close": c})
        k = cpr.get(sym)
        if k and not same(k, {"prev_high": h, "prev_low": l, "prev_close": c}):
            n = compute_cpr(h, l, c)
            lab = get_cpr_label(n["width_pct"])
            write("cpr_levels", nxt.isoformat(), sym, {
                "prev_high": h, "prev_low": l, "prev_close": c, "pivot": n["pivot"], "tc": n["tc"], "bc": n["bc"],
                "width_pts": n["width_pts"], "width_pct": n["width_pct"], "width_label": lab["label"], "width_color": lab["color"],
                "width_emoji": lab["emoji"], "width_priority": lab["priority"],
                "cpr_trend": get_cpr_trend(n["tc"], n["bc"], k.get("prev_tc"), k.get("prev_bc"))})
    return {"checked": len(px), "changed": changed, "failed": failed, "dry_run": dry_run}


def sync_official_close(sb, trade_date, dry_run=False):
    from services.bars_check import _nse_cash
    from services.fut_history_backfill import _signal
    from utils.market_calendar import is_trading_day
    d = date.fromisoformat(trade_date)
    nse = _nse_cash(d)
    if not nse:
        return {"date": trade_date, "error": "NSE cash file not available"}
    prev = d - timedelta(days=1)
    while not is_trading_day(prev):
        prev -= timedelta(days=1)
    nxt = d + timedelta(days=1)
    while not is_trading_day(nxt):
        nxt += timedelta(days=1)
    bad, n = compare_with_nse(sb, trade_date, nse)
    cols = "symbol,fut_signal,fut_oi_chg_pct,fut_oi_chg_pct_next,fut_oi_close,fut_oi_close_next"
    cur = {r["symbol"]: r for r in _rows(sb, "daily_oi_summary", cols, trade_date=trade_date)}
    old = {r["symbol"]: r for r in _rows(sb, "daily_oi_summary", cols, trade_date=prev.isoformat())}

    stored_pct = {r["symbol"]: r.get("price_chg_pct") for r in _rows(sb, "daily_oi_summary", "symbol,price_chg_pct", trade_date=trade_date)}
    basis = _day_basis(cur, old, stored_pct, _signal)

    jobs, flips = [], []
    for sym, c, oc, p, op in bad:
        r = cur[sym]
        upd = {"close_price": oc, "price_chg_pct": op}
        oi = _signal_bases(r, old.get(sym)).get(basis) if basis else None
        if r.get("fut_signal") is not None and oi is not None:
            sig = _signal(float(oi), op)
            if sig != r["fut_signal"]:
                upd["fut_signal"] = sig
                flips.append(f"{sym} {p}->{op} {r['fut_signal']}->{sig}")
        jobs.append(("daily_oi_summary", trade_date, sym, upd))

    from utils.market_calendar import today_ist
    n_cpr = 0
    # CPR only for a day still ahead (or today). Past CPR rows also carry their own day's outcome, so they are left alone.
    for c in [] if nxt < today_ist() else _rows(sb, "cpr_levels", "symbol,is_index,prev_high,prev_low,prev_close,prev_tc,prev_bc", trade_date=nxt.isoformat()):
        x = nse.get(c["symbol"].upper())
        if not x or c.get("is_index"):
            continue
        h, l, cl = x["HIGH_PRICE"], x["LOW_PRICE"], x["CLOSE_PRICE"]
        if all(c.get(k) is not None and abs(float(c[k]) - v) <= 0.011 for k, v in (("prev_high", h), ("prev_low", l), ("prev_close", cl))):
            continue
        cp = compute_cpr(h, l, cl)
        lab = get_cpr_label(cp["width_pct"])
        n_cpr += 1
        jobs.append(("cpr_levels", nxt.isoformat(), c["symbol"], {
            "prev_high": h, "prev_low": l, "prev_close": cl, "pivot": cp["pivot"], "tc": cp["tc"], "bc": cp["bc"],
            "width_pts": cp["width_pts"], "width_pct": cp["width_pct"], "width_label": lab["label"],
            "width_color": lab["color"], "width_emoji": lab["emoji"], "width_priority": lab["priority"],
            "cpr_trend": get_cpr_trend(cp["tc"], cp["bc"], c.get("prev_tc"), c.get("prev_bc"))}))

    # Indices first, so the screens rebuilt further down already carry them
    try:
        idx = sync_index_close(sb, trade_date, basis, dry_run)
    except Exception as e:
        idx = {"error": str(e)[:200]}

    # Weekly and monthly levels: built from the daily bars, which are final by now (indices were corrected just above)
    period = None
    if not dry_run and nxt >= today_ist():
        try:
            from api.cpr import compute_and_store_weekly_monthly_cpr
            period = compute_and_store_weekly_monthly_cpr(nxt.isoformat())
        except Exception as e:
            period = {"error": str(e)[:200]}

    failed = []

    def _w(j):
        try:
            sb.from_(j[0]).update(j[3]).eq("trade_date", j[1]).eq("symbol", j[2]).execute()
        except Exception as e:
            failed.append(f"{j[0]} {j[2]}: {e}")
    if not dry_run and jobs:
        with ThreadPoolExecutor(6) as ex:
            list(ex.map(_w, jobs))
        from utils.final_price import clear_final_price_cache
        clear_final_price_cache()
        try:
            if d == today_ist():
                from services.fut_oi_final import refresh_eod_caches
                refresh_eod_caches(sb)
            else:  # an earlier day (morning run, manual repair): only drop the computed screens, never rebuild today's
                from api.positional_intelligence import clear_positional_intelligence_cache
                from api.positional_radar import clear_radar_cache
                clear_positional_intelligence_cache()
                clear_radar_cache()
        except Exception as e:
            print(f"[official_close_sync] cache refresh failed (non-fatal): {e}")
    big = sorted(bad, key=lambda b: -abs(float(b[3] or 0) - b[4]))[:8]
    return {"date": trade_date, "compared": n, "summary_fixed": len(bad), "cpr_fixed": n_cpr, "indices": idx, "weekly_monthly_cpr": period, "signal_basis": basis, "signal_changes": flips,
            "largest": [f"{b[0]} {b[3]}% -> {b[4]}%" for b in big], "failed": failed[:5], "dry_run": dry_run}
