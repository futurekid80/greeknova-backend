"""Dec 31 2026: no F&O stock is left out, whatever time the Zerodha login comes.

7 stocks started on 30 Dec 2026 and were noticed on the 31st, because the only list came from Zerodha at 8:35, before the login.
NSE's own evening F&O file names every stock with a contract, so it is compared with our list each night. A stock we lack is added,
its price history, futures OI, weekly / monthly CPR and next-day CPR are filled, and the owner gets one message.
Existing rows are never changed here."""
from datetime import date, timedelta

MAX_NEW = 25  # more than this in one night is a file or list problem, not new stocks: reported by the evening check, nothing is added


def sync_copies(stocks):
    """api.cpr, api.uoa and api.relative_strength build their own list when first loaded. Give them the current one (new objects, so a
    request that is walking the old one is not disturbed)."""
    import sys
    for name in ("api.cpr", "api.uoa", "api.relative_strength"):
        mod = sys.modules.get(name)
        if mod is None:
            continue
        mod.STOCK_NSE_MAP = {s: f"NSE:{s}" for s in stocks}
        if hasattr(mod, "ALL_NSE_MAP"):
            mod.ALL_NSE_MAP = {**mod.INDEX_NSE_MAP, **mod.STOCK_NSE_MAP}
        if hasattr(mod, "STOCKS"):
            mod.STOCKS = list(stocks)


def _tracked():
    from api.iv_analysis import SYMBOLS
    from services.fno_universe import INDICES
    return [s for s in dict.fromkeys(SYMBOLS) if s not in INDICES]


def missing_stocks(day: str):
    """(names in NSE's F&O file that are not on our list, number of stocks in the file), or None when the file is not out.
    A stock whose last contract ends that day is leaving F&O and is not counted."""
    from services.fut_history_backfill import _fo_rows
    fo = _fo_rows(date.fromisoformat(day))
    if not fo:
        return None
    names = {s for s, rows in fo.items() if s and any(str(r.get("XpryDt") or "")[:10] > day for r in rows)}
    return sorted(names - set(_tracked())), len(names)


def fill_daily_cpr(sb, day: str):
    """Next-day CPR for tracked stocks that have none (not captured live that day), from the official daily bar. -> names filled."""
    from api import cpr as c
    from utils.corp_action import split_factors
    from utils.market_calendar import get_next_trading_day
    nxt = get_next_trading_day(date.fromisoformat(day)).isoformat()
    have = {r["symbol"] for r in sb.from_("cpr_levels").select("symbol").eq("trade_date", nxt).limit(1000).execute().data or []}
    if len(have) < 150:
        return []  # the normal job has not run; its watchdog deals with that
    todo = [s for s in _tracked() if s not in have]
    if not todo:
        return []
    since = (date.fromisoformat(day) - timedelta(days=12)).isoformat()
    bars = {}
    for i in range(0, len(todo), 50):
        for r in sb.from_("spot_daily_bars").select("symbol,trade_date,high,low,close").in_("symbol", todo[i:i + 50]) \
                .gte("trade_date", since).lte("trade_date", day).limit(1000).execute().data or []:
            bars.setdefault(r["symbol"], []).append(r)
    splits, rows = split_factors(sb), []
    for s in todo:
        b = c._bars_on_todays_scale(bars.get(s, []), {}, splits.get(s))
        if not b or b[-1][0] != day:
            continue
        _, h, l, cl = b[-1]
        v = c.compute_cpr(h, l, cl)
        lab = c.get_cpr_label(v["width_pct"])
        p = c.compute_cpr(*b[-2][1:]) if len(b) > 1 else {}
        rows.append({"trade_date": nxt, "symbol": s, "is_index": False, "prev_high": h, "prev_low": l, "prev_close": cl, "pivot": v["pivot"],
                     "tc": v["tc"], "bc": v["bc"], "width_pts": v["width_pts"], "width_pct": v["width_pct"], "width_label": lab["label"],
                     "width_color": lab["color"], "width_emoji": lab["emoji"], "width_priority": lab["priority"], "prev_tc": p.get("tc"),
                     "prev_bc": p.get("bc"), "cpr_trend": c.get_cpr_trend(v["tc"], v["bc"], p.get("tc"), p.get("bc")), "is_virgin": True,
                     "cpr_status": None, "last_cmp": None, "status_updated_at": None})
    if rows:
        sb.table("cpr_levels").upsert(rows, on_conflict="trade_date,symbol", ignore_duplicates=True).execute()
        c._cpr_cache, c._cpr_cache_time = {}, 0
    print(f"[new_fno] CPR for {nxt} added from the official bar: {[r['symbol'] for r in rows]}"
          + (f"; no bar yet: {sorted(set(todo) - {r['symbol'] for r in rows})}" if len(rows) < len(todo) else ""))
    return [r["symbol"] for r in rows]


