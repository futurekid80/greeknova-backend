"""Nov 30 2026: newly listed F&O stocks (ACUTAAS, APARINDS joined on 26 Nov) show huge futures / option OI
percentages because the contract is still building up from almost nothing. That is the listing ramp-up, not
quiet positioning, so the Stealth screens leave a stock out for its FIRST MONTH, then treat it like any other.

young_symbols() returns the symbols whose first day in daily_oi_summary is less than YOUNG_DAYS calendar days
ago. The table starts on 2026-05-12, far before the look-back window, so established stocks (including renamed
tickers like ICICILIFE) are never caught. Best-effort: on any error it returns an empty set, so nothing is ever
hidden by mistake."""
import time
from datetime import date, timedelta

YOUNG_DAYS = 30
_LOOKBACK_DAYS = 45
_TTL = 6 * 3600
_cache = {"t": 0.0, "v": frozenset()}


def young_symbols(supabase) -> frozenset:
    if time.time() - _cache["t"] < _TTL:
        return _cache["v"]
    try:
        today = date.today()
        start = (today - timedelta(days=_LOOKBACK_DAYS)).isoformat()
        first = {}
        offset = 0
        while True:
            rows = (supabase.from_("daily_oi_summary").select("symbol,trade_date")
                    .gte("trade_date", start).order("trade_date").order("symbol")
                    .range(offset, offset + 999).execute().data) or []
            for r in rows:
                d = str(r["trade_date"])[:10]
                if r["symbol"] not in first or d < first[r["symbol"]]:
                    first[r["symbol"]] = d
            if len(rows) < 1000 or offset > 30000:
                break
            offset += 1000
        cutoff = (today - timedelta(days=YOUNG_DAYS)).isoformat()
        young = frozenset(s for s, d in first.items() if d > cutoff)
        _cache["t"], _cache["v"] = time.time(), young
        return young
    except Exception as e:
        print(f"[new_listing] lookup failed, hiding nothing: {e}")
        return frozenset()
