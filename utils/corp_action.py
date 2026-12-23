"""Nov 30 2026: corporate-action days (split / bonus / demerger).

On the day the exchange adjusts a stock's price for a corporate action, our stored previous close is not adjusted,
so the price change shows e.g. -47% (TECHM 30 Nov) while futures OI jumps with it (contracts rescaled). Neither move is
real positioning, and they spoil signals and the Weekly/Monthly totals.

The table public.corporate_action_days (symbol, trade_date, note) is the single source of truth. Days are added by hand
after checking (the nightly job only LOGS candidates). Everything that reads these numbers leaves flagged days out.
Best-effort: on any error it returns an empty set, so nothing is hidden by mistake."""
import time

_TTL = 600
_cache = {"t": 0.0, "v": frozenset()}


def flagged_days(supabase) -> frozenset:
    """Set of (SYMBOL, 'YYYY-MM-DD')."""
    if time.time() - _cache["t"] < _TTL:
        return _cache["v"]
    try:
        rows = supabase.from_("corporate_action_days").select("symbol,trade_date").limit(5000).execute().data or []
        v = frozenset((r["symbol"].upper(), str(r["trade_date"])[:10]) for r in rows)
        _cache["t"], _cache["v"] = time.time(), v
        return v
    except Exception as e:
        print(f"[corp_action] lookup failed, hiding nothing: {e}")
        return frozenset()


def flagged_symbols_since(supabase, start_date: str) -> frozenset:
    return frozenset(s for (s, d) in flagged_days(supabase) if d >= start_date)


def split_factors(supabase) -> dict:
    """{SYMBOL: [('YYYY-MM-DD', factor)]} for splits / bonuses with a known factor (1 old share = `factor` new ones).
    Prices from BEFORE that day must be divided by the factor to compare with prices from that day on."""
    try:
        rows = supabase.from_("corporate_action_days").select("symbol,trade_date,price_factor").limit(5000).execute().data or []
        out = {}
        for r in rows:
            if r.get("price_factor") and float(r["price_factor"]) > 0:
                out.setdefault(r["symbol"].upper(), []).append((str(r["trade_date"])[:10], float(r["price_factor"])))
        return out
    except Exception as e:
        print(f"[corp_action] factor lookup failed, prices left as they are: {e}")
        return {}


def split_adjust(price: float, day: str, factors) -> float:
    for d, f in factors or ():
        if day < d:
            price = price / f
    return price


def looks_like_corp_action(price_chg, oi_chg) -> bool:
    """Candidate test, used for LOGGING only: a huge price move whose size is mirrored by an opposite OI move
    (price factor x OI factor close to 1). Real crashes can also match, so a person confirms before flagging."""
    try:
        if price_chg is None or oi_chg is None or abs(float(price_chg)) < 15:
            return False
        return abs((1 + float(price_chg) / 100) * (1 + float(oi_chg) / 100) - 1) <= 0.15
    except Exception:
        return False
