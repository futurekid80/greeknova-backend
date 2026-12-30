"""Dec 30 2026: one-time recalculation of strike_iv_daily, the history behind the VRP page's "IV %ile".

It was saved with spot in place of the level the options are priced on (see utils/option_level.py), so calls were stored too high
and puts too low. Every row is worked out again from that day's own closing prices. Only `iv` changes; a copy of
the table was taken first (strike_iv_daily_bak_20261230). Runs once, market closed only; job_status 'strike_iv_rebuild' = DONE."""
from datetime import date, datetime, timezone

JOB = "strike_iv_rebuild"


def _status(sb):
    r = sb.from_("job_status").select("detail").eq("job_name", JOB).limit(1).execute().data or []
    return (r[0].get("detail") or "") if r else ""


def _pages(q, size=1000):
    out, i = [], 0
    while True:
        rows = q(i, i + size - 1).execute().data or []
        out += rows
        if len(rows) < size:
            return out
        i += size


def rebuild_day(sb, day, symbol, stored):
    """(rows to write, rows that could not be worked out) for one day and index."""
    from services.black_scholes import implied_vol76
    from services.gamma_exposure import RISK_FREE_RATE
    from utils.option_level import option_level, years_left
    chain, ts = [], None
    for table in ("oi_snapshots", "oi_snapshots_archive"):  # full days older than about two weeks are moved to the archive
        last = sb.from_(table).select("timestamp").eq("symbol", symbol).gte("timestamp", f"{day}T09:45:00+00:00")\
            .lte("timestamp", f"{day}T10:08:30+00:00").order("timestamp", desc=True).limit(1).execute().data or []
        if last:
            ts = last[0]["timestamp"]
            chain = _pages(lambda a, b: sb.from_(table).select("id,strike,option_type,expiry,last_price").eq("symbol", symbol)
                           .eq("timestamp", ts).order("id").range(a, b))
        if any(c.get("option_type") == "CE" for c in chain):
            break
    if not chain:
        return [], len(stored)
    write, missed, by_exp = [], 0, {}
    for r in stored:
        by_exp.setdefault(str(r["expiry"])[:10], []).append(r)
    for exp, rows in by_exp.items():
        if exp <= day:
            continue  # last minutes of that contract; the page skips these rows
        leg = [c for c in chain if str(c.get("expiry"))[:10] == exp]
        T = years_left(ts, date.fromisoformat(exp))
        F, src = option_level(leg, T, RISK_FREE_RATE, None)
        px = {(float(c["strike"]), c["option_type"]): float(c["last_price"] or 0) for c in leg if c.get("strike") is not None}
        for r in rows:
            p = px.get((float(r["strike"]), r["option_type"]))
            iv = implied_vol76(p, F, float(r["strike"]), T, RISK_FREE_RATE, r["option_type"]) if p and F else None
            if iv is None:
                missed += 1
                continue
            write.append({"trade_date": day, "symbol": symbol, "expiry": exp, "strike": r["strike"], "option_type": r["option_type"],
                          "iv": round(iv * 100, 2), "pct_from_spot": r["pct_from_spot"]})
    return write, missed


def run(sb, dry_run=False):
    if _status(sb).startswith("DONE"):
        return {"skipped": "already done"}
    if not dry_run:
        try:
            if not sb.from_("strike_iv_daily_bak_20261230").select("id").limit(1).execute().data:
                return {"skipped": "backup table is empty"}
        except Exception as e:
            return {"skipped": f"no backup table ({str(e)[:80]})"}
    old = _pages(lambda a, b: sb.from_("strike_iv_daily").select("id,trade_date,symbol,expiry,strike,option_type,iv,pct_from_spot")
                 .lt("trade_date", "2026-12-31").order("id").range(a, b))
    groups = {}
    for r in old:
        groups.setdefault((str(r["trade_date"])[:10], r["symbol"]), []).append(r)
    done = missed = 0
    for (day, sym), rows in sorted(groups.items()):
        w, m = rebuild_day(sb, day, sym, rows)
        missed += m
        if w and not dry_run:
            for i in range(0, len(w), 500):
                sb.from_("strike_iv_daily").upsert(w[i:i + 500], on_conflict="trade_date,symbol,expiry,strike,option_type").execute()
        done += len(w)
    out = {"rows": len(old), "rewritten": done, "not_possible": missed}
    if not dry_run:
        sb.from_("job_status").upsert({"job_name": JOB, "last_run_at": datetime.now(timezone.utc).isoformat(), "status": "success",
                                       "detail": f"DONE {out}"}, on_conflict="job_name").execute()
    return out
