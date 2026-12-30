"""
premarket_brief.py
Simple, focused pre-market page — NOT a mini EOD report. Six things a trader
actually wants before 9:15 AM: GIFT Nifty (gap indicator), global commodities,
yesterday's FII/DII flow, overnight carry-forward conviction, index key levels,
and high-delivery stocks from yesterday.

GIFT Nifty is fetched via Kite's NSEIX exchange segment (NOT the regular NSE/BSE/
NFO/CDS/BCD/MCX segments — this is Zerodha's separate GIFT City/NSE IX access,
easy to miss since it's not in the standard instrument dump).

Commodities are MCX near-month futures from Zerodha (31 Dec 2026). They used to
come from Yahoo, whose prices were 2-5% away from the real ones.
"""
import json
import time
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor


def _get_gift_nifty(supabase, last_trading_day: str):
    # Oct 9 2026 fix: this used to diff GIFT Nifty's LTP against Kite's own
    # `ohlc.close` field for the GIFT NIFTY instrument -- but GIFT Nifty
    # trades almost round-the-clock (it doesn't cleanly close/reopen like
    # NSE cash does), so that field is NOT a reliable "yesterday's close"
    # -- it was quietly returning a near-current value, making every gap
    # look like ~0% ("Flattish open expected") even on a real gap morning
    # (confirmed live: GIFT Nifty +116.5/+0.52% per sgxnifty.org showed as
    # +8.00/+0.04% here). The whole POINT of this card is "what gap should
    # I expect at 9:15am", which is a comparison against NIFTY's actual
    # prior CASH close -- so use spot_daily_bars (same source the VRP
    # scanner's gap-iv-scan already trusts for this exact comparison)
    # instead of trusting GIFT Nifty's own self-reported OHLC.
    try:
        from services.kite_auth import get_kite_client
        kite = get_kite_client()
        q = kite.quote(["NSEIX:GIFT NIFTY"])
        d = q.get("NSEIX:GIFT NIFTY")
        if not d:
            return None
        ltp = d.get("last_price", 0)
        if not ltp:
            return None

        prev_close = None
        # Nov 27 2026 fix: GIFT Nifty is a FUTURE, so its gap must be measured against the NIFTY FUTURE's previous
        # close (same expiry month), not the cash close. The cash close sits about 150 points below the future
        # (cost of carry), so on 27 Nov the page said "+70 gap-up" while GIFT was really about 78 points BELOW the
        # Nifty future close (a gap-down). Use the near-month NIFTY FUT price from the last snapshot of the last
        # trading day (15:15-15:40 IST); fall back to the cash close only if that is missing.
        try:
            snap = supabase.from_("oi_snapshots")\
                .select("timestamp, expiry, last_price")\
                .eq("symbol", "NIFTY").eq("option_type", "FUT")\
                .gte("timestamp", f"{last_trading_day} 09:45:00+00")\
                .lte("timestamp", f"{last_trading_day} 10:10:00+00")\
                .order("timestamp", desc=True).limit(6).execute().data or []
            if snap:
                top_ts = snap[0]["timestamp"]
                same = [r for r in snap if r["timestamp"] == top_ts and r.get("last_price")]
                if same:
                    prev_close = float(min(same, key=lambda r: r["expiry"])["last_price"])
        except Exception as e:
            print(f"[Premarket] GIFT Nifty futures prev-close lookup failed: {e}")
        if not prev_close:
            try:
                bar_q = supabase.from_("spot_daily_bars")\
                    .select("close").eq("symbol", "NIFTY")\
                    .eq("trade_date", last_trading_day)\
                    .limit(1).execute()
                if bar_q.data:
                    prev_close = float(bar_q.data[0]["close"])
            except Exception as e:
                print(f"[Premarket] GIFT Nifty prev-close lookup failed: {e}")

        if not prev_close:
            # Fall back to GIFT Nifty's own OHLC close rather than showing
            # nothing -- worse precision, but still better than no number.
            prev_close = d.get("ohlc", {}).get("close", 0)

        change = round(ltp - prev_close, 2) if prev_close else 0
        pct = round(change / prev_close * 100, 2) if prev_close else 0
        return {
            "ltp": ltp,
            "prev_close": prev_close,
            "change": change,
            "pct_change": pct,
            "direction": "UP" if change > 0 else "DOWN" if change < 0 else "FLAT",
        }
    except Exception as e:
        print(f"[Premarket] GIFT Nifty fetch failed: {e}")
        return None


# Dec 31 2026: MCX near-month futures through the same Zerodha connection as everything else, in rupees.
_COMMODITIES = (("GOLD", "Gold", "per 10 g"), ("SILVER", "Silver", "per kg"), ("CRUDEOIL", "Crude Oil", "per barrel"))
_MCX_JOB = "mcx_prev_close"
_mcx_cache = {"t": 0.0, "v": []}


