"""
eod_report.py - Premium EOD Intelligence Report
Aggregates daily_oi_summary, iv_history, participant_flow for a given date.
"""
from utils.oi_math import combined_oi_pct, is_real_expiry_day, totals_change_pct
from datetime import datetime, timezone, timedelta

def get_eod_report(supabase, date: str = None):
    import pytz
    ist = pytz.timezone("Asia/Kolkata")
    now_ist = datetime.now(ist)

    # Default to most recent available report date
    if not date:
        try:
            last_res = supabase.from_("daily_oi_summary")\
                .select("trade_date")\
                .order("trade_date", desc=True)\
                .limit(1)\
                .execute()
            date = last_res.data[0]["trade_date"] if last_res.data else now_ist.date().isoformat()
        except:
            date = now_ist.date().isoformat()

    # Nov 25 2026: on the real monthly expiry day NSE's own near-month "change in OI" is unreliable (the
    # expiring contract's OI collapses at the close), which made the Morning Report list false Stealth Buildups
    # (MUTHOOTFIN +13.6% when its total OI actually fell). Same fix as the Positional page: on that day use the
    # actual day-over-day change in TOTAL (near + next) OI from the stored closes.
    exp_totals = {}
    try:
        _d = datetime.strptime(str(date)[:10], "%Y-%m-%d").date()
        if is_real_expiry_day(_d):
            from utils.market_calendar import get_prev_trading_day
            _pd = get_prev_trading_day(_d)
            _cur = supabase.from_("daily_oi_summary").select("symbol, fut_oi_close, fut_oi_close_next")\
                .eq("trade_date", _d.isoformat()).limit(1000).execute().data or []
            _prv = supabase.from_("daily_oi_summary").select("symbol, fut_oi_close, fut_oi_close_next")\
                .eq("trade_date", _pd.isoformat()).limit(1000).execute().data or []
            _prv_map = {r["symbol"]: r for r in _prv}
            for r in _cur:
                t = totals_change_pct(r, _prv_map.get(r["symbol"]) or {})
                if t is not None:
                    exp_totals[r["symbol"]] = t
            print(f"[EOD] Expiry day {_d}: using total-OI change for {len(exp_totals)} symbols")
    except Exception as e:
        print(f"[EOD] Expiry-day total OI override failed (non-fatal): {e}")
        exp_totals = {}

    def _apply_totals(rows):
        out = []
        for r in rows:
            t = exp_totals.get(r.get("symbol"))
            if t is not None:
                r["fut_oi_chg_pct"] = t
                r["fut_oi_chg_pct_next"] = None
                r["_combined_override"] = t
            elif exp_totals:
                # Expiry day and no previous-day baseline for this symbol (e.g. a missing stored day):
                # NSE's near-month figure is unreliable today, so leave the row out rather than show it.
                continue
            out.append(r)
        return out

    # Dec 1 2026: leave out stocks newly added to F&O (first 30 days: ACUTAAS, APARINDS... start from a near-zero
    # contract, so their OI % is growth from nothing) and corporate-action days (TECHM 30 Nov), the same rules as the
    # Positional and Weekly/Monthly pages, so the Morning Report never lists them.
    try:
        from utils.new_listing import young_symbols
        _young = young_symbols(supabase)
    except Exception:
        _young = frozenset()
    try:
        from utils.corp_action import flagged_days
        _ca = flagged_days(supabase)
    except Exception:
        _ca = frozenset()

    def _clean(rows):
        return [r for r in rows
                if (r.get("symbol") or "").upper() not in _young
                and ((r.get("symbol") or "").upper(), str(date)[:10]) not in _ca]

    # ── 1. FUT OI Movers ─────────────────────────────────────────────────────
    try:
        movers_res = supabase.from_("daily_oi_summary")\
            .select("symbol, fut_oi_chg_pct, fut_oi_chg_pct_next, fut_oi_close, fut_oi_close_next, price_chg_pct, fut_signal, close_price, fut_vol, ce_oi, pe_oi")\
            .eq("trade_date", date)\
            .not_.is_("fut_signal", "null")\
            .neq("fut_signal", "NEUTRAL")\
            .limit(500)\
            .execute()
        all_movers = _clean(_apply_totals(movers_res.data or []))
    except Exception as e:
        print(f"[EOD] Movers fetch failed: {e}")
        all_movers = []

    long_buildup = sorted(
        [r for r in all_movers if r.get("fut_signal") == "LONG_BUILDUP"],
        key=lambda x: float(x.get("fut_oi_chg_pct") or 0), reverse=True
    )[:5]

    short_buildup = sorted(
        [r for r in all_movers if r.get("fut_signal") == "SHORT_BUILDUP"],
        key=lambda x: float(x.get("fut_oi_chg_pct") or 0), reverse=True
    )[:5]

    short_covering = sorted(
        [r for r in all_movers if r.get("fut_signal") == "SHORT_COVERING"],
        key=lambda x: abs(float(x.get("fut_oi_chg_pct") or 0)), reverse=True
    )[:3]

    long_unwinding = sorted(
        [r for r in all_movers if r.get("fut_signal") == "LONG_UNWINDING"],
        key=lambda x: abs(float(x.get("fut_oi_chg_pct") or 0)), reverse=True
    )[:3]

    # ── 2. Market Breadth ─────────────────────────────────────────────────────
    try:
        breadth_res = supabase.from_("daily_oi_summary")\
            .select("symbol, fut_signal")\
            .eq("trade_date", date)\
            .limit(500)\
            .execute()
        breadth_data = breadth_res.data or []
    except:
        breadth_data = []

    signal_counts = {"LONG_BUILDUP": 0, "SHORT_BUILDUP": 0,
                     "SHORT_COVERING": 0, "LONG_UNWINDING": 0, "NEUTRAL": 0}
    for r in breadth_data:
        sig = r.get("fut_signal") or "NEUTRAL"
        signal_counts[sig] = signal_counts.get(sig, 0) + 1

    total_symbols = len(breadth_data)
    bullish = signal_counts["LONG_BUILDUP"] + signal_counts["SHORT_COVERING"]
    bearish = signal_counts["SHORT_BUILDUP"] + signal_counts["LONG_UNWINDING"]
    neutral = signal_counts["NEUTRAL"]

    # ── 3. Stealth Buildup EOD ────────────────────────────────────────────────
    try:
        _sq = supabase.from_("daily_oi_summary")\
            .select("symbol, fut_oi_chg_pct, fut_oi_chg_pct_next, fut_oi_close, fut_oi_close_next, price_chg_pct, close_price, fut_signal")\
            .eq("trade_date", date)
        if not exp_totals:
            _sq = _sq.gte("fut_oi_chg_pct", 1.5)
        stealth_res = _sq.limit(1000).execute()
        stealth_raw = _clean(_apply_totals(stealth_res.data or []))
        if exp_totals:
            stealth_raw = [r for r in stealth_raw if float(r.get("fut_oi_chg_pct") or 0) >= 1.5]
    except:
        stealth_raw = []

    stealth = []
    for r in stealth_raw:
        oi = float(r.get("fut_oi_chg_pct") or 0)
        if r.get("price_chg_pct") is None:
            continue  # Skip new stocks with no previous day close
        price = float(r.get("price_chg_pct") or 0)
        if oi >= 2.0 and abs(price) <= 0.5:
            tier = "ELITE"
        elif oi >= 1.5 and abs(price) <= 1.0:
            tier = "STRONG"
        else:
            continue
        _next_raw = r.get("fut_oi_chg_pct_next")
        oi_next = float(_next_raw) if _next_raw is not None else None
        stealth.append({
            "symbol": r["symbol"],
            "fut_oi_chg_pct": round(oi, 2),
            "fut_oi_chg_pct_next": round(oi_next, 2) if oi_next is not None else None,
            "fut_oi_chg_pct_combined": r.get("_combined_override") if r.get("_combined_override") is not None else combined_oi_pct(r.get("fut_oi_close"), oi, r.get("fut_oi_close_next"), oi_next),
            "fut_oi_close": r.get("fut_oi_close"),
            "fut_oi_close_next": r.get("fut_oi_close_next"),
            "price_chg_pct": round(price, 2),
            "close_price": float(r.get("close_price") or 0),
            "tier": tier,
        })
    stealth = sorted(stealth, key=lambda x: (
        0 if x["tier"] == "ELITE" else 1, -x["fut_oi_chg_pct"]
    ))[:8]

    # ── 4. IV History (indices) ───────────────────────────────────────────────
    try:
        iv_res = supabase.from_("iv_history")\
            .select("symbol, atm_iv, atm_ce_iv, atm_pe_iv, dte")\
            .eq("trade_date", date)\
            .in_("symbol", ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"])\
            .execute()
        iv_data = {r["symbol"]: r for r in (iv_res.data or [])}
    except:
        iv_data = {}

    # ── 5. Participant Flow ───────────────────────────────────────────────────
    try:
        pf_res = supabase.from_("participant_flow")\
            .select("*")\
            .eq("trade_date", date)\
            .execute()
        pf_data = {r["participant"]: r for r in (pf_res.data or [])}
    except:
        pf_data = {}

    # ── 6. Series Buildup snapshot ────────────────────────────────────────────
    try:
        _tq = supabase.from_("daily_oi_summary")\
            .select("symbol, fut_signal, fut_oi_chg_pct, fut_oi_chg_pct_next, fut_oi_close, fut_oi_close_next, price_chg_pct, close_price")\
            .eq("trade_date", date)\
            .in_("fut_signal", ["LONG_BUILDUP", "SHORT_BUILDUP"])
        if exp_totals:
            top_signals = _clean(_apply_totals(_tq.limit(500).execute().data or []))
            top_signals = sorted([r for r in top_signals if float(r.get("fut_oi_chg_pct") or 0) >= 2.0],
                                 key=lambda x: -float(x.get("fut_oi_chg_pct") or 0))[:10]
        else:
            top_signals = _clean(_tq.gte("fut_oi_chg_pct", 2.0).order("fut_oi_chg_pct", desc=True).limit(40).execute().data or [])[:10]
    except:
        top_signals = []

   # ── 6b. FII/DII Cash market data from NSE (today only) ───────────────────
    cash_data = {}
    import pytz as _pytz
    _ist = _pytz.timezone("Asia/Kolkata")
    _today = datetime.now(_ist).strftime('%Y-%m-%d')
    _existing_cash = None
    try:
        _existing_res = supabase.from_("fii_dii_cash").select("*").eq("trade_date", date).limit(1).execute()
        if _existing_res.data and _existing_res.data[0].get("fii_net") is not None:
            _existing_cash = _existing_res.data[0]
    except:
        pass

    _is_settled_time = datetime.now(_ist).hour >= 19
    if date == _today and _existing_cash and not _is_settled_time:
        # Already have manually-verified or previously-scraped data — don't overwrite
        # (unless it's past 7 PM IST, when NSE's official cash figures are settled —
        # refetch once to replace any early/provisional numbers)
        r = _existing_cash
        cash_data["FII"] = {"buy": float(r["fii_buy"] or 0), "sell": float(r["fii_sell"] or 0), "net": float(r["fii_net"] or 0)}
        cash_data["DII"] = {"buy": float(r["dii_buy"] or 0), "sell": float(r["dii_sell"] or 0), "net": float(r["dii_net"] or 0)}
    elif date == _today:
        try:
            import requests
            res = requests.get(
                "https://www.nseindia.com/api/fiidiiTradeReact",
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Accept": "application/json",
                    "Referer": "https://www.nseindia.com/",
                },
                timeout=4
            )
            print(f"[EOD] NSE cash status: {res.status_code}")
            if res.status_code == 200:
                for row in res.json():
                    cat = str(row.get("category") or "").strip()
                    if "FII" in cat or "FPI" in cat:
                        cash_data["FII"] = {"buy": float(row.get("buyValue", 0)), "sell": float(row.get("sellValue", 0)), "net": float(row.get("netValue", 0))}
                    elif "DII" in cat:
                        cash_data["DII"] = {"buy": float(row.get("buyValue", 0)), "sell": float(row.get("sellValue", 0)), "net": float(row.get("netValue", 0))}
                print(f"[EOD] Cash: FII={cash_data.get('FII',{}).get('net')} DII={cash_data.get('DII',{}).get('net')}")
                # Save to Supabase for historical access
                if cash_data.get('FII') or cash_data.get('DII'):
                    try:
                        supabase.from_("fii_dii_cash").upsert({
                            "trade_date": date,
                            "fii_buy":  cash_data.get('FII', {}).get('buy'),
                            "fii_sell": cash_data.get('FII', {}).get('sell'),
                            "fii_net":  cash_data.get('FII', {}).get('net'),
                            "dii_buy":  cash_data.get('DII', {}).get('buy'),
                            "dii_sell": cash_data.get('DII', {}).get('sell'),
                            "dii_net":  cash_data.get('DII', {}).get('net'),
                        }).execute()
                        print(f"[EOD] Cash saved to Supabase for {date}")
                    except Exception as se:
                        print(f"[EOD] Cash save failed: {se}")
        except Exception as e:
            print(f"[EOD] Cash fetch failed: {e}")
    else:
        # Try loading from Supabase for historical dates
        try:
            saved = supabase.from_("fii_dii_cash").select("*").eq("trade_date", date).limit(1).execute()
            if saved.data:
                r = saved.data[0]
                if r.get("fii_net") is not None:
                    cash_data["FII"] = {"buy": float(r["fii_buy"] or 0), "sell": float(r["fii_sell"] or 0), "net": float(r["fii_net"] or 0)}
                if r.get("dii_net") is not None:
                    cash_data["DII"] = {"buy": float(r["dii_buy"] or 0), "sell": float(r["dii_sell"] or 0), "net": float(r["dii_net"] or 0)}
                print(f"[EOD] Cash loaded from Supabase for {date}")
        except Exception as e:
            print(f"[EOD] Cash load failed: {e}")

        # BUG FIX (Oct 18 2026): Pre-Market Brief on a weekend/holiday asks
        # for `date` = the last TRADING day (e.g. Friday), which is always
        # != _today -- so this always hit the Supabase-only branch above
        # with no live fallback. If nothing had ever called this with
        # date==_today for that Friday itself (no EOD report view happened
        # that evening), fii_dii_cash simply has no row for it, and this
        # silently returned zero FII/DII forever, not just until Monday.
        # NSE's fiidiiTradeReact endpoint isn't date-parameterized -- it
        # just returns whatever NSE most recently published, which IS
        # Friday's figures when queried over the weekend. So fall back to
        # the same live fetch, but only when `date` is recent (within 5
        # calendar days of today, covering any weekend/holiday gap) --
        # never for a genuinely old historical date with no saved row,
        # where NSE's "latest" would be the wrong day's data entirely.
        if not cash_data.get("FII") and not cash_data.get("DII"):
            try:
                _date_dt = datetime.strptime(date, "%Y-%m-%d").date()
                _is_recent = (datetime.now(_ist).date() - _date_dt).days <= 5
            except Exception:
                _is_recent = False
            if _is_recent:
                try:
                    import requests
                    res = requests.get(
                        "https://www.nseindia.com/api/fiidiiTradeReact",
                        headers={
                            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                            "Accept": "application/json",
                            "Referer": "https://www.nseindia.com/",
                        },
                        timeout=4
                    )
                    if res.status_code == 200:
                        for row in res.json():
                            cat = str(row.get("category") or "").strip()
                            if "FII" in cat or "FPI" in cat:
                                cash_data["FII"] = {"buy": float(row.get("buyValue", 0)), "sell": float(row.get("sellValue", 0)), "net": float(row.get("netValue", 0))}
                            elif "DII" in cat:
                                cash_data["DII"] = {"buy": float(row.get("buyValue", 0)), "sell": float(row.get("sellValue", 0)), "net": float(row.get("netValue", 0))}
                        print(f"[EOD] Cash (weekend/holiday fallback) FII={cash_data.get('FII',{}).get('net')} DII={cash_data.get('DII',{}).get('net')} for {date}")
                        if cash_data.get('FII') or cash_data.get('DII'):
                            try:
                                supabase.from_("fii_dii_cash").upsert({
                                    "trade_date": date,
                                    "fii_buy":  cash_data.get('FII', {}).get('buy'),
                                    "fii_sell": cash_data.get('FII', {}).get('sell'),
                                    "fii_net":  cash_data.get('FII', {}).get('net'),
                                    "dii_buy":  cash_data.get('DII', {}).get('buy'),
                                    "dii_sell": cash_data.get('DII', {}).get('sell'),
                                    "dii_net":  cash_data.get('DII', {}).get('net'),
                                }).execute()
                                print(f"[EOD] Cash (weekend/holiday fallback) saved to Supabase for {date}")
                            except Exception as se:
                                print(f"[EOD] Cash (weekend/holiday fallback) save failed: {se}")
                except Exception as e:
                    print(f"[EOD] Cash (weekend/holiday fallback) fetch failed: {e}")

    # ── 7. Delivery data ─────────────────────────────────────────────────────
    try:
        del_res = supabase.from_("delivery_data")\
            .select("symbol, delivery_pct, deliverable_qty")\
            .eq("trade_date", date)\
            .order("delivery_pct", desc=True)\
            .execute()
        delivery_rows = del_res.data or []
        # Enrich stealth with delivery %
        delivery_map = {r["symbol"]: float(r["delivery_pct"] or 0) for r in delivery_rows}
        for s in stealth:
            s["delivery_pct"] = delivery_map.get(s["symbol"], None)
        # High delivery stocks (≥60%) for EOD section
        high_delivery = [
            {
                "symbol": r["symbol"],
                "delivery_pct": float(r["delivery_pct"] or 0),
                "deliverable_L": round(int(r["deliverable_qty"] or 0) / 100000, 1),
            }
            for r in delivery_rows if float(r["delivery_pct"] or 0) >= 60
        ][:10]
        avg_delivery = round(sum(float(r["delivery_pct"] or 0) for r in delivery_rows) / len(delivery_rows), 1) if delivery_rows else None
    except Exception as e:
        print(f"[EOD] Delivery fetch failed: {e}")
        high_delivery = []
        avg_delivery = None
        for s in stealth:
            s["delivery_pct"] = None

    # ── 7. Available dates for date picker ────────────────────────────────────

    # ── 7. Available dates for date picker ────────────────────────────────────
    try:
        dates_res = supabase.from_("daily_oi_summary")\
            .select("trade_date")\
            .eq("symbol", "NIFTY")\
            .order("trade_date", desc=True)\
            .limit(30)\
            .execute()
        available_dates = [r["trade_date"] for r in (dates_res.data or [])]
    except:
        available_dates = [date]

    def fmt_signal(r):
        _next_raw = r.get("fut_oi_chg_pct_next")
        oi_next = float(_next_raw) if _next_raw is not None else None
        oi_now = float(r.get("fut_oi_chg_pct") or 0)
        return {
            "symbol": r.get("symbol"),
            "fut_oi_chg_pct": round(oi_now, 2),
            "fut_oi_chg_pct_next": round(oi_next, 2) if oi_next is not None else None,
            "fut_oi_chg_pct_combined": r.get("_combined_override") if r.get("_combined_override") is not None else combined_oi_pct(r.get("fut_oi_close"), oi_now, r.get("fut_oi_close_next"), oi_next),
            "fut_oi_close": r.get("fut_oi_close"),
            "fut_oi_close_next": r.get("fut_oi_close_next"),
            "price_chg_pct": round(float(r.get("price_chg_pct") or 0), 2),
            "close_price": float(r.get("close_price") or 0),
            "fut_signal": r.get("fut_signal"),
            "fut_vol": int(r.get("fut_vol") or 0),
        }

    return {
        "date": date,
        "available_dates": available_dates,
        "market_breadth": {
            "total": total_symbols,
            "bullish": bullish,
            "bearish": bearish,
            "neutral": neutral,
            "long_buildup": signal_counts["LONG_BUILDUP"],
            "short_buildup": signal_counts["SHORT_BUILDUP"],
            "short_covering": signal_counts["SHORT_COVERING"],
            "long_unwinding": signal_counts["LONG_UNWINDING"],
        },
        "fut_movers": {
            "long_buildup": [fmt_signal(r) for r in long_buildup],
            "short_buildup": [fmt_signal(r) for r in short_buildup],
            "short_covering": [fmt_signal(r) for r in short_covering],
            "long_unwinding": [fmt_signal(r) for r in long_unwinding],
        },
        "stealth_buildup": stealth,
        "iv_data": iv_data,
        "participant_flow": pf_data,
        "top_signals": [fmt_signal(r) for r in top_signals],
        "cash_flow": cash_data,
        "delivery": {
            "high_delivery": high_delivery,
            "avg_delivery_pct": avg_delivery,
        },
    }