def add_missing_stocks(sb, day: str, add):
    """Compare our list with NSE's file for `day`; `add(names)` puts them on the server's list. -> names added."""
    got = missing_stocks(day)
    if got is None:
        return []
    names, total = got
    if not names:
        print(f"[new_fno] {day}: all {total} stocks in NSE's F&O file are on our list")
        return []
    if total < 150 or len(names) > MAX_NEW:
        print(f"[new_fno] {day}: {len(names)} of {total} stocks missing, too many to be new; nothing added")
        return []
    add(names)
    sb.from_("fno_universe_state").upsert([{"symbol": s, "last_seen": day} for s in names], on_conflict="symbol").execute()
    print(f"[new_fno] {day}: added {names}")
    return names


def complete_new_stocks(sb, day: str, names, heal=None):
    """Everything a stock added tonight still lacks. The bars and CPR wait for the official-price job if that has not run yet."""
    from utils.market_calendar import get_next_trading_day
    if heal:
        heal()  # price history, when the history login is there; tried again after the next login
    r = sb.from_("job_status").select("detail").eq("job_name", "bars_final").limit(1).execute().data or []
    if not r or str(r[0].get("detail") or "")[:10] != day:
        return  # 19:30 / 21:30 job is still to come and covers them, as they are on the list now
    from services.bars_final import run_bars_final
    run_bars_final(sb, day, day, dry_run=False)
    nxt = get_next_trading_day(date.fromisoformat(day)).isoformat()
    have = {x["symbol"] for x in sb.from_("cpr_levels_weekly").select("symbol").eq("trade_date", nxt).in_("symbol", list(names)).execute().data or []}
    if set(names) - have:
        from api.cpr import compute_and_store_weekly_monthly_cpr
        compute_and_store_weekly_monthly_cpr(nxt)
    fill_daily_cpr(sb, day)


def tell_owner(sb, day: str, names):
    """One message that says what is there and what is not."""
    from services.alert_engine import send_telegram
    from utils.market_calendar import get_next_trading_day
    nxt = get_next_trading_day(date.fromisoformat(day))

    def _have(table, col, val):
        return {x["symbol"] for x in sb.from_(table).select("symbol").eq(col, val).in_("symbol", list(names)).execute().data or []}
    lacks = []
    if set(names) - _have("daily_oi_summary", "trade_date", day):
        lacks.append("today's futures OI")
    if set(names) - _have("cpr_levels", "trade_date", nxt.isoformat()):
        lacks.append(f"CPR for {nxt:%d %b}")
    elif set(names) - _have("cpr_levels_weekly", "trade_date", nxt.isoformat()):
        lacks.append("Weekly / Monthly CPR (needs the price history login)")
    send_telegram(f"GreekNova: {len(names)} F&O stock(s) in NSE's file were not on our list: {', '.join(names)}.\nAdded now. "
                  + (f"Still to come: {' and '.join(lacks)}." if lacks else f"Today's futures OI and CPR for {nxt:%d %b} are filled.")
                  + " Live data starts at the next open.", markdown=False)


def night_catch_up(sb):
    """After a restart: next-day CPR that is still missing for the last finished day. The list comparison is only logged here."""
    from utils.market_calendar import get_next_trading_day, today_ist
    r = sb.from_("job_status").select("detail").eq("job_name", "bars_final").limit(1).execute().data or []
    day = str(r[0].get("detail") or "")[:10] if r else ""
    if not day or get_next_trading_day(date.fromisoformat(day)) <= today_ist():
        return
    fill_daily_cpr(sb, day)
    print(f"[new_fno] on NSE's list for {day} but not on ours, and stocks in the file: {missing_stocks(day)}")


