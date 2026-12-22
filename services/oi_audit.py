"""Dec 22 2026: stored closing futures OI and % change for one day against NSE's final F&O file. Read-only."""
from datetime import date as _date


def audit_oi(sb, day: str) -> dict:
    from services.fut_history_backfill import _fo_rows, _f, _oi_pct
    fo = _fo_rows(_date.fromisoformat(day), include_index=True)
    if not fo:
        return {"date": day, "error": "no NSE file"}
    try:
        from utils.corp_action import flagged_days
        ca = flagged_days(sb)
    except Exception:
        ca = frozenset()
    rows = sb.from_("daily_oi_summary").select("symbol,fut_oi_close,fut_oi_chg_pct,fut_oi_close_next,fut_oi_chg_pct_next") \
        .eq("trade_date", day).range(0, 999).execute().data or []
    n = null = oi_off = pct_off = nx_off = 0
    ex = []
    for r in rows:
        f = fo.get(r["symbol"].upper()) or []
        if not f or (r["symbol"].upper(), day) in ca:
            continue
        n += 1
        if r.get("fut_oi_close") is None or r.get("fut_oi_chg_pct") is None:
            null += 1
            continue
        a, b = _f(f[0].get("OpnIntrst")), _oi_pct(f[0])
        if a and abs(float(r["fut_oi_close"]) - a) / a > 0.005:
            oi_off += 1
        if b is not None and abs(float(r["fut_oi_chg_pct"]) - b) > 0.25:
            pct_off += 1
            ex.append((abs(float(r["fut_oi_chg_pct"]) - b), f"{r['symbol']} {r['fut_oi_chg_pct']}% (NSE {b}%)"))
        if len(f) > 1:
            bn = _f(f[1].get("OpnIntrst"))
            if bn and (r.get("fut_oi_close_next") is None or abs(float(r["fut_oi_close_next"]) - bn) / bn > 0.005):
                nx_off += 1
    ex.sort(reverse=True)
    return {"date": day, "rows": len(rows), "compared": n, "missing": null, "oi_off": oi_off, "pct_off": pct_off,
            "next_off": nx_off, "largest": [e[1] for e in ex[:3]]}
