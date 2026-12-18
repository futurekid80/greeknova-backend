"""Dec 19 2026: bring the daily OI summary and the next day's CPR levels in line with NSE's official close.

Why: the 16:45 IST jobs (daily_oi_summary, daily CPR) read the last 5-minute price we captured (about 15:36). On days
with a big closing-auction move that price is not NSE's official close (18 Dec: 109 stocks, up to 2.8% apart, e.g.
SHRIRAMFIN 865 vs official 889). spot_daily_bars is replaced with NSE's own end-of-day file at 19:30 IST (bars_final),
so once that has run we fix the two derived tables for the stocks that are clearly off.

Only non-index stocks whose summary close differs from the official close by more than 0.5% are touched; everything
else is left exactly as it is. The CPR row is rebuilt from the official high/low/close with the same formulas as
api/cpr.py. Safe to run twice (a second run finds nothing to change)."""
from api.cpr import compute_cpr, get_cpr_label, get_cpr_trend

THRESHOLD_PCT = 0.5


def _rows(sb, table, cols, **eq):
    q = sb.from_(table).select(cols)
    for k, v in eq.items():
        q = q.eq(k, v)
    return q.range(0, 999).execute().data or []


def sync_official_close(sb, trade_date, dry_run=False):
    from utils.market_calendar import is_trading_day
    from datetime import date, timedelta
    d = date.fromisoformat(trade_date)
    prev = d - timedelta(days=1)
    while not is_trading_day(prev):
        prev -= timedelta(days=1)
    nxt = d + timedelta(days=1)
    while not is_trading_day(nxt):
        nxt += timedelta(days=1)

    bars = {r["symbol"]: r for r in _rows(sb, "spot_daily_bars", "symbol,high,low,close", trade_date=trade_date)}
    summ = {r["symbol"]: r for r in _rows(sb, "daily_oi_summary", "symbol,close_price", trade_date=trade_date)}
    prev_summ = {r["symbol"]: r.get("close_price") for r in _rows(sb, "daily_oi_summary", "symbol,close_price", trade_date=prev.isoformat())}
    cpr_next = {r["symbol"]: r for r in _rows(sb, "cpr_levels", "symbol,is_index,prev_tc,prev_bc", trade_date=nxt.isoformat())}

    todo = []
    for sym, s in summ.items():
        b = bars.get(sym)
        c = cpr_next.get(sym)
        if not b or not s.get("close_price") or not b.get("close"):
            continue
        if c and c.get("is_index"):
            continue
        if sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"):
            continue
        if abs(float(b["close"]) - float(s["close_price"])) / float(s["close_price"]) * 100 > THRESHOLD_PCT:
            todo.append(sym)

    done_summary = done_cpr = 0
    for sym in todo:
        b = bars[sym]
        close, high, low = float(b["close"]), float(b["high"]), float(b["low"])
        if not dry_run:
            upd = {"close_price": close}
            pc = prev_summ.get(sym)
            if pc and float(pc) > 0:
                upd["price_chg_pct"] = round((close - float(pc)) / float(pc) * 100, 2)
            sb.from_("daily_oi_summary").update(upd).eq("trade_date", trade_date).eq("symbol", sym).execute()
        done_summary += 1
        c = cpr_next.get(sym)
        if c and high and low:
            cp = compute_cpr(high, low, close)
            lab = get_cpr_label(cp["width_pct"])
            trend = get_cpr_trend(cp["tc"], cp["bc"], c.get("prev_tc"), c.get("prev_bc"))
            if not dry_run:
                sb.from_("cpr_levels").update({
                    "prev_high": high, "prev_low": low, "prev_close": close,
                    "pivot": cp["pivot"], "tc": cp["tc"], "bc": cp["bc"],
                    "width_pts": cp["width_pts"], "width_pct": cp["width_pct"],
                    "width_label": lab["label"], "width_color": lab["color"], "width_emoji": lab["emoji"],
                    "width_priority": lab["priority"], "cpr_trend": trend,
                }).eq("trade_date", nxt.isoformat()).eq("symbol", sym).execute()
            done_cpr += 1
    return {"date": trade_date, "off_stocks": len(todo), "summary_fixed": done_summary, "cpr_fixed": done_cpr, "dry_run": dry_run}
