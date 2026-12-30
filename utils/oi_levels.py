"""Dec 30 2026: OI-based support and resistance for one expiry, shown on the VRP page (Manish).

Two levels a side. NEARBY = most OI among strikes no further from the index than the at-the-money straddle costs, i.e. inside the
move the market is pricing until expiry; that is the one the index can meet. LARGEST = most OI on that side at any distance: often
a far round number (30 Dec: 24,000 puts, 4.6% away), which says little about today.

Tested before showing it (closing chains, Jun to Dec 2026, held until expiry): 134 Nifty days, nearby levels not crossed at expiry
68% of the time, other strikes at the same distance 69%; 51 Sensex days 61% against 64%. So heavy OI is a map of where positions are, not a level
that protects, and the page says so. PAST holds % of days the index finished beyond the nearby level."""

PAST = {"NIFTY": {"days": 134, "resistance": 25, "support": 39}, "SENSEX": {"days": 51, "resistance": 43, "support": 35}}


def oi_levels(rows, past_rows, spot):
    """rows / past_rows: one expiry's chain now and about an hour ago. None when the chain is too thin to say anything."""
    chain, before = {}, {}
    for src, out in ((rows, chain), (past_rows or [], before)):
        for r in src:
            if r.get("option_type") in ("CE", "PE") and r.get("strike"):
                out[(float(r["strike"]), r["option_type"])] = (float(r.get("oi") or 0), float(r.get("last_price") or 0))
    both = [k for k, o in chain if o == "CE" and chain[(k, "CE")][1] > 0 and chain.get((k, "PE"), (0, 0))[1] > 0]
    if not spot or len(both) < 5:
        return None
    atm = min(both, key=lambda k: abs(k - spot))
    reach = chain[(atm, "CE")][1] + chain[(atm, "PE")][1]

    def level(strike, opt):
        oi, old = chain[(strike, opt)][0], before.get((strike, opt), (0, 0))[0]
        return {"strike": strike, "oi": int(oi), "points_away": round(abs(strike - spot), 1), "pct_away": round(abs(strike / spot - 1) * 100, 2),
                "oi_change_60m_pct": round((oi / old - 1) * 100, 1) if old > 0 else None}

    def side(opt, sign):
        ks = [k for k, o in chain if o == opt and sign * (k - spot) >= 0 and chain[(k, o)][0] > 0]
        if not ks:
            return None
        near = [k for k in ks if abs(k - spot) <= reach] or [min(ks, key=lambda k: abs(k - spot))]
        most = lambda c: max(c, key=lambda k: (chain[(k, opt)][0], -abs(k - spot)))
        return {"nearby": level(most(near), opt), "largest": level(most(ks), opt)}
    r, s = side("CE", 1), side("PE", -1)
    return {"resistance": r, "support": s, "reach": round(reach, 1)} if r and s else None