def _mcx_quotes(supabase, today):
    """[(name, label, unit, contract, quote)] of the contracts the MCX page uses; an expired one is left out."""
    from services.kite_auth import get_kite_client
    rows = supabase.from_("mcx_instruments_cache").select("commodity,futures_symbol,expiry_date").execute().data or []
    sym = {r["commodity"]: r["futures_symbol"] for r in rows
           if r.get("futures_symbol") and str(r.get("expiry_date") or "")[:10] >= today.isoformat()}
    want = [x for x in _COMMODITIES if x[0] in sym]
    if not want:
        return []
    q = get_kite_client().quote([sym[x[0]] for x in want]) or {}
    return [(*x, sym[x[0]], q[sym[x[0]]]) for x in want if (q.get(sym[x[0]]) or {}).get("last_price")]


def _traded_on(q):
    t = q.get("last_trade_time") or q.get("timestamp")
    return str(t)[:10] if t else ""


def save_mcx_prev_close(supabase, now=None):
    """Every evening while MCX trades: note the previous close behind each day change.

    By next morning Zerodha has moved "previous close" on to last night's close, so the change would read 0.00% exactly when this
    page is used. The note keeps last night's change readable until MCX opens at 9:00."""
    import pytz
    now = now or datetime.now(pytz.timezone("Asia/Kolkata"))
    day = now.date().isoformat()
    out = {c: [day, float(q["ohlc"]["close"])] for _, _, _, c, q in _mcx_quotes(supabase, now.date())
           if _traded_on(q) == day and (q.get("ohlc") or {}).get("close")}
    if out:
        supabase.from_("job_status").upsert({"job_name": _MCX_JOB, "status": "success", "detail": json.dumps(out),
                                             "last_run_at": now.isoformat(), "records_count": len(out)}).execute()
    return out


def _get_commodities(supabase, today):
    if _mcx_cache["v"] and time.time() - _mcx_cache["t"] < 60:
        return _mcx_cache["v"]
    try:
        quotes = _mcx_quotes(supabase, today)
        saved = {}
        try:
            r = supabase.from_("job_status").select("detail").eq("job_name", _MCX_JOB).limit(1).execute().data or []
            saved = json.loads(r[0]["detail"]) if r and r[0].get("detail") else {}
        except Exception as e:
            print(f"[Premarket] saved MCX closes not read: {e}")
        out = []
        for _, label, unit, contract, q in quotes:
            ltp, prev = float(q["last_price"]), float((q.get("ohlc") or {}).get("close") or 0)
            traded = _traded_on(q)
            note = saved.get(contract)
            if note and note[0] == traded:
                prev = float(note[1])  # the price on screen is still from the evening the note was made
            elif traded < today.isoformat():
                prev = 0  # an earlier session and no note of its previous close: show the price without a change
            out.append({"name": label, "unit": unit, "ticker": contract, "ltp": ltp, "traded_on": traded,
                        "change": round(ltp - prev, 2) if prev else None,
                        "pct_change": round((ltp / prev - 1) * 100, 2) if prev else None})
        _mcx_cache.update(t=time.time(), v=out)
        return out
    except Exception as e:
        print(f"[Premarket] MCX prices not read: {e}")
        return []


