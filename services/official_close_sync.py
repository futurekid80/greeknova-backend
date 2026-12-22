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

    failed = []

    def _w(j):
        try:
            sb.from_(j[0]).update(j[3]).eq("trade_date", j[1]).eq("symbol", j[2]).execute()
        except Exception as e:
            failed.append(f"{j[0]} {j[2]}: {e}")
    if not dry_run and jobs:
        with ThreadPoolExecutor(6) as ex:
            list(ex.map(_w, jobs))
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
    return {"date": trade_date, "compared": n, "summary_fixed": len(bad), "cpr_fixed": n_cpr, "signal_basis": basis, "signal_changes": flips,
            "largest": [f"{b[0]} {b[3]}% -> {b[4]}%" for b in big], "failed": failed[:5], "dry_run": dry_run}
