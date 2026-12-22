"""Dec 23 2026: add daily_oi_summary rows that are MISSING for a past day, from NSE's end-of-day files.

Only ever inserts: a row we already hold is never changed (on conflict: do nothing). Options totals stay 0, as on every
backfilled row (no screen reads them for a past day). dry=True (default) writes nothing and returns the rows.
symbols empty = every stock that has a row on the trading day just before `day` but not on `day`.
The buildup label uses the same basis as the daily job: near month normally; near + next combined in the last 6 days
before expiry; the real change in total OI on the expiry day."""
from datetime import date, datetime

from services.fut_history_backfill import _build, _cash_rows, _fo_rows, _signal
from services.fut_oi_final import ROLLOVER_DAYS
from services.official_close_sync import KEEP_AS_STORED
from utils.oi_math import combined_oi_pct, totals_change_pct


def _day(sb, d, cols):
    return {r["symbol"]: r for r in sb.from_("daily_oi_summary").select(cols).eq("trade_date", d).range(0, 999).execute().data or []}


def fill_missing_day(sb, day: str, symbols=None, dry=True) -> dict:
    from utils.market_calendar import get_prev_trading_day, is_trading_day
    d = date.fromisoformat(day)
    if not is_trading_day(d) or d >= (datetime.utcnow().date()):
        return {"date": day, "error": "not a past trading day"}
    have = _day(sb, day, "symbol")
    prev = _day(sb, get_prev_trading_day(d).isoformat(), "symbol,close_price,fut_oi_close,fut_oi_close_next")
    want = sorted({s.upper() for s in symbols} if symbols else set(prev))
    want = [s for s in want if s not in have]
    fo, cash = _fo_rows(d), _cash_rows(d)
    if not fo or not cash:
        return {"date": day, "error": "NSE files not available"}
    exp = min(datetime.strptime(v[0]["XpryDt"][:10], "%Y-%m-%d").date() for v in fo.values() if v)
    basis = "totals" if d == exp else ("combined" if (exp - d).days <= ROLLOVER_DAYS else "near")
    rows, skipped = [], []
    for s in want:
        r = _build(s, fo, cash)
        if r is None:
            skipped.append(s)  # an index, or not in F&O that day
            continue
        if day in KEEP_AS_STORED:
            pc = (prev.get(s) or {}).get("close_price")
            r["price_chg_pct"] = round((r["close_price"] / float(pc) - 1) * 100, 2) if pc else r["price_chg_pct"]
        near = r["fut_oi_chg_pct"]
        comb = combined_oi_pct(r["fut_oi_close"], near, r["fut_oi_close_next"], r["fut_oi_chg_pct_next"])
        oi = near
        if basis != "near":
            oi = comb if comb is not None else near
        if basis == "totals":
            t = totals_change_pct(r, prev.get(s) or {})
            oi = t if t is not None else oi
        r["fut_signal"] = _signal(oi, r["price_chg_pct"])
        r["trade_date"] = day
        rows.append(r)
    added = 0
    if not dry and rows:
        for i in range(0, len(rows), 100):
            res = sb.from_("daily_oi_summary").upsert(rows[i:i + 100], on_conflict="trade_date,symbol", ignore_duplicates=True).execute()
            added += len(res.data or [])
    return {"date": day, "dry": dry, "basis": basis, "missing": len(want), "ready": len(rows), "added": added, "skipped": skipped,
            "odd": [f"{r['symbol']} px {r['price_chg_pct']}% oi {r['fut_oi_chg_pct']}%" for r in rows
                    if r["price_chg_pct"] is None or abs(r["price_chg_pct"]) > 12 or abs(r["fut_oi_chg_pct"]) > 60],
            "sample": rows[:3]}