def get_premarket_brief(supabase, now_ist=None) -> dict:
    import pytz
    ist = pytz.timezone("Asia/Kolkata")
    now_ist = now_ist or datetime.now(ist)
    today = now_ist.date()

    from utils.market_calendar import is_trading_day
    # Oct 9 2026 fix: this used to start from `today` itself and only step
    # back when today wasn't a trading day -- so on an ordinary trading-day
    # MORNING (before 9:15am, before today's own session has even opened,
    # let alone closed), it resolved last_trading_day to TODAY. Every "last
    # close" lookup downstream (GIFT Nifty's gap reference, FII/DII, EOD
    # reuse) then looked for a session that doesn't exist yet and silently
    # fell back or returned nothing. This page is explicitly "before
    # 9:15am" (see module docstring) -- its "last trading day" must always
    # be the last COMPLETED session, i.e. always step back at least one day
    # first, then keep stepping back over weekends/holidays.
    check = today - timedelta(days=1)
    while not is_trading_day(check):
        check -= timedelta(days=1)
    last_trading_day = check.isoformat()

    # Dec 31 2026: that is right in the morning but not in the evening. At 22:52 on 30 Dec the page still said "Based on Tue 29 Dec",
    # showed the FII/DII of the 29th and measured GIFT Nifty against the 29th's close, beside index prices of the 30th. Each part now
    # moves on to today as soon as today's own figure exists.
    closed_today = is_trading_day(today) and (now_ist.hour, now_ist.minute) >= (15, 45)
    gift_day = today.isoformat() if closed_today else last_trading_day
    base_day = last_trading_day
    if closed_today:
        try:
            from utils.final_price import official_closes
            if official_closes(supabase, now_ist):
                base_day = today.isoformat()
        except Exception as e:
            print(f"[Premarket] today's closes not checked: {e}")

    # PERF FIX (Sep 12 2026): GIFT Nifty, commodities, EOD-report reuse,
    # positional-intelligence reuse, and index levels are five independent
    # data pulls that used to run strictly one after another -- each
    # waiting on the last even though none of them depend on each other's
    # result. This was the main reason Pre-Market Report was slow to load.
    # Run them concurrently instead.

    def _fetch_fii_dii():
        upto = today.isoformat() if closed_today else last_trading_day
        fii_dii, high_delivery, delivery_day = None, [], None
        try:
            r = supabase.from_("fii_dii_cash").select("trade_date,fii_net,dii_net")\
                .gte("trade_date", last_trading_day).lte("trade_date", upto)\
                .order("trade_date", desc=True).limit(2).execute().data or []
            r = [x for x in r if x.get("fii_net") is not None]
            if r:
                fii_dii = {"fii_net": float(r[0]["fii_net"]), "dii_net": float(r[0]["dii_net"]) if r[0].get("dii_net") is not None else None,
                           "date": str(r[0]["trade_date"])[:10]}
        except Exception as e:
            print(f"[Premarket] FII/DII not read: {e}")
        if not fii_dii:
            # Not stored yet: the EOD report also knows how to ask NSE for the last session's figures
            try:
                from api.eod_report import get_eod_report
                cash = get_eod_report(supabase, last_trading_day).get("cash_flow", {})
                if cash.get("FII") or cash.get("DII"):
                    fii_dii = {"fii_net": cash.get("FII", {}).get("net"), "dii_net": cash.get("DII", {}).get("net"), "date": last_trading_day}
            except Exception as e:
                print(f"[Premarket] EOD report reuse failed: {e}")
        try:
            for d in ([upto, last_trading_day] if upto != last_trading_day else [upto]):
                rows = supabase.from_("delivery_data").select("symbol,delivery_pct,deliverable_qty").eq("trade_date", d)\
                    .order("delivery_pct", desc=True).limit(8).execute().data or []
                if rows:
                    delivery_day = d
                    high_delivery = [{"symbol": x["symbol"], "delivery_pct": float(x["delivery_pct"] or 0),
                                      "deliverable_L": round(float(x["deliverable_qty"] or 0) / 100000, 1)}
                                     for x in rows if float(x["delivery_pct"] or 0) >= 60]
                    break
        except Exception as e:
            print(f"[Premarket] delivery not read: {e}")
        return fii_dii, high_delivery, delivery_day

    def _fetch_overnight_conviction():
        try:
            from api.positional_intelligence import get_positional_intelligence
            pi = get_positional_intelligence(min_consec=2)
            return [
                {
                    "symbol": r["symbol"],
                    "cmp": r["cmp"],
                    "signal": r["signal"],
                    "consec_days": r["consec_days"],
                    "consistency_pct": r["consistency_pct"],
                    "cpr_position": r.get("cpr_position"),
                }
                for r in (pi.get("active_conviction") or [])
            ][:8]
        except Exception as e:
            print(f"[Premarket] Positional intelligence reuse failed: {e}")
            return []

    def _fetch_index_levels():
        index_levels = []
        try:
            from api.max_pain import get_max_pain_all
            from api.oi_profile import get_oi_profile
            mp = get_max_pain_all()
            indices = [s for s in (mp.get("symbols") or []) if s.get("is_index")]

            def _with_profile(idx):
                sym = idx["symbol"]
                entry = {
                    "symbol": sym,
                    "cmp": idx["cmp"],
                    "pcr": idx["pcr"],
                    "max_pain": idx["max_pain"],
                    "dist_from_mp": idx["dist_from_mp"],
                    "days_to_expiry": idx["days_to_expiry"],
                    "ce_wall": None,
                    "pe_wall": None,
                }
                try:
                    profile = get_oi_profile(sym)
                    entry["ce_wall"] = profile.get("ce_wall")
                    entry["pe_wall"] = profile.get("pe_wall")
                except Exception as e:
                    print(f"[Premarket] OI profile failed for {sym}: {e}")
                return entry

            if indices:
                with ThreadPoolExecutor(max_workers=len(indices)) as ex:
                    index_levels = list(ex.map(_with_profile, indices))
        except Exception as e:
            print(f"[Premarket] Index levels fetch failed: {e}")
        return index_levels

    with ThreadPoolExecutor(max_workers=5) as ex:
        f_gift        = ex.submit(_get_gift_nifty, supabase, gift_day)
        f_commodities = ex.submit(_get_commodities, supabase, today)
        f_fii_dii     = ex.submit(_fetch_fii_dii)
        f_conviction  = ex.submit(_fetch_overnight_conviction)
        f_levels      = ex.submit(_fetch_index_levels)

        gift_nifty = f_gift.result()
        commodities = f_commodities.result()
        fii_dii, high_delivery, delivery_day = f_fii_dii.result()
        overnight_conviction = f_conviction.result()
        index_levels = f_levels.result()

    return {
        "date": base_day,
        "delivery_date": delivery_day,
        "generated_at": now_ist.strftime("%H:%M IST"),
        "gift_nifty": gift_nifty,
        "commodities": commodities,
        "fii_dii": fii_dii,
        "high_delivery": high_delivery,
        "overnight_conviction": overnight_conviction,
        "index_levels": index_levels,
    }