def _bhav_delivery(d):
    """{symbol: row} from NSE's full cash file (delivery columns), or None when it is not there."""
    import csv
    import io
    from services.fut_history_backfill import _get
    raw = _get(f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{d.strftime('%d%m%Y')}.csv")
    if not raw:
        return None
    out = {}
    for r in csv.DictReader(io.StringIO(raw.decode("utf-8", "ignore"))):
        r = {k.strip(): (v or "").strip() for k, v in r.items() if k}
        if r.get("SERIES") not in ("EQ", "BE", "BZ"):
            continue
        try:
            out[r["SYMBOL"].upper()] = {"traded_qty": int(float(r["TTL_TRD_QNTY"])), "deliverable_qty": int(float(r["DELIV_QTY"])),
                                        "delivery_pct": float(r["DELIV_PER"])}
        except (KeyError, ValueError):
            continue
    return out


def fill_past(sb, kite=None, sessions=20):
    """Once per stock new to F&O: a year of daily bars (52-week high) and 20 sessions of delivery. Only days we do not hold are added.
    A stock is ticked off when both worked; otherwise the next login tries again."""
    from utils.market_calendar import get_prev_trading_day, today_ist
    today = today_ist()
    new = [r["symbol"] for r in sb.from_("fno_universe_state").select("symbol,first_seen").gte("first_seen", (today - timedelta(days=45)).isoformat())
           .limit(300).execute().data or []]
    if not new or len(new) > 40:  # a rebuilt list has every stock on one date
        return []
    r = sb.from_("job_status").select("detail").eq("job_name", "new_fno_past").limit(1).execute().data or []
    seen = {x for x in str((r[0].get("detail") if r else "") or "").split(",") if x}
    todo = sorted(set(new) - seen)
    if not todo:
        return []
    from api.spot_volume_scanner import _get_instrument_tokens
    if kite is None:
        from services.kite_auth import get_historical_kite_client
        kite = get_historical_kite_client()
    tokens, done, added = _get_instrument_tokens(kite, todo), [], 0
    for s in todo:
        first = sb.from_("spot_daily_bars").select("trade_date").eq("symbol", s).order("trade_date").limit(1).execute().data or []
        if s not in tokens or not first:
            continue
        end = date.fromisoformat(str(first[0]["trade_date"])[:10]) - timedelta(days=1)
        start = today - timedelta(days=372)
        try:
            c = kite.historical_data(instrument_token=tokens[s], from_date=start.isoformat(), to_date=end.isoformat(), interval="day",
                                     continuous=False, oi=False) if start < end else []
        except Exception as e:
            print(f"[new_fno] {s}: older bars not read: {e}")
            continue
        rows = [{"symbol": s, "trade_date": str(x["date"])[:10], "open": float(x["open"]), "high": float(x["high"]), "low": float(x["low"]),
                 "close": float(x["close"]), "volume": int(x.get("volume", 0))} for x in c if str(x["date"])[:10] <= end.isoformat()]
        if rows:
            sb.table("spot_daily_bars").upsert(rows, on_conflict="symbol,trade_date", ignore_duplicates=True).execute()
        added += len(rows)
        done.append(s)
    d, files, deliv = today, 0, 0
    for _ in range(sessions):
        d = get_prev_trading_day(d)
        have = {x["symbol"] for x in sb.from_("delivery_data").select("symbol").eq("trade_date", d.isoformat()).in_("symbol", todo).execute().data or []}
        if not set(todo) - have:
            files += 1
            continue
        nse = _bhav_delivery(d)
        if not nse:
            continue
        files += 1
        rows = [{"trade_date": d.isoformat(), "symbol": s, **nse[s]} for s in todo if s not in have and s in nse]
        if rows:
            sb.from_("delivery_data").upsert(rows, on_conflict="trade_date,symbol", ignore_duplicates=True).execute()
            deliv += len(rows)
    if files < sessions - 2:
        done = []
    if done:
        sb.from_("job_status").upsert({"job_name": "new_fno_past", "status": "success", "detail": ",".join(sorted((seen & set(new)) | set(done)))[:500],
                                       "last_run_at": __import__("datetime").datetime.utcnow().isoformat() + "+00:00", "records_count": added + deliv}).execute()
    print(f"[new_fno] past data: {added} older bars, {deliv} delivery rows, {files}/{sessions} NSE files; finished: {done}")
    return done


def fill_year(sb, kite=None):
    """Jan 1 2027: 84 stocks held about 9 months of daily bars, so their 52-week high was blank and would soon have been a 9-month high.
    Adds the older days up to a year. Stored bars are never changed. Zerodha's old prices are first compared with ours on the days both
    hold; a stock where they differ (a split or bonus on one side only) is left out and named. Runs outside market hours."""
    import time
    from datetime import datetime
    import pytz
    from utils.market_calendar import is_trading_day
    now = datetime.now(pytz.timezone("Asia/Kolkata"))
    today = now.date()
    if is_trading_day(today) and 540 <= now.hour * 60 + now.minute < 960:
        return None
    names, lo = _tracked(), 0
    full = set()  # stocks with a bar from a year ago
    while True:
        b = sb.from_("spot_daily_bars").select("symbol").gte("trade_date", (today - timedelta(days=372)).isoformat()) \
            .lte("trade_date", (today - timedelta(days=358)).isoformat()).order("id").range(lo, lo + 999).execute().data or []
        full |= {r["symbol"] for r in b}
        if len(b) < 1000:
            break
        lo += 1000
    r = sb.from_("job_status").select("detail").eq("job_name", "bars_year").limit(1).execute().data or []
    settled = {x for x in str((r[0].get("detail") if r else "") or "").split(",") if x}  # listed under a year ago, or prices differ
    todo = [s for s in names if s not in full and s not in settled]
    if not todo:
        return {"todo": 0}
    if len(full) < 50:
        print("[bars_year] our own bars could not be read properly; nothing done")
        return None
    from api.spot_volume_scanner import _get_instrument_tokens
    if kite is None:
        from services.kite_auth import get_historical_kite_client
        kite = get_historical_kite_client()
    tokens = _get_instrument_tokens(kite, todo)
    start, added, filled, young, differ, failed = today - timedelta(days=372), 0, [], [], [], []
    for s in todo:
        try:
            own = sb.from_("spot_daily_bars").select("trade_date,close").eq("symbol", s).order("trade_date").limit(6).execute().data or []
            if s not in tokens or len(own) < 3:
                failed.append(s)
                continue
            ours = {str(x["trade_date"])[:10]: float(x["close"]) for x in own}
            first, upto = min(ours), max(ours)
            time.sleep(0.35)
            c = {str(x["date"])[:10]: x for x in kite.historical_data(instrument_token=tokens[s], from_date=start.isoformat(), to_date=upto,
                                                                    interval="day", continuous=False, oi=False)}
            both = [d for d in ours if d in c and ours[d] > 0]
            if len(both) < 3:
                failed.append(s)
                continue
            if any(abs(float(c[d]["close"]) / ours[d] - 1) > 0.02 for d in both):
                differ.append(s)
                continue
            rows = [{"symbol": s, "trade_date": d, "open": float(x["open"]), "high": float(x["high"]), "low": float(x["low"]),
                     "close": float(x["close"]), "volume": int(x.get("volume", 0))} for d, x in sorted(c.items()) if d < first]
            if rows:
                sb.table("spot_daily_bars").upsert(rows, on_conflict="symbol,trade_date", ignore_duplicates=True).execute()
                added += len(rows)
                filled.append(s)
            if min([*c, first]) > (today - timedelta(days=358)).isoformat():
                young.append(s)
        except Exception as e:
            print(f"[bars_year] {s}: {e}")
            failed.append(s)
            if len(failed) > 10 and not filled:
                break  # the history login is not there
    if filled or young or differ:
        sb.from_("job_status").upsert({"job_name": "bars_year", "status": "success" if not (differ or failed) else "partial",
                                       "detail": ",".join(sorted(settled | set(young) | set(differ))), "last_run_at": datetime.now(pytz.utc).isoformat(),
                                       "records_count": added}).execute()
    out = {"todo": len(todo), "filled": len(filled), "bars": added, "listed_under_a_year": young, "prices_differ": differ, "not_done": failed}
    print(f"[bars_year] {out}")
    return out
