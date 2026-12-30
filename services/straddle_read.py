"""Dec 30 2026: the plain reading under the straddle chart - what the premium covers, how much room there is, why it changed today
(time, the index's own move, IV). Describes; never says enter or exit. Tested on 128 Nifty days (22 Jun - 29 Dec 2026): neither a
quiet first hour nor a richer premium picked better days for writers, so there is deliberately no signal here."""
import math
from datetime import date

from services.black_scholes import bs76_price
from utils.option_level import days_left, implied_level, years_left

RATE = 0.07
TOL = 0.03  # IV effect under 3% of the premium counts as "little changed"

# From about 10:30 am to the close, the at-the-money straddle of the nearest expiry. (days, % of days it fell, median change %,
# 1 day in 10 it rose by at least %). Only groups with 25+ days are listed.
USUAL_DAY = {
    ("NIFTY", False): (101, 72, -4.9, 12), ("NIFTY", True): (27, 52, -8.0, 85),
    ("SENSEX", False): (42, 64, -4.0, 16),
}
USUAL_PERIOD = "Jun to Dec 2026"


def _straddle(F, K, T, iv):
    return bs76_price(F, K, T, RATE, iv, "CE") + bs76_price(F, K, T, RATE, iv, "PE")


def _iv(price, F, K, T):
    """The one IV at which both legs together cost `price`."""
    if price <= abs(F - K) * math.exp(-RATE * T):
        return None
    lo, hi = 0.005, 4.0
    if _straddle(F, K, T, hi) < price:
        return None
    for _ in range(60):
        mid = (lo + hi) / 2
        if _straddle(F, K, T, mid) > price:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def build(symbol, strike, expiry, points, rows_by_ts, closes, cmp):
    """points: [{time, combined, ts}] oldest first; rows_by_ts: chain rows of every capture; closes: daily closes."""
    if not points or not cmp:
        return None
    exp = date.fromisoformat(str(expiry)[:10])
    p0, p1 = points[0], points[-1]
    T0 = years_left(p0["ts"], exp)
    F0 = implied_level(rows_by_ts.get(p0["ts"], []), T0, RATE)
    prem = p1["combined"]
    out = {"premium": prem, "premium_pct": round(prem / cmp * 100, 2), "upper": round(strike + prem, 1), "lower": round(strike - prem, 1),
           "days": None, "past_inside_pct": None, "past_avg_move": None, "past_windows": None, "expected_path": None, "why": None,
           "usual_day": None, "headline": []}

    # 1-2. What it covers, against past moves over the same number of trading days
    n = round(days_left(p1["ts"], exp))
    moves = [b / a - 1 for a, b in zip(closes, closes[n:])] if n >= 1 else []
    if len(moves) >= 60:
        up, dn = out["upper"] / cmp - 1, out["lower"] / cmp - 1
        out.update(days=n, past_windows=len(moves), past_inside_pct=round(100 * sum(dn <= m <= up for m in moves) / len(moves)),
                   past_avg_move=round(sum(abs(m) for m in moves) / len(moves) * cmp))
        ratio = prem / out["past_avg_move"] if out["past_avg_move"] else None
        if ratio:
            size = "more than" if ratio > 1.1 else "less than" if ratio < 0.9 else "about the same as"
            out["headline"].append(f"Premium of {prem:,.0f} points is {size} the average past {n}-day move ({out['past_avg_move']:,} points).")
    gap = cmp - strike
    if abs(gap) > prem:
        out["headline"].append(f"{symbol} is beyond the {'upper' if gap > 0 else 'lower'} breakeven.")
    elif abs(gap) > 0.35 * prem:
        out["headline"].append(f"{symbol} is {abs(gap):,.0f} points {'above' if gap > 0 else 'below'} this strike, still inside the breakevens.")
    else:
        out["headline"].append(f"{symbol} is close to this strike.")

    # 3-4. Expected price = opening IV, with time passing and the index moving as it really did. What is left over is IV.
    iv0 = _iv(p0["combined"], F0, strike, T0) if F0 else None
    if iv0 and len(points) > 1:
        path = []
        for p in points:
            T = years_left(p["ts"], exp)
            F = implied_level(rows_by_ts.get(p["ts"], []), T, RATE)
            path.append(round(_straddle(F, strike, T, iv0), 2) if F else None)
        out["expected_path"] = path
        if path[-1] is not None:
            total = round(prem - p0["combined"], 1)
            t = round(_straddle(F0, strike, years_left(p1["ts"], exp), iv0) - p0["combined"], 1)
            iv = round(prem - path[-1], 1)
            m = round(total - t - iv, 1)
            out["why"] = {"time": t, "move": m, "iv": iv, "total": total}
            if abs(total) >= 1:
                name, big = max((("time passing", t), (f"{symbol}'s move", m), ("rising IV" if iv > 0 else "falling IV", iv)),
                                key=lambda x: x[1] if total > 0 else -x[1])
                out["headline"].append(f"{'Up' if total > 0 else 'Down'} {abs(total):,.0f} points since the open, mostly from {name}.")
            out["headline"].append("IV is little changed since the open." if abs(iv) <= TOL * prem else
                                   "IV has risen since the open, so the premium is holding up." if iv > 0 else
                                   "IV has eased since the open, on top of time decay.")
    today_expiry = str(p1["ts"])[:10] == str(expiry)[:10]
    u = USUAL_DAY.get((symbol, today_expiry))
    if u:
        out["usual_day"] = {"expiry_day": today_expiry, "days": u[0], "fell_pct": u[1], "median": u[2], "bad_day": u[3], "period": USUAL_PERIOD}
    return out
