import os, sys, re
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Response, HTTPException, Body
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from apscheduler.schedulers.background import BackgroundScheduler
import uvicorn, sys, time
from commoditynova.mcx_scheduler import start_mcx_scheduler
from commoditynova.mcx_router import router as mcx_router
from utils.db import get_supabase
from commoditynova.mcx_oi_map_router import router as mcx_oi_map_router
from api.daily_oi_summary import compute_daily_summary


INDICES = ["NIFTY","BANKNIFTY","FINNIFTY","MIDCPNIFTY","SENSEX"]
# BUG FIX (Aug 27 2026): TOP30 was a hardcoded, independently-maintained
# copy of the symbol list -- this is the list that actually drives the
# live options-chain capture loop (INDICES + TOP30), so every time a new
# batch of symbols got added elsewhere (iv_analysis.py, STOCK_NSE_MAP,
# etc.) but this specific list got missed, those new symbols silently
# got ZERO options data captured, even though futures/CMP capture for
# them worked fine (that part correctly reads from the canonical list).
# This has happened before -- see the old comment below, kept for
# history -- and happened again with today's 21-symbol addition (PNB,
# SIEMENS, and 19 others had zero CE/PE rows captured all day as a
# result). Now derived from the single canonical list so it can't drift
# out of sync again.
#   Old comment (Jul 18 2026): "expansion — added to backfill.py/
#   positional_radar.py/iv_analysis.py but missed here, capping live
#   capture at 80 symbols instead of 100"
from api.iv_analysis import SYMBOLS as _ALL_SYMBOLS
# BUG FIX (Oct 10 2026): was excluding its own separately-hardcoded
# ("NIFTY", "BANKNIFTY", "FINNIFTY") tuple instead of the INDICES list
# defined two lines above -- the exact drift risk the Aug 27 fix above was
# trying to close. Adding MIDCPNIFTY to INDICES without also catching this
# tuple would have silently left it tracked as if it were a STOCK (wrong
# spot symbol, wrong strike interval). Now derives from INDICES directly.
TOP30 = [s for s in _ALL_SYMBOLS if s not in INDICES]
INDEX_NSE_MAP = {"NIFTY":"NSE:NIFTY 50","BANKNIFTY":"NSE:NIFTY BANK","FINNIFTY":"NSE:NIFTY FIN SERVICE","MIDCPNIFTY":"NSE:NIFTY MID SELECT","SENSEX":"BSE:SENSEX"}
STOCK_NSE_MAP = {s: f"NSE:{s}" for s in TOP30}
# BUG FIX (Sep 12 2026): this was an independently hardcoded dict (same
# class of bug flagged in the TOP30 comment above -- it happened again:
# the Sep 2026 63-symbol batch landed in iv_analysis.py/TOP30 but not
# here, so those symbols would have gotten zero CMP/CAS capture despite
# options-chain capture working fine for them). Every existing entry
# followed the same "NSE:" + symbol pattern with no exceptions, so this
# is now generated from the single canonical list instead of duplicated.

# CMP cache — updated each capture cycle, used for ATM-centered selection
_last_cmp: dict = {}

def run_full_capture():
    global _last_cmp
    if os.getenv("CAPTURE_ENABLED", "false").lower() != "true":
        return
    from dotenv import load_dotenv
    from datetime import datetime, timezone, timedelta
    ist = timezone(timedelta(hours=5, minutes=30))
    now = datetime.now(ist)
    from utils.market_calendar import is_trading_day, is_special_session
    if not is_special_session(now):   # Nov 8 2026: Muhurat session is allowed through
        if now.weekday() >= 5: return
        if not is_trading_day(now.date()): return
        if not (9 <= now.hour <= 15): return
        if now.hour == 9 and now.minute < 15: return
    # BUG FIX (Aug 3 2026): SEBI's Closing Auction Session (CAS) goes live
    # today. F&O contracts (futures & options) now trade until 3:40 PM,
    # not 3:30 PM — this cutoff was silently dropping the last 10 minutes
    # of every trading day's OI/volume capture. Extended to match.
    if now.hour == 15 and now.minute > 40: return
    print(f"[CAPTURE] Auto-capture at {now.strftime('%H:%M:%S')}...")
    try:
        from services.kite_auth import get_kite_client
        from utils.db import get_supabase
        kite = get_kite_client()
        supabase = get_supabase()
        timestamp = now.astimezone(timezone.utc).isoformat()
        records = []
        cmp_records = []

        try:
            idx_quotes = kite.quote(list(INDEX_NSE_MAP.values()))
            for sym, key in INDEX_NSE_MAP.items():
                q = idx_quotes.get(key, {})
                price = q.get("last_price", 0)
                if price:
                    cmp_records.append({
                        "timestamp": timestamp, "symbol": sym, "cmp": float(price),
                        "volume": int(q.get("volume", 0)),
                    })
                    _last_cmp[sym] = float(price)
        except Exception as e: print(f"  ⚠️ Index CMP: {e}")

        time.sleep(1.05)  # Kite allows one quote call a second
        try:
            stk_quotes = kite.quote(list(STOCK_NSE_MAP.values()))
            for sym, key in STOCK_NSE_MAP.items():
                q = stk_quotes.get(key, {})
                price = q.get("last_price", 0)
                if price:
                    cmp_records.append({
                        "timestamp": timestamp, "symbol": sym, "cmp": float(price),
                        "volume": int(q.get("volume", 0)),
                    })
                    _last_cmp[sym] = float(price)
        except Exception as e: print(f"  ⚠️ Stock CMP: {e}")

        instruments = kite.instruments("NFO")
        # Oct 2026: SENSEX trades on BSE's F&O segment (BFO), not NFO --
        # every other tracked symbol does. Pull that segment's instrument
        # dump too so SENSEX's own options/futures are findable below by
        # the same `i["name"] == symbol` match used for everything else.
        # Best-effort: if this fails, SENSEX just gets skipped this cycle
        # (the `if not found: continue` below already handles that) rather
        # than failing the whole capture run.
        try:
            instruments = instruments + kite.instruments("BFO")
        except Exception as e:
            print(f"  ⚠️ BFO instruments fetch failed (SENSEX capture skipped this cycle): {e}")

        # Dec 26 2026: work out every contract first, then read them ~400 at a time (was one call per symbol).
        from services.capture_quotes import select_contracts, quote_key, quote_in_bundles, build_records
        by_name = {}
        for i in instruments:
            by_name.setdefault(i["name"], []).append(i)
        plan = []
        for symbol in INDICES + TOP30:
            try:
                contracts = select_contracts(by_name.get(symbol, []), symbol, symbol in INDICES, _last_cmp.get(symbol, 0))
                if contracts:
                    plan.append((symbol, symbol in INDICES, contracts))
            except Exception as e:
                print(f"  ❌ {symbol}: {e}")
        quotes, unread, n_calls = quote_in_bundles(kite, [quote_key(i) for _, _, cs in plan for i in cs])
        records, left_out = build_records(plan, quotes, unread, timestamp)
        print(f"  {n_calls} quote calls for {sum(len(p[2]) for p in plan)} contracts" + (f"; left out: {', '.join(left_out)}" if left_out else ""))

        if records:
            # FIX (Sep 26 2026): every scanner picks "the latest snapshot" by
            # looking at NIFTY's newest timestamp. NIFTY used to be written
            # FIRST, so a write cut short part-way (or a reader arriving
            # mid-write) exposed a snapshot holding only some of the ~213
            # stocks -- IV and other pages then showed a fraction of them.
            # Now NIFTY goes LAST, each batch is retried, and if the snapshot
            # still cannot be completed its partial rows are removed. A
            # snapshot therefore only becomes "latest" once it is complete.
            records.sort(key=lambda r: r["symbol"] == "NIFTY")  # stable: NIFTY last
            _snapshot_ok = True
            for i in range(0, len(records), 500):
                _batch = records[i:i+500]
                for _attempt in range(3):
                    try:
                        supabase.table("oi_snapshots").insert(_batch).execute()
                        break
                    except Exception as _be:
                        print(f"  ⚠️ oi_snapshots batch {i//500} attempt {_attempt+1} failed: {_be}")
                        if _attempt == 2:
                            _snapshot_ok = False
                        else:
                            time.sleep(1.5)
                if not _snapshot_ok:
                    break
            if not _snapshot_ok:
                print("  ❌ Snapshot incomplete - removing its partial rows")
                try:
                    supabase.table("oi_snapshots").delete().eq("timestamp", timestamp).execute()
                except Exception as _de:
                    print(f"  ⚠️ Could not remove partial snapshot: {_de}")
        if cmp_records:
            supabase.table("cmp_prices").insert(cmp_records).execute()
        print(f"  ✅ Saved {len(records)} OI + {len(cmp_records)} CMP records")

        try:
            from services.alert_engine import run_alert_check
            run_alert_check()
        except Exception as ae:
            print(f"  ⚠️ Alert engine error: {ae}")

        try:
            from api.fresh_build_tracker import capture_fresh_build_signals
            capture_fresh_build_signals(supabase)
        except Exception as fbe:
            print(f"  ⚠️ Fresh Build tracker error: {fbe}")

        try:
            from api.cpr import update_cpr_status
            update_cpr_status()
        except Exception as ce:
            print(f"  ⚠️ CPR status update error: {ce}")

    except Exception as e:
        print(f"  ❌ Capture failed: {e}")


scheduler = BackgroundScheduler(
    job_defaults={"misfire_grace_time": 300}
)

def keepalive_ping():
    try:
        import requests
        requests.get("https://greeknova-backend-production.up.railway.app/health", timeout=5)
        print("💓 Keepalive ping sent")
    except Exception as e:
        print(f"⚠️ Keepalive failed: {e}")

def _record_job_status(supabase, job_name, status, detail=None, records_count=None):
    """Lightweight job-run tracker so a silent/failed background job shows up
    somewhere other than scrolling Railway logs -- see /admin/job-status.
    Best-effort: never let a logging failure break the caller."""
    try:
        import pytz
        from datetime import datetime
        supabase.from_("job_status").upsert({
            "job_name": job_name,
            "last_run_at": datetime.now(pytz.utc).isoformat(),
            "status": status,
            "detail": (str(detail)[:500] if detail is not None else None),
            "records_count": records_count,
        }).execute()
    except Exception as log_e:
        print(f"[JobStatus] Failed to record status for {job_name}: {log_e}")

def fetch_delivery_data():
    """Fetch today's delivery data from NSE bhav copy after market close."""
    import pytz, zipfile, io, requests
    from datetime import datetime
    ist = pytz.timezone('Asia/Kolkata')
    today = datetime.now(ist).date()
    if today.weekday() >= 5:
        return
    from utils.market_calendar import is_trading_day
    if not is_trading_day(today):
        return
    try:
        from utils.db import get_supabase
        supabase = get_supabase()
        # Check if already fetched
        # Note: removed early-exit-if-exists check — upsert is safe to re-run,
        # and this was blocking legitimate refetches when a partial/stale row existed.
        # BUG FIX (Aug 26 2026): was a hardcoded, independently-maintained
        # copy of the symbol list that had drifted out of sync -- still had
        # retired names (LTIM, ESCORTS, UBL, IRCTC) and, critically, still
        # said "ZOMATO" instead of "ETERNAL" after that rename, meaning
        # ETERNAL's delivery data was silently excluded here even though
        # NSE's own daily file lists it under the new name. Now imports the
        # same canonical list everywhere else uses, so this can't drift
        # again and automatically picks up future additions.
        from api.iv_analysis import SYMBOLS
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "*/*",
            "Referer": "https://www.nseindia.com/",
        }
        date_str = today.strftime('%d%m%Y')
        # Correct NSE report: "Full Bhav Data" — the older CM bhavcopy URL had NO
        # delivery columns at all (it's the F&O-style unified file), which caused
        # every fetch to silently fail via a blank StopIteration error. This URL
        # is the genuine cash-market report that actually contains DELIV_QTY/DELIV_PER.
        url = f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{date_str}.csv"
        res = requests.get(url, headers=headers, timeout=15)
        if res.status_code != 200:
            print(f"[Delivery] HTTP {res.status_code} for {today}")
            _record_job_status(supabase, "delivery_bhavcopy_fetch", "error", f"HTTP {res.status_code}")
            return
        content = res.text
        lines = content.strip().split('\n')
        header = [h.strip() for h in lines[0].split(',')]
        sym_idx = next((i for i,h in enumerate(header) if h == 'SYMBOL'), None)
        trd_idx = next((i for i,h in enumerate(header) if h == 'TTL_TRD_QNTY'), None)
        del_idx = next((i for i,h in enumerate(header) if h == 'DELIV_QTY'), None)
        del_pct_idx = next((i for i,h in enumerate(header) if h == 'DELIV_PER'), None)
        series_idx = next((i for i,h in enumerate(header) if h == 'SERIES'), None)
        if sym_idx is None or trd_idx is None or del_idx is None:
            print(f"[Delivery] Column not found in header: {header}")
            _record_job_status(supabase, "delivery_bhavcopy_fetch", "error", f"Missing expected column in header: {header[:10]}")
            return
        records = []
        for line in lines[1:]:
            parts = [p.strip().strip('"') for p in line.split(',')]
            if len(parts) <= max(sym_idx, trd_idx, del_idx): continue
            sym = parts[sym_idx].upper()
            if sym not in SYMBOLS: continue
            if series_idx and parts[series_idx].strip() not in ('EQ','BE','BZ'): continue
            try:
                traded = int(float(parts[trd_idx] or 0))
                deliv = int(float(parts[del_idx] or 0))
                pct = float(parts[del_pct_idx] or 0) if del_pct_idx else (round(deliv/traded*100,2) if traded>0 else 0)
                records.append({"trade_date": today.isoformat(), "symbol": sym, "traded_qty": traded, "deliverable_qty": deliv, "delivery_pct": pct})
            except: continue
        if records:
            for i in range(0, len(records), 100):
                supabase.from_("delivery_data").upsert(records[i:i+100]).execute()
            print(f"[Delivery] ✅ {today} — {len(records)} stocks saved")
            _record_job_status(supabase, "delivery_bhavcopy_fetch", "success", f"{today}", len(records))
        else:
            print(f"[Delivery] ⚠️ {today} — no matching symbols")
            _record_job_status(supabase, "delivery_bhavcopy_fetch", "error", f"{today} — parsed file but no matching symbols", 0)
    except Exception as e:
        print(f"[Delivery] ❌ {e}")
        try:
            _record_job_status(supabase, "delivery_bhavcopy_fetch", "error", str(e))
        except Exception:
            pass  # supabase itself may be what failed to init

@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── Login on startup ───────────────────────────────────────────────────
    # FIX (Oct 24 2026): this used to call auto_login() synchronously here,
    # which retries 3x with a 30s backoff on failure (~90-100s total). When
    # login is actually failing (e.g. Zerodha presenting a CAPTCHA to the
    # scripted login after a password/TOTP rotation), that blocking wait
    # exceeded Railway's startup health-check window, so Railway kept
    # killing and restarting the container before it ever finished starting
    # -- a restart loop that re-ran the same slow, failing login every time
    # and took the whole site down (confirmed: 85-93% error rate while this
    # was happening). Login is NOT a hard prerequisite for the app to start
    # serving -- every endpoint that needs Kite already calls
    # get_kite_client()/auto_login() lazily on its own (see kite_auth.py) --
    # so run it in a background thread, same pattern as the startup capture
    # just below, instead of blocking app startup on it.
    def _startup_login():
        try:
            from services.kite_auth import auto_login
            auto_login()
            print("✅ Startup login successful")
        except Exception as e:
            print(f"⚠️ Startup login failed: {e}")
    import threading as _threading_startup_login
    _threading_startup_login.Thread(target=_startup_login, daemon=True).start()

    # ── Startup capture — runs immediately after login ─────────────────────
    try:
        import threading
        threading.Thread(target=run_full_capture, daemon=True).start()
        print("📸 Startup capture triggered")
    except Exception as e:
        print(f"⚠️ Startup capture failed: {e}")

    # ── Wolves TF cache self-heal (Oct 28 2026) ─────────────────────────────
    # BUG FOUND: wolves_tf_cache (the Daily/Weekly/Monthly ADX/RSI/BB state
    # that /wolves's "Swing Event" rows read) is refreshed by a single
    # once-a-day cron at 15:50 IST (see wolves_tf_cache_refresh below). That
    # cron is wall-clock scheduled on the IN-PROCESS scheduler, so if a
    # deploy restarts the server anywhere in the 15:40-16:00 IST window --
    # which is exactly when same-day post-market bug-fix deploys land per
    # standing policy -- the old process dies before 15:50 and the new one
    # starts after it, silently skipping that whole day's refresh with no
    # catch-up. Confirmed via Supabase: every row in wolves_tf_cache was
    # still stamped updated_at=2026-10-16, 12 days stale, universe-wide --
    # Manish caught it because INDHOTEL's real ADX had crossed 25 live but
    # the frozen Oct 16 cache (23.38) never knew. Fix: on every startup,
    # check the cache's newest computed_date against the most recently
    # completed trading day -- if it's stale, kick off a background
    # refresh_tf_cache() immediately instead of waiting for the next lucky
    # 15:50 window. Self-healing regardless of deploy timing.
    def _wolves_cache_self_heal():
        try:
            from utils.db import get_supabase  # local import: the enclosing function re-imports this name later, which made it an unbound free variable here
            from utils.market_calendar import today_ist, is_trading_day, get_prev_trading_day
            from datetime import datetime as _dt
            import pytz as _pytz

            now_ist = _dt.now(_pytz.timezone("Asia/Kolkata"))
            today = today_ist()
            if is_trading_day(today) and (now_ist.hour, now_ist.minute) >= (15, 50):
                expected_date = today
            else:
                expected_date = get_prev_trading_day(today) if is_trading_day(today) else get_prev_trading_day(today)

            supabase = get_supabase()
            row = supabase.from_("wolves_tf_cache").select("computed_date").order("computed_date", desc=True).limit(1).execute().data
            newest = row[0]["computed_date"] if row else None

            if newest is None or newest < expected_date.isoformat():
                print(f"[WOLVES] Self-heal: tf_cache newest={newest}, expected>={expected_date.isoformat()} -- stale, refreshing now")
                from services.wolves_scanner import refresh_tf_cache
                res = refresh_tf_cache()
                print(f"[WOLVES] Self-heal refresh done: {res}")
            else:
                print(f"[WOLVES] Self-heal: tf_cache is current (newest={newest}), no action needed")
        except Exception as e:
            print(f"[WOLVES] Self-heal check failed: {e}")
    import threading as _threading_wolves_heal
    _threading_wolves_heal.Thread(target=_wolves_cache_self_heal, daemon=True).start()

    # CLEANUP (Aug 7 2026): removed the /positional-radar warm-up here --
    # confirmed both positional_radar_cache (the table) and /positional-radar
    # (the endpoint) are fully orphaned. Positional Intelligence was rebuilt
    # on daily_oi_summary/cmp_prices/cpr_levels/oi_snapshots/delivery_data
    # and never reads this table at all. This was pure daily waste --
    # computing and caching something nobody reads.

    # ── GreekNova jobs (unchanged) ─────────────────────────────────────────
    # Jan 1 2027: on the market clock (9:15:15, 9:20:15 ... 15:40:15). It was "every 5 minutes since the last restart", so the first
    # update of the day came anywhere between 9:15 and 9:19. No hour limit here: the function itself knows the sessions.
    scheduler.add_job(run_full_capture, "cron", minute="*/5", second=15, timezone="Asia/Kolkata", id="full_capture", max_instances=1, coalesce=True)
    def _run_cas_indicative_job():
        try:
            from services.cas_indicative import capture_cas_indicative
            capture_cas_indicative()
        except Exception as e:
            print(f"[CAS] indicative capture job failed: {e}")
    scheduler.add_job(_run_cas_indicative_job, "interval", seconds=3, id="cas_indicative")

    def _run_gamma_exposure_refresh_job():
        try:
            # BUG FIX (Oct 27 2026): this job ran unconditionally every 3
            # minutes with no trading-day/market-hours gate at all -- so on
            # a weekend or a mid-week holiday (e.g. Oct 20 2026), it kept
            # recomputing off the last real snapshot (_resolve_gex_day()
            # rolls back to the last trading day when today has no fresh
            # data) and re-inserting that SAME stale regime into
            # gex_regime_log every single cycle, all day -- hundreds of
            # duplicate rows stamped with a non-trading date, discovered
            # while pulling a week's regime history for a video script
            # (Oct 24/25 weekend and Oct 20 holiday all showed up with full
            # days of "data" that was just Oct 19's close replayed).
            # Same root cause already fixed once in _run_push_checks_job
            # (Oct 2 2026) -- mirroring that exact gate here.
            from utils.market_calendar import is_trading_day
            from datetime import datetime as _dt
            import pytz as _pytz
            _ist = _pytz.timezone("Asia/Kolkata")
            _now = _dt.now(_ist)
            _is_mkt = (
                _now.weekday() < 5
                and is_trading_day(_now.date())
                and (9*60+15) <= (_now.hour*60+_now.minute) <= (15*60+40)
            )
            import services.gamma_exposure as _gx_mod
            # Outside market hours we normally skip, but if the in-memory
            # cache is empty (fresh deploy/restart after close) warm it once
            # -- otherwise every /gamma-squeeze request computes inline (~80s).
            if not _is_mkt and _gx_mod._gex_cache:
                return
            from services.gamma_exposure import refresh_gamma_exposure_cache
            refresh_gamma_exposure_cache()
        except Exception as e:
            print(f"[gamma_exposure] refresh job failed: {e}")
    # Keeps /gamma-squeeze fast: recomputes the ~150-stock scan in the
    # background every 3 minutes so requests just read the cache instead
    # of triggering the (30-85s) computation inline. next_run_time=now
    # kicks off the first run immediately on boot instead of waiting 3 min.
    from datetime import datetime as _gex_job_now
    scheduler.add_job(
        _run_gamma_exposure_refresh_job, "interval", minutes=3,
        id="gamma_exposure_refresh", next_run_time=_gex_job_now.now()
    )
    # Dec 11 2026: personal price alerts -- own job, so the capture/alert jobs are never touched or delayed.
    def _run_price_alert_job():
        try:
            from utils.market_calendar import is_trading_day
            from datetime import datetime as _dt
            import pytz as _pytz
            _n = _dt.now(_pytz.timezone("Asia/Kolkata"))
            if is_trading_day(_n.date()) and (9*60+15) <= (_n.hour*60+_n.minute) <= (15*60+40):
                from api.price_alerts import run_price_alert_check
                run_price_alert_check()
        except Exception as e:
            print(f"[PriceAlerts] job failed: {e}")
    scheduler.add_job(_run_price_alert_job, "interval", minutes=2, id="price_alerts_check", max_instances=1, coalesce=True)
    # Dec 11 2026: keep UOA and Options Jungle warm (default view), so the first visitor after a restart/deploy
    # isn't the one who waits ~2 min. Own job; runs once shortly after boot, then every 4 min in market hours.
    def _run_warm_pages_job():
        try:
            from utils.market_calendar import is_trading_day
            from datetime import datetime as _dt
            import pytz as _pytz
            _n = _dt.now(_pytz.timezone("Asia/Kolkata"))
            _live = is_trading_day(_n.date()) and (9*60+10) <= (_n.hour*60+_n.minute) <= (15*60+45)
            if not _live and getattr(_run_warm_pages_job, "_ran", False):
                return
            _run_warm_pages_job._ran = True
            # the pages ask for the latest available date explicitly (and Jungle's default filters are 5 / 20)
            _d = oi_dates("NIFTY").get("dates") or []
            _latest = max(_d) if _d else None
            uoa(_latest, "all")
            options_jungle(5.0, 20.0, _latest, "all")
        except Exception as e:
            print(f"[WarmPages] job failed: {e}")
    from datetime import datetime as _warm_dt, timedelta as _warm_td
    scheduler.add_job(_run_warm_pages_job, "interval", minutes=4, id="warm_pages", max_instances=1, coalesce=True,
                      next_run_time=_warm_dt.now() + _warm_td(seconds=90))
    # Dec 12 2026: Strike Stealth ELITE push alerts (opt-in per device) -- own job, reads the saved hits only.
    def _run_stealth_push_job():
        try:
            from utils.market_calendar import is_trading_day
            from datetime import datetime as _dt
            import pytz as _pytz
            _n = _dt.now(_pytz.timezone("Asia/Kolkata"))
            if is_trading_day(_n.date()) and (9*60+15) <= (_n.hour*60+_n.minute) <= (15*60+40):
                from services.stealth_push import run_stealth_push_check
                run_stealth_push_check()
        except Exception as e:
            print(f"[StealthPush] job failed: {e}")
    # Dec 12 2026: Day High / Day Low break alerts (opt-in per device) -- own job, reads cmp_prices only.
    def _run_day_break_job():
        try:
            from utils.market_calendar import is_trading_day
            from datetime import datetime as _dt
            import pytz as _pytz
            _n = _dt.now(_pytz.timezone("Asia/Kolkata"))
            if is_trading_day(_n.date()) and (9*60+15) <= (_n.hour*60+_n.minute) <= (15*60+40):
                from services.day_break_push import run_day_break_check
                run_day_break_check()
        except Exception as e:
            print(f"[DayBreak] job failed: {e}")
    scheduler.add_job(_run_day_break_job, "interval", minutes=3, id="day_break_push", max_instances=1, coalesce=True)
    # Dec 12 2026: futures OI build alerts (opt-in per device) -- own job, reads saved snapshots only.
    def _run_fut_oi_job():
        try:
            from utils.market_calendar import is_trading_day
            from datetime import datetime as _dt
            import pytz as _pytz
            _n = _dt.now(_pytz.timezone("Asia/Kolkata"))
            if is_trading_day(_n.date()) and (9*60+20) <= (_n.hour*60+_n.minute) <= (15*60+40):
                from services.fut_oi_push import run_fut_oi_check
                run_fut_oi_check()
        except Exception as e:
            print(f"[FutOI] job failed: {e}")
    scheduler.add_job(_run_fut_oi_job, "interval", minutes=3, id="fut_oi_push", max_instances=1, coalesce=True)
    scheduler.add_job(_run_stealth_push_job, "interval", minutes=2, id="stealth_push", max_instances=1, coalesce=True)
    def _run_push_checks_job():
        try:
            from services.push_checker import run_push_checks
            from utils.db import get_supabase
            from utils.market_calendar import is_trading_day
            from datetime import datetime as _dt
            import pytz as _pytz
            _ist = _pytz.timezone("Asia/Kolkata")
            _now = _dt.now(_ist)
            # BUG FIX (Oct 2 2026): this only ever checked weekday + clock
            # time, never the actual holiday calendar -- so on a market
            # holiday that falls Mon-Fri (e.g. Gandhi Jayanti), it kept
            # running during normal trading hours, found no fresh data (the
            # capture job correctly stays off), and compared against
            # yesterday's last snapshot -- producing fake "OI spike" alerts
            # stamped with today's time out of genuinely stale data.
            # run_full_capture() already guards against this the same way;
            # mirror that here.
            _is_mkt = (
                _now.weekday() < 5
                and is_trading_day(_now.date())
                and (9*60+15) <= (_now.hour*60+_now.minute) <= (15*60+30)
            )
            if _is_mkt:
                run_push_checks(get_supabase())
        except Exception as e:
            print(f"[Push] Scheduled check failed: {e}")
    scheduler.add_job(_run_push_checks_job, "interval", minutes=5, id="push_checks")
    scheduler.add_job(auto_refresh_token, "cron", hour=8, minute=30, timezone="Asia/Kolkata", id="token_refresh")
    for _h, _m in ((8, 10), (8, 30), (8, 45), (9, 0)):
        scheduler.add_job(_login_alert, "cron", args=[f"{_h}{_m:02d}"], hour=_h, minute=_m, timezone="Asia/Kolkata",
                          id=f"kite_login_alert_{_h}{_m:02d}", max_instances=1, coalesce=True, misfire_grace_time=600)

    def _run_fno_universe_refresh_job(after_login=False):
        # Dec 31 2026: this needs the Zerodha login. On 30 and 31 Dec the login came after 8:35, the job gave up for the day and 7 stocks
        # new to F&O (CUPID, GROWW, LENSKART...) were not captured. It now also runs right after the data login and at 8:55 and 9:10.
        # Once the market is open it only ADDS stocks: a capture may be walking the list, and appending to it is safe.
        global _UNIVERSE_DONE
        from datetime import datetime as _udt, timezone as _utz, timedelta as _utd
        _n = _udt.now(_utz(_utd(hours=5, minutes=30)))
        if _UNIVERSE_DONE == _n.date():
            return
        _market = _n.weekday() < 5 and (9, 12) <= (_n.hour, _n.minute) < (15, 45)
        # Re-asks Kite which stocks currently have live F&O contracts and
        # updates SYMBOLS/TOP30/STOCK_NSE_MAP IN PLACE (mutating the same
        # list/dict objects other modules already imported), so a stock
        # NSE drops from F&O -- or a demerger like RAYMOND/TATAMOTORS --
        # falls out of (or a new one falls into) GreekNova's capture
        # universe the same day, with no redeploy needed. Runs 5 min after
        # the daily token refresh so the Kite session is guaranteed fresh.
        try:
            from services.fno_universe import get_live_fno_symbols, INDICES as _fno_indices
            live = get_live_fno_symbols()
            if not live:
                print("[fno_universe] daily refresh got nothing back from Kite — leaving universe unchanged")
                return
            import api.iv_analysis as _iv
            old_set = set(TOP30)
            new_symbols = _fno_indices + live
            if _market:
                _new = [s for s in live if s not in old_set and s not in INDICES]
                STOCK_NSE_MAP.update({s: f"NSE:{s}" for s in _new})
                _iv.SYMBOLS.extend([s for s in _new if s not in _iv.SYMBOLS])
                TOP30.extend(_new)
            else:
                _iv.SYMBOLS[:] = new_symbols
                TOP30[:] = [s for s in new_symbols if s not in INDICES]
                STOCK_NSE_MAP.clear()
                STOCK_NSE_MAP.update({s: f"NSE:{s}" for s in TOP30})
            _UNIVERSE_DONE = _n.date()
            new_set = set(TOP30)
            from services.new_fno import sync_copies
            sync_copies(TOP30)
            added, removed = new_set - old_set, old_set - new_set
            # Nov 12 2026: remember the universe in the database so a restart/redeploy can't drop a new F&O stock
            # (SYRMA, CUB and 4 others were missing 2-9 Nov after the in-memory list reset).
            try:
                from datetime import datetime, timezone, timedelta
                from utils.db import get_supabase as _gs
                _sb = _gs()
                _today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat()
                _rows = [{"symbol": x, "last_seen": _today} for x in TOP30]
                for _i in range(0, len(_rows), 100):
                    _sb.from_("fno_universe_state").upsert(_rows[_i:_i+100], on_conflict="symbol").execute()
                if removed:
                    _sb.from_("fno_universe_state").delete().in_("symbol", sorted(removed)).execute()
            except Exception as _e:
                print(f"[fno_universe] could not save universe: {_e}")
            print(f"[fno_universe] daily refresh: {len(TOP30)} stocks tracked "
                  f"(+{len(added)}/-{len(removed)})"
                  + (f" added={sorted(added)}" if added else "")
                  + (f" removed={sorted(removed)}" if removed else ""))
            _record_job_status(get_supabase(), "fno_universe", "success", detail=_n.date().isoformat(), records_count=len(TOP30))
            if added:
                _run_spot_bars_heal_job()  # price history of a new stock, if the history login is there
        except Exception as e:
            print(f"[fno_universe] daily refresh job failed: {e}")
    for _h, _m in ((8, 35), (8, 55), (9, 10)):
        scheduler.add_job(_run_fno_universe_refresh_job, "cron", hour=_h, minute=_m, timezone="Asia/Kolkata",
                          id="fno_universe_refresh" if _h == 8 and _m == 35 else f"fno_universe_refresh_{_h}{_m:02d}")
    global _after_data_login_jobs
    _after_data_login_jobs = [_run_fno_universe_refresh_job, lambda after_login=True: _run_lot_size_refresh_job()]

    def _after_restart():
        # A restart later in the day: the login is already there, so catch up on the same work once
        import time as _t
        _t.sleep(75)
        from services.kite_auth import get_token_from_supabase
        if get_token_from_supabase():
            _after_data_login()
        try:
            from services.new_fno import night_catch_up
            night_catch_up(get_supabase())
            _run_spot_bars_heal_job()
        except Exception as e:
            print(f"[new_fno] catch-up after the restart failed: {e}")
    import threading as _thr
    _thr.Thread(target=_after_restart, daemon=True).start()

    def _restore_saved_fno_universe():
        # Nov 12 2026: add back any stock the daily refresh saw in the last 7 days but the startup list lacks.
        try:
            from datetime import datetime, timezone, timedelta
            from utils.db import get_supabase as _gs
            import api.iv_analysis as _iv
            _cut = (datetime.now(timezone(timedelta(hours=5, minutes=30))).date() - timedelta(days=7)).isoformat()
            _saved = _gs().from_("fno_universe_state").select("symbol").gte("last_seen", _cut).limit(1000).execute().data or []
            _missing = sorted({r["symbol"] for r in _saved} - set(TOP30) - set(INDICES))
            if _missing:
                TOP30.extend(_missing)
                _iv.SYMBOLS.extend([m for m in _missing if m not in _iv.SYMBOLS])
                STOCK_NSE_MAP.update({m: f"NSE:{m}" for m in _missing})
            from services.new_fno import sync_copies
            sync_copies(TOP30)
            print(f"[fno_universe] restored {len(_missing)} saved stocks at startup: {_missing}")
        except Exception as _e:
            print(f"[fno_universe] restore failed (using startup list): {_e}")
    _restore_saved_fno_universe()

    # Nov 12 2026: one-off history backfill for stocks that were missing days. Does nothing unless the
    # FUT_BACKFILL variable is set: "dry" = log only, "write" = write. Remove the variable after use.
    _fb_mode = os.getenv("FUT_BACKFILL", "").strip().lower()
    if _fb_mode in ("dry", "write"):
        def _run_fut_backfill():
            try:
                import time as _t
                _t.sleep(90)
                from services.fut_history_backfill import run_fut_history_backfill
                from utils.db import get_supabase as _gs
                from datetime import datetime as _dt, timezone as _tz, timedelta as _td
                _today_ist = (_dt.now(_tz.utc) + _td(hours=5, minutes=30)).date().isoformat()
                run_fut_history_backfill(_gs(), end=_today_ist, dry_run=(_fb_mode != "write"))
            except Exception as _e:
                import traceback; traceback.print_exc()
                print(f"[fut_backfill] failed: {_e}")
        import threading as _th
        _th.Thread(target=_run_fut_backfill, daemon=True).start()

    # Nov 13 2026: replace live-feed closing futures OI with NSE's final figures. Inert unless FUT_OI_FINAL is
    # "dry" (log only) or "write". Remove the variable after use.
    _fo_mode = os.getenv("FUT_OI_FINAL", "").strip().lower()
    if _fo_mode in ("dry", "write"):
        def _run_fut_oi_final():
            try:
                import time as _t
                _t.sleep(90)
                from services.fut_oi_final import run_fut_oi_final
                from utils.db import get_supabase as _gs2
                run_fut_oi_final(_gs2(), start=os.getenv("FUT_OI_FINAL_START", "2026-10-14"), dry_run=(_fo_mode != "write"))
                if _fo_mode == "write":
                    # Nov 20 2026: drop every saved/in-memory copy of the old numbers so screens rebuild from the corrected rows.
                    from services.fut_oi_final import refresh_eod_caches
                    refresh_eod_caches(_gs2())
            except Exception as _e:
                import traceback; traceback.print_exc()
                print(f"[fut_oi_final] failed: {_e}")
        import threading as _th2
        _th2.Thread(target=_run_fut_oi_final, daemon=True).start()

    def _run_earnings_refresh_job():
        try:
            from services.earnings_calendar import refresh_from_nse
            refresh_from_nse()
        except Exception as e:
            print(f"[earnings] refresh job failed: {e}")
    scheduler.add_job(_run_earnings_refresh_job, "cron", hour=7, minute=50, timezone="Asia/Kolkata", id="earnings_refresh")

    # Candidate Telegram digests (Oct 14 2026) — personal-only, for Manish to
    # watch live before deciding which alert types become permanent/public.
    def _run_premarket_digest_job():
        try:
            from services.alert_engine import send_premarket_digest
            send_premarket_digest()
        except Exception as e:
            print(f"[ALERTS] Pre-market digest job failed: {e}")
    scheduler.add_job(_run_premarket_digest_job, "cron", hour=8, minute=40, timezone="Asia/Kolkata", id="premarket_digest")

    def _run_eod_digest_job():
        try:
            from utils.market_calendar import is_trading_day, today_ist
            if not is_trading_day(today_ist()):
                return
            from services.alert_engine import send_eod_digest
            send_eod_digest()
        except Exception as e:
            print(f"[ALERTS] EOD digest job failed: {e}")
    scheduler.add_job(_run_eod_digest_job, "cron", hour=15, minute=45, timezone="Asia/Kolkata", id="eod_digest")

    def _run_wolves_tf_cache_job():
        """Daily 15:50 IST (after close): refreshes the Daily/Weekly/Monthly
        ADX-cross cache (wolves_tf_cache) that the live ticks below read all
        through the next trading day, instead of each live tick re-fetching
        years of daily history for every symbol (the v1 design, which was
        too slow to run live -- an 8+ minute single scan)."""
        try:
            from utils.market_calendar import is_trading_day, today_ist
            if not is_trading_day(today_ist()):
                return
            from services.wolves_scanner import refresh_tf_cache
            res = refresh_tf_cache()
            print(f"[WOLVES] TF cache refresh: {res}")
        except Exception as e:
            print(f"[WOLVES] TF cache refresh job failed: {e}")
    scheduler.add_job(_run_wolves_tf_cache_job, "cron", hour=15, minute=50, timezone="Asia/Kolkata", id="wolves_tf_cache_refresh")

    def _run_wolves_live_tick_job():
        """Every 5 min, 9:15-15:35 IST: the live Wolves tick -- hourly
        candles only (fast, one Kite call/symbol), combined with the cached
        Daily/Weekly/Monthly ADX-cross state. Self-gates to market hours
        since the cron fires a bit wider than that to keep the schedule
        simple."""
        try:
            from utils.market_calendar import is_trading_day, today_ist, is_special_session
            from datetime import datetime as _dt
            import pytz as _pytz
            now = _dt.now(_pytz.timezone("Asia/Kolkata"))
            if not is_special_session(now):
                if not is_trading_day(today_ist()):
                    return
                if not ((9, 15) <= (now.hour, now.minute) <= (15, 35)):
                    return
            from services.wolves_scanner import run_live_tick
            res = run_live_tick()
            print(f"[WOLVES] Live tick: {res}")
        except Exception as e:
            print(f"[WOLVES] Live tick job failed: {e}")
    scheduler.add_job(_run_wolves_live_tick_job, "cron", hour="9-15", minute="*/5", timezone="Asia/Kolkata", id="wolves_live_tick")

    def _run_option_stealth_job():
        """Every 5 min, 9:15-15:35 IST (Oct 31 2026): scan all three Option
        Strike Stealth Buildup windows and persist hits to
        option_stealth_events. Fires 2 min 30 s past each 5-min mark: the
        capture starts at :15 and is saved about 100 s later (Jan 1 2027). Self-gates to trading days/hours."""
        try:
            from utils.market_calendar import is_trading_day, is_special_session, today_ist
            from datetime import datetime as _dt
            import pytz as _pytz
            now = _dt.now(_pytz.timezone("Asia/Kolkata"))
            if not is_special_session(now):   # Nov 8 2026: Muhurat session
                if not is_trading_day(today_ist()):
                    return
                if not ((9, 15) <= (now.hour, now.minute) <= (15, 35)):
                    return
            # Dec 7 2026: the heavy scan runs in its own process so it can't freeze the web server (~30s stall
            # every 5 min = Pulse "Couldn't load live index data"). Falls back to the old in-process run only if
            # the worker process cannot be started at all. Set STEALTH_IN_PROCESS=1 to force the old behaviour.
            _res = None
            if os.environ.get("STEALTH_IN_PROCESS") != "1":
                from services.stealth_worker import run_persist_tick_isolated
                _res = run_persist_tick_isolated(on_full=_stealth_store_full)
            if _res is None:
                from services.option_stealth_buildup import run_persist_tick
                _res = run_persist_tick(get_supabase(), on_full=_stealth_store_full)
            print(f"[OptionStealth] tick: {_res}")
        except Exception as e:
            print(f"[OptionStealth] tick job failed: {e}")
    scheduler.add_job(_run_option_stealth_job, "cron", hour="9-15", minute="2-57/5", second=30, timezone="Asia/Kolkata", id="option_stealth_tick", max_instances=1, coalesce=True)

    def _run_war_zone_log_job():
        """Every 30 min 9:30-15:30 IST (Nov 2 2026): record War Zone stocks (see services/war_zone_log.py)."""
        try:
            from utils.market_calendar import is_trading_day, today_ist
            if not is_trading_day(today_ist()):
                return
            from services.war_zone_log import log_war_zone
            print(f"[WarZoneLog] {log_war_zone(get_supabase())}")
        except Exception as e:
            print(f"[WarZoneLog] job failed: {e}")
    scheduler.add_job(_run_war_zone_log_job, "cron", hour="9-15", minute="30,0", timezone="Asia/Kolkata", id="war_zone_log", max_instances=1, coalesce=True)

    def _run_vix_daily_close_job():
        """Daily 15:40 IST: append today's INDIA VIX close to vix_daily_history.
        (Oct 14 2026) This table was only ever written by the one-off
        /admin/backfill-vix-history endpoint -- nothing kept it current, so
        the VIX page's "Daily close" chart had been stuck at Oct 1 for two
        weeks before Manish noticed. This job is the fix going forward."""
        try:
            from utils.market_calendar import is_trading_day, today_ist
            if not is_trading_day(today_ist()):
                return
            from api.vix_backfill import append_vix_daily_close
            res = append_vix_daily_close(days_back=5)
            print(f"[VIX] Daily close append: {res}")
        except Exception as e:
            print(f"[VIX] Daily close job failed: {e}")
    scheduler.add_job(_run_vix_daily_close_job, "cron", hour=15, minute=40, timezone="Asia/Kolkata", id="vix_daily_close")

    def _heal_spot_bars():
        """Daily 08:50 IST: F&O stocks that joined recently only get one new bar a day from the EOD
        append, so they never had history. Find symbols with too few recent bars and backfill just those."""
        try:
            from datetime import date as _d, timedelta as _td
            from services.kite_auth import get_kite_client
            from api.spot_volume_scanner import backfill_spot_daily_bars
            from api.iv_analysis import SYMBOLS
            sb = get_supabase()
            since = (_d.today() - _td(days=25)).isoformat()
            counts = {}
            lo = 0
            while True:
                res = sb.from_("spot_daily_bars").select("symbol").gte("trade_date", since).range(lo, lo + 999).execute()
                rows = res.data or []
                for r in rows:
                    counts[r["symbol"]] = counts.get(r["symbol"], 0) + 1
                if len(rows) < 1000:
                    break
                lo += 1000
            short = [x for x in SYMBOLS if counts.get(x, 0) < 12]
            if not short:
                print("[spot_bars_heal] all symbols have enough history")
                _record_job_status(sb, "spot_bars_heal", "success", detail="all symbols have enough history")
                return
            print(f"[spot_bars_heal] backfilling {len(short)} symbols: {short[:15]}")
            # Nov 13 2026: history calls need the Trading Bot client; the main session key has no
            # Historical Data permission ("Insufficient permission" every morning). Same as the EOD job.
            try:
                from services.kite_auth import get_historical_kite_client
                _hk = get_historical_kite_client()
            except Exception as _e:
                print(f"[spot_bars_heal] historical client unavailable ({_e}); using main session")
                _hk = get_kite_client()
            _res = backfill_spot_daily_bars(sb, _hk, short, days_back=180)
            _tb = (_res or {}).get("total_bars", 0)
            _record_job_status(sb, "spot_bars_heal", "success" if _tb > 0 else "failed",
                               detail=f"{len(short)} short symbols, {_tb} bars written", records_count=_tb)
        except Exception as e:
            print(f"[spot_bars_heal] failed: {e}")
            try:
                _record_job_status(get_supabase(), "spot_bars_heal", "failed", detail=str(e))
            except Exception:
                pass
    def _run_spot_bars_heal_job():
        _heal_spot_bars()
        try:
            from services.new_fno import fill_past
            fill_past(get_supabase())  # 52-week high and delivery of stocks new to F&O, once per stock
        except Exception as e:
            print(f"[new_fno] past data waits for the next history login: {e}")
        try:
            from services.new_fno import fill_year
            fill_year(get_supabase())
        except Exception as e:
            print(f"[bars_year] waits for the next history login: {e}")
    scheduler.add_job(_run_spot_bars_heal_job, "cron", hour=8, minute=50, timezone="Asia/Kolkata", id="spot_bars_heal")
    from services import trading_bot_login as _tbl
    _tbl.after_login[:] = [_run_spot_bars_heal_job]  # Dec 31 2026: also right after the history login, whenever it comes

    def _add_fno_stocks(names):
        # Only appends: a job may be walking the list
        import api.iv_analysis as _iv
        from services.new_fno import sync_copies
        _new = [x for x in names if x not in TOP30 and x not in INDICES]
        STOCK_NSE_MAP.update({x: f"NSE:{x}" for x in _new})
        _iv.SYMBOLS.extend([x for x in _new if x not in _iv.SYMBOLS])
        TOP30.extend(_new)
        sync_copies(TOP30)

    def _run_lot_size_refresh_job():
        try:
            from services.fno_universe import refresh_lot_sizes
            refresh_lot_sizes()
        except Exception as e:
            print(f"[fno_universe] lot size refresh job failed: {e}")
    from datetime import datetime as _lot_job_now
    # next_run_time=now kicks off an immediate first run on boot/deploy so
    # LOT_SIZES isn't empty until the next 8:40am cron fire; then daily
    # after that, right after the universe refresh.
    scheduler.add_job(
        _run_lot_size_refresh_job, "cron", hour=8, minute=40, timezone="Asia/Kolkata",
        id="lot_size_refresh", next_run_time=_lot_job_now.now()
    )
    def _run_cpr_eod(kind):
        # Dec 28 2026: this also ran on market holidays and wrote our own 5-minute prices over the levels already corrected to NSE's
        # official close (25 Dec: 203 stocks). On a holiday it now only fills in levels that are missing.
        from api import cpr as _c
        from utils.market_calendar import get_next_trading_day, is_trading_day, today_ist
        table = "cpr_levels" if kind == "daily" else "cpr_levels_weekly"
        try:
            d = today_ist()
            if not is_trading_day(d):
                nxt = get_next_trading_day(d).isoformat()
                have = get_supabase().from_(table).select("symbol").eq("trade_date", nxt).limit(500).execute().data or []
                if len({x["symbol"] for x in have}) >= 200:
                    print(f"[CPR] {d} is not a trading day; {kind} levels for {nxt} are kept")
                    return
        except Exception as e:
            print(f"[CPR] holiday check failed ({e}); continuing")
        _c.compute_and_store_cpr() if kind == "daily" else _c.compute_and_store_weekly_monthly_cpr()

    scheduler.add_job(
        _run_cpr_eod, "cron", args=["daily"], hour=16, minute=45, timezone="Asia/Kolkata", id="eod_cpr_compute",
        misfire_grace_time=600
    )
    scheduler.add_job(
        _run_cpr_eod, "cron", args=["weekly"], hour=16, minute=50, timezone="Asia/Kolkata", id="weekly_monthly_cpr_compute",
        misfire_grace_time=600
    )
    scheduler.add_job(keepalive_ping, "interval", minutes=10, id="keepalive")

    def _run_spot_volume_eod():
        try:
            from utils.db import get_supabase
            from api.spot_volume_scanner import append_todays_spot_bar
            try:
                from services.kite_auth import get_historical_kite_client
                kite = get_historical_kite_client()
                print("[SPOT_VOL] Using Trading Bot historical client for EOD bar")
            except Exception as e:
                print(f"[SPOT_VOL] Historical client unavailable ({e}) -- falling back to main session")
                from services.kite_auth import get_kite_client
                kite = get_kite_client()
            append_todays_spot_bar(get_supabase(), kite, list(STOCK_NSE_MAP.keys()))
        except Exception as e:
            print(f"[SPOT_VOL] EOD job failed: {e}")
    scheduler.add_job(
        _run_spot_volume_eod, "cron", hour=16, minute=0, timezone="Asia/Kolkata",
        id="spot_volume_eod", misfire_grace_time=600
    )

    def _run_fut_oi_final_nightly():
        try:
            from services.fut_oi_final import run_fut_oi_final_today
            from utils.db import get_supabase as _gs3
            from datetime import datetime as _d4, timezone as _tz4, timedelta as _td4
            _t = (_d4.now(_tz4.utc) + _td4(hours=5, minutes=30)).date().isoformat()
            try:
                _r = _gs3().from_("job_status").select("detail").eq("job_name", "fut_oi_final").limit(1).execute().data or []
                if _r and (_r[0].get("detail") or "")[:10] == _t:
                    return  # already written tonight; the later retries are only a safety net
            except Exception:
                pass
            _written = run_fut_oi_final_today(_gs3())
            if _written:
                # Marker read by /data-status so the page can say "Final" only when it is true.
                _record_job_status(_gs3(), "fut_oi_final", "success", detail=_written)
            if _written:
                _added = []
                try:
                    from services.new_fno import add_missing_stocks
                    _added = add_missing_stocks(_gs3(), _written, _add_fno_stocks)
                except Exception as e:
                    print(f"[new_fno] list not compared with NSE: {e}")
                try:
                    from services.fut_history_backfill import fill_new_stocks
                    fill_new_stocks(_gs3(), _written)
                except Exception as e:
                    print(f"[fut_backfill] new stocks not filled: {e}")
                if _added:
                    from services.new_fno import complete_new_stocks, tell_owner
                    try:
                        complete_new_stocks(_gs3(), _written, _added, heal=_run_spot_bars_heal_job)
                    except Exception as e:
                        print(f"[new_fno] not everything could be filled: {e}")
                    try:
                        tell_owner(_gs3(), _written, _added)
                    except Exception as e:
                        print(f"[new_fno] message not sent: {e}")
                from services.fut_oi_final import refresh_eod_caches
                refresh_eod_caches(_gs3())
        except Exception as e:
            print(f"[fut_oi_final] nightly job failed: {e}")
    # NSE publishes the F&O file in the evening, at a different time every day. Dec 30 2026: it was not out at 19:15 and the next try
    # was only at 20:30, so members waited over an hour. Now a small check every 15 minutes or so; it stops once the file is written.
    # The times keep clear of 19:30 / 21:30 (official closes) and 20:45 (evening check), which write the same rows.
    for _h, _m in ((18, 45), (19, 0), (19, 15), (19, 40), (19, 55), (20, 10), (20, 25), (21, 0), (21, 15), (21, 45), (22, 0), (22, 30)):
        _id = f"fut_oi_final_{_h}{_m:02d}"
        scheduler.add_job(_run_fut_oi_final_nightly, "cron", hour=_h, minute=_m, timezone="Asia/Kolkata",
                          id=_id, misfire_grace_time=900)

    def _run_bars_final_nightly():
        try:
            from services.bars_final import run_bars_final_today
            from utils.db import get_supabase as _gs6
            from datetime import datetime as _d6, timezone as _tz6, timedelta as _td6
            _t = (_d6.now(_tz6.utc) + _td6(hours=5, minutes=30)).date().isoformat()
            try:
                _r = _gs6().from_("job_status").select("detail").eq("job_name", "bars_final").limit(1).execute().data or []
                if _r and (_r[0].get("detail") or "")[:10] == _t:
                    return  # already done tonight; later tries are a safety net
            except Exception:
                pass
            _w = run_bars_final_today(_gs6())
            if _w:
                _record_job_status(_gs6(), "bars_final", "success", detail=_w)
                # Dec 19 2026: official close is in; fix the summary + next-day CPR for stocks whose 15:36 price was off
                try:
                    from services.official_close_sync import sync_official_close
                    _sr = sync_official_close(_gs6(), _w)
                    print(f"[official_close_sync] {_sr}")
                except Exception as _e7:
                    print(f"[official_close_sync] failed: {_e7}")
                try:
                    from services.new_fno import fill_daily_cpr
                    fill_daily_cpr(_gs6(), _w)  # stocks that were not captured live today
                except Exception as _e9:
                    print(f"[new_fno] next-day CPR not completed: {_e9}")
                # Dec 23 2026: closes are final now -> rebuild the saved copies (expiry-week Positional moves to today here)
                try:
                    from services.fut_oi_final import refresh_eod_caches
                    refresh_eod_caches(_gs6())
                except Exception as _e8:
                    print(f"[bars_final] cache refresh failed: {_e8}")
        except Exception as e:
            print(f"[bars_final] nightly job failed: {e}")
    # NSE's cash file is out by evening; two tries so a late file is still picked up.
    for _h, _m, _id in ((19, 30, "bars_final_1"), (21, 30, "bars_final_2")):
        scheduler.add_job(_run_bars_final_nightly, "cron", hour=_h, minute=_m, timezone="Asia/Kolkata",
                          id=_id, misfire_grace_time=900)

    def _run_data_quality(kind):
        try:
            from services.data_quality import run_data_quality
            from utils.db import get_supabase as _gs5
            run_data_quality(_gs5(), kind=kind)
        except Exception as e:
            print(f"[data_quality] {kind} run failed: {e}")
    for _k, _h, _m in (("early", 8, 5), ("evening", 20, 45), ("morning", 9, 5), ("preopen", 9, 8), ("open", 9, 22), ("live", 9, 45)):
        scheduler.add_job(_run_data_quality, "cron", args=[_k], hour=_h, minute=_m, timezone="Asia/Kolkata",
                          id=f"data_quality_{_k}", misfire_grace_time=900)

    def _run_trading_bot_reminder():
        try:
            from utils.market_calendar import is_trading_day, today_ist
            if is_trading_day(today_ist()):
                from services.trading_bot_login import remind
                remind(get_supabase())
        except Exception as e:
            print(f"[trading_bot] reminder failed: {e}")
    scheduler.add_job(_run_trading_bot_reminder, "cron", hour=15, minute=20, timezone="Asia/Kolkata", id="trading_bot_reminder", misfire_grace_time=300)

    def _run_split_check():
        # Dec 28 2026: after the pre-open Zerodha's previous close is on the exchange's new share size; three tries, one message per stock.
        try:
            from utils.market_calendar import is_trading_day, today_ist
            if is_trading_day(today_ist()):
                from services.corp_actions import detect
                from services.kite_auth import get_kite_client
                detect(get_supabase(), get_kite_client(), today_ist())
        except Exception as e:
            print(f"[corp_actions] check failed: {e}")
    for _h, _m in ((9, 10), (9, 18), (9, 32)):
        scheduler.add_job(_run_split_check, "cron", hour=_h, minute=_m, timezone="Asia/Kolkata", id=f"split_check_{_h}{_m}", misfire_grace_time=300)

    def _run_sector_index_eod():
        try:
            from utils.db import get_supabase
            from services.sector_index_capture import append_todays_sector_index_bar
            try:
                from services.kite_auth import get_historical_kite_client
                kite = get_historical_kite_client()
                print("[SECTOR_IDX] Using Trading Bot historical client for EOD bar")
            except Exception as e:
                print(f"[SECTOR_IDX] Historical client unavailable ({e}) -- falling back to main session")
                from services.kite_auth import get_kite_client
                kite = get_kite_client()
            append_todays_sector_index_bar(get_supabase(), kite)
        except Exception as e:
            print(f"[SECTOR_IDX] EOD job failed: {e}")
    scheduler.add_job(
        _run_sector_index_eod, "cron", hour=16, minute=5, timezone="Asia/Kolkata",
        id="sector_index_eod", misfire_grace_time=600
    )

    def _run_sector_index_live():
        from datetime import datetime, timezone, timedelta
        ist = timezone(timedelta(hours=5, minutes=30))
        now = datetime.now(ist)
        if now.weekday() >= 5: return
        from utils.market_calendar import is_trading_day
        if not is_trading_day(now.date()): return
        if not (9 <= now.hour <= 15): return
        if now.hour == 9 and now.minute < 15: return
        if now.hour == 15 and now.minute > 40: return
        try:
            from services.kite_auth import get_kite_client
            from utils.db import get_supabase
            from services.sector_index_capture import capture_live_sector_index_snapshot
            capture_live_sector_index_snapshot(get_supabase(), get_kite_client())
        except Exception as e:
            print(f"[SECTOR_IDX] Live job failed: {e}")
    scheduler.add_job(
        _run_sector_index_live, "interval", minutes=5,
        id="sector_index_live", misfire_grace_time=120
    )
    # FIX (Aug 8 2026): removed weekly_archive from the in-process
    # scheduler -- see /run-archive-watchdog docstring for the full
    # incident and rationale. Now triggered externally via Railway Cron
    # hitting /run-archive (or /archive-snapshots-now), decoupled from
    # app-process uptime. Schedule: Sun 8PM IST = Sun 14:30 UTC.
    def _run_daily_summary_and_clear_pi_cache():
        # BUG FIX (Aug 10 2026): compute_daily_summary() writes today's
        # daily_oi_summary row (which Stealth Buildup's Volume field
        # depends on), but nothing was clearing Positional Intelligence's
        # 1-hour post-market cache afterward -- so Volume could show
        # missing for up to an hour even after the real data existed.
        # Nov 21 2026: only on trading days. On a weekend or holiday this cron used to recompute the LAST session from
        # raw snapshots and overwrite the corrected NSE final-OI rows that the nightly job had written.
        try:
            from utils.market_calendar import is_trading_day, today_ist
            if not is_trading_day(today_ist()):
                print("[DAILY_OI_SUMMARY] not a trading day; skipped (keeps the final-OI rows)")
                return
        except Exception as e:
            print(f"[DAILY_OI_SUMMARY] calendar check failed ({e}); continuing")
        compute_daily_summary(get_supabase())
        try:
            from api.positional_intelligence import clear_positional_intelligence_cache
            clear_positional_intelligence_cache()
        except Exception as e:
            print(f"[EOD] Positional Intelligence cache clear failed: {e}")

    scheduler.add_job(
        _run_daily_summary_and_clear_pi_cache,
        "cron",
        hour=16, minute=45,
        timezone="Asia/Kolkata",
        id="daily_oi_summary",
        misfire_grace_time=600,
        replace_existing=True
    )

    def _run_sector_daily_job():
        # Nov 20 2026: nightly sector snapshot (history only, not shown to members). Failure-safe.
        try:
            from utils.market_calendar import is_trading_day, today_ist
            d = today_ist()
            if not is_trading_day(d):
                return
            from services.sector_daily import run_sector_daily
            run_sector_daily(get_supabase(), d.isoformat())
        except Exception as e:
            print(f"[SectorDaily] failed: {e}")

    scheduler.add_job(
        _run_sector_daily_job, "cron", hour=17, minute=5, timezone="Asia/Kolkata",
        id="sector_daily", misfire_grace_time=900, replace_existing=True, max_instances=1, coalesce=True
    )

    scheduler.add_job(
        save_eod_signal_log,
        "cron", hour=15, minute=35, timezone="Asia/Kolkata", id="eod_signal_save",
        misfire_grace_time=600
    )

    def _run_strike_iv_capture_job():
        # Oct 8 2026: EOD capture feeding the VRP scanner's per-strike IV
        # percentile (strike_iv_daily table) -- see gamma_exposure.py's
        # capture_strike_iv_daily docstring. Runs just after eod_signal_save
        # so the day's final oi_snapshots tick is captured.
        from services.gamma_exposure import capture_strike_iv_daily
        from services.fno_universe import INDICES as _idx
        for sym in _idx:
            try:
                n = capture_strike_iv_daily(sym)
                print(f"[strike_iv_daily] {sym}: captured {n} strikes")
            except Exception as e:
                print(f"[strike_iv_daily] {sym} capture failed: {e}")

    scheduler.add_job(
        _run_strike_iv_capture_job,
        "cron", hour=15, minute=37, timezone="Asia/Kolkata", id="strike_iv_capture",
        misfire_grace_time=600
    )

    # CLEANUP (Aug 7 2026): removed the radar_cache_refresh scheduled job
    # here -- positional_radar_cache is fully orphaned, nothing reads it.

    scheduler.add_job(
        watchdog_cpr,
        "cron", hour=17, minute=15, timezone="Asia/Kolkata", id="cpr_watchdog",
        misfire_grace_time=600
    )
    # FIX (Aug 8 2026): removed archive_watchdog from the in-process
    # scheduler -- its entire purpose was catching weekly_archive going
    # silent, but living on the same scheduler meant it went down with
    # the exact restart it was supposed to guard against, so it was
    # never actually an independent safety net. Now triggered externally
    # via Railway Cron hitting /run-archive-watchdog. Schedule: Mon 9AM
    # IST = Mon 3:30 AM UTC.
    scheduler.add_job(
        lambda: __import__('api.positional_radar', fromlist=['clear_radar_cache']).clear_radar_cache(),
        "cron", hour=9, minute=0, timezone="Asia/Kolkata", id="daily_radar_cache_clear",
        misfire_grace_time=600
    )
    scheduler.start()

    scheduler.add_job(
        lambda: __import__('api.participant_flow', fromlist=['fetch_and_store_participant_flow']).fetch_and_store_participant_flow(),
        "cron", hour=19, minute=30, timezone="Asia/Kolkata", id="participant_flow_fetch",
        misfire_grace_time=600
    )
    # Dec 2 2026: FII/DII cash-market figures (NSE provisional) for the Participant Flow page.
    # Idempotent and filed under NSE's own date, so repeat runs / early runs are harmless.
    for _h, _m in [(19, 45), (21, 0), (22, 30)]:
        scheduler.add_job(
            lambda: __import__('api.fii_dii_cash', fromlist=['fetch_and_store_fii_dii_cash']).fetch_and_store_fii_dii_cash(),
            "cron", day_of_week="mon-fri", hour=_h, minute=_m, timezone="Asia/Kolkata",
            id=f"fii_dii_cash_fetch_{_h}{_m:02d}", misfire_grace_time=1800
        )
    # Nov 9 2026: end-of-day put/call OI per index+expiry (incl. monthly
    # expiries the 5-min capture skips) -> pcr_daily. Not shown in the UI yet.
    scheduler.add_job(
        lambda: __import__('services.pcr_daily', fromlist=['run_pcr_daily']).run_pcr_daily(),
        "cron", day_of_week="mon-fri", hour=15, minute=40, timezone="Asia/Kolkata", id="pcr_daily_eod",
        misfire_grace_time=1800
    )
    # Nov 11 2026: whole-chain PCR (every strike, nearest 3 expiries) every 10 minutes in market hours.
    scheduler.add_job(
        lambda: __import__('services.pcr_intraday', fromlist=['run_pcr_intraday']).run_pcr_intraday(),
        "cron", day_of_week="mon-fri", hour="9-15", minute="1,11,21,31,41,51", timezone="Asia/Kolkata", id="pcr_intraday",
        misfire_grace_time=120, max_instances=1, coalesce=True
    )
    # Nov 11 2026: re-read saved EOD Stealth rows that froze before the close, against the closing data.
    scheduler.add_job(
        lambda: print(f"[OptionStealth] close refresh job: {__import__('services.option_stealth_buildup', fromlist=['refresh_frozen_at_close']).refresh_frozen_at_close(get_supabase())}"),
        "cron", day_of_week="mon-fri", hour=15, minute=50, timezone="Asia/Kolkata", id="stealth_close_refresh",
        misfire_grace_time=3600
    )
    scheduler.add_job(
        watchdog_participant_flow,
        "cron", hour=20, minute=0, timezone="Asia/Kolkata", id="participant_flow_watchdog",
        misfire_grace_time=600
    )
    for retry_hour in [21, 22, 23, 0]:
        scheduler.add_job(
            watchdog_participant_flow,
            "cron", hour=retry_hour, minute=0, timezone="Asia/Kolkata",
            id=f"participant_flow_retry_{retry_hour}",
            misfire_grace_time=600
        )

    scheduler.add_job(
        fetch_delivery_data,
        "cron", hour=18, minute=30, timezone="Asia/Kolkata", id="delivery_data_fetch",
        misfire_grace_time=600
    )
    for _delivery_hour in [19, 20, 21, 22, 23]:
        scheduler.add_job(
            fetch_delivery_data,
            "cron", hour=_delivery_hour, minute=0, timezone="Asia/Kolkata",
            id=f"delivery_data_retry_{_delivery_hour}",
            misfire_grace_time=600
        )

    # Dec 31 2026: previous MCX closes for the Pre-Market Brief, taken while MCX is still trading (see save_mcx_prev_close)
    def _run_mcx_prev_close():
        try:
            from api.premarket_brief import save_mcx_prev_close
            from utils.db import get_supabase as _gsm
            print(f"[Premarket] MCX previous closes saved: {save_mcx_prev_close(_gsm())}")
        except Exception as e:
            print(f"[Premarket] MCX previous closes not saved: {e}")
    scheduler.add_job(_run_mcx_prev_close, "cron", day_of_week="mon-fri", hour=22, minute=50, timezone="Asia/Kolkata",
                      id="mcx_prev_close", misfire_grace_time=1800)

    # ── CommodityNova scheduler ────────────────────────────────────────────
    try:
        from services.kite_auth import get_kite_client
        from utils.db import get_supabase
        # Jan 2 2027: a restart before the day's Zerodha login (weekend, early morning) used to leave MCX off until the next
        # restart. Its jobs fetch the login themselves each time, so the scheduler can start without one.
        try:
            kite = get_kite_client()
        except Exception as e:
            kite = None
            print(f"[MCX] no Zerodha login yet, scheduler starts anyway: {e}")
        supabase = get_supabase()
        if not os.environ.get("DISABLE_MCX"):
            start_mcx_scheduler(kite, supabase)
            print("✅ CommodityNova MCX scheduler started")
        else:
            print("⏭️ MCX scheduler disabled via DISABLE_MCX env var")
    
    except Exception as e:
        print(f"⚠️ CommodityNova scheduler not started: {e}")
    # ──────────────────────────────────────────────────────────────────────

    print("✅ GreekNova backend started")
    print("📸 Full capture every 5 min during market hours")
    print("🔔 Alert engine: wired into capture cycle")
    print("🎯 ATM-centered strike selection: 25 above + 25 below for indices")
    # Nov 3 2026: pre-fill the homepage caches right after a deploy/restart so the
    # first visitor doesn't pay the 8-30s cold compute (see _short_cache).
    def _warm_homepage_caches():
        import time as _t
        _t.sleep(20)  # let the app finish starting
        for _w in list(_SHORT_CACHE_WARMERS):
            try:
                _w()
            except Exception as _e:
                print(f"[warmup] failed: {_e}")
        try:
            uoa()
        except Exception as _e:
            print(f"[warmup] uoa failed: {_e}")
        print("[warmup] homepage caches warmed")
        # Dec 28 2026: after a restart outside market hours, look once at what the pages show. Log only, no Telegram.
        try:
            from utils.market_calendar import get_prev_trading_day, is_trading_day, today_ist
            from datetime import datetime as _dw, timedelta as _tw, timezone as _zw
            _n = _dw.now(_zw.utc) + _tw(minutes=330)
            _open = is_trading_day(today_ist())
            if not _open or _n.hour >= 20 or _n.hour < 8:
                from services.page_check import run_page_check
                _day = today_ist() if _open else get_prev_trading_day(today_ist())
                _st, _de = run_page_check(get_supabase(), _day, "evening" if not _open or _n.hour >= 20 else "morning")
                print(f"[page_check] after restart: {_st} - {_de}")
        except Exception as _e:
            print(f"[page_check] after restart failed: {_e}")
        try:
            if not _open or _n.hour >= 21 or _n.hour < 8:  # between 16:45 and NSE's final file the page is already a day ahead
                from services.cumulative_check import run_cumulative_check
                _last = today_ist() if _open and _n.hour >= 21 else get_prev_trading_day(today_ist())
                _st, _de = run_cumulative_check(get_supabase(), _last)
                print(f"[cumulative_check] after restart: {_st} - {_de}")
        except Exception as _e:
            print(f"[cumulative_check] after restart failed: {_e}")
        # Dec 30 2026: one-time recalculation of the VRP page's IV history. Market closed only; needs the backup table.
        try:
            if not _open or _n.hour >= 16 or _n.hour < 8:
                from services.strike_iv_rebuild import run as _rebuild_iv
                print(f"[strike_iv_rebuild] {_rebuild_iv(get_supabase())}")
        except Exception as _e:
            print(f"[strike_iv_rebuild] failed: {_e}")
    import threading as _th_warm
    _th_warm.Thread(target=_warm_homepage_caches, daemon=True).start()
    yield
    scheduler.shutdown()

# Dec 22 2026: no public API listing (/openapi.json, /docs, /redoc); scanners used it to find maintenance URLs.
app = FastAPI(title="GreekNova API", version="0.1.0", lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)

# FIX (Oct 24 2026): "index cards load fast, section below takes time" --
# /cpr-scanner, /oi-pulse, /52-week-high and /vol-oi-breakout (which feed
# Sector Performance, Spotlight, Activity Leaders and the Vol+OI Breakout
# card) had no caching at all, unlike /index-data -- every single page load
# recomputed each from scratch against the full F&O universe. Same pattern
# as the /index-data fix: short TTL during live trading hours (so signals
# stay fresh), much longer outside them (the underlying data can't have
# changed since capture only runs during market hours, so there's no reason
# to keep paying the full computation cost on every request).
def _market_hours_now() -> bool:
    from utils.market_calendar import is_trading_day, today_ist
    from datetime import datetime
    import pytz
    ist_now = datetime.now(pytz.timezone("Asia/Kolkata"))
    return is_trading_day(today_ist()) and (9, 15) <= (ist_now.hour, ist_now.minute) <= (15, 30)

def _short_cache(ttl_market: int = 60, ttl_closed: int = 600, max_stale_market: int = 600):
    """Per-process cache for a zero-arg endpoint function, with
    stale-while-revalidate (Nov 3 2026). Before: when the 60s cache expired,
    the ONE visitor who arrived next waited for the full recompute -- 8 to 30
    seconds on /oi-pulse, /cpr-scanner, /52-week-high -- longer than the
    homepage's 8s timeout, so the new Pulse page went blank for seconds
    ("everything goes off and takes seconds to reappear"). Now an expired copy
    is served instantly while a background thread refreshes it. A copy older
    than max_stale_market during live trading is never served (recomputed
    inline instead), so stale data can't linger. Outside market hours the
    underlying data cannot have changed, so any age is fine."""
    import threading
    def decorator(fn):
        state = {"data": None, "time": 0.0, "busy": False}
        lock = threading.Lock()
        def _refresh():
            try:
                result = fn()
                state["data"] = result
                state["time"] = time.time()
            except Exception as e:
                print(f"[short_cache] background refresh of {fn.__name__} failed: {e}")
            finally:
                state["busy"] = False
        def wrapped():
            live = _market_hours_now()
            ttl = ttl_market if live else ttl_closed
            age = time.time() - state["time"]
            if state["data"] is not None:
                if age < ttl:
                    return state["data"]
                if (not live) or age < max_stale_market:
                    if not state["busy"]:
                        state["busy"] = True
                        threading.Thread(target=_refresh, daemon=True).start()
                    return state["data"]
            with lock:  # nothing usable cached: compute once, others wait for it
                if state["data"] is not None and (time.time() - state["time"]) < ttl:
                    return state["data"]
                result = fn()
                state["data"] = result
                state["time"] = time.time()
                return result
        wrapped.__name__ = fn.__name__
        def _warm():
            state["busy"] = True
            _refresh()
        _warm.feed = fn.__name__
        _SHORT_CACHE_WARMERS.append(_warm)
        return wrapped
    return decorator

_SHORT_CACHE_WARMERS: list = []

# Oct 31 2026: /stock-intel used to re-run three MARKET-WIDE scans (UOA, Options
# Jungle, Max Pain) on every request just to pick out one symbol -- ~30s per call,
# which the Pulse Command Centre (8s timeout) mostly couldn't survive. This keeps
# the scan result briefly and, once stale, serves the old copy instantly while a
# background thread refreshes it. Only the very first call after a deploy is slow.
_INTEL_STATE: dict = {}
_INTEL_LOCKS: dict = {}

def _swr_cached(key: str, fn, ttl_market: int = 60, ttl_closed: int = 900):
    import threading
    ttl = ttl_market if _market_hours_now() else ttl_closed
    ent = _INTEL_STATE.get(key)
    if ent and (time.time() - ent["t"]) < ttl:
        return ent["d"]
    if ent:  # stale -> serve it now, refresh behind the scenes
        if not ent.get("busy"):
            ent["busy"] = True
            def _bg():
                try:
                    _INTEL_STATE[key] = {"t": time.time(), "d": fn(), "busy": False}
                except Exception as e:
                    print(f"[stock-intel] background refresh of {key} failed: {e}")
                    ent["busy"] = False
            threading.Thread(target=_bg, daemon=True).start()
        return ent["d"]
    lock = _INTEL_LOCKS.setdefault(key, threading.Lock())
    with lock:  # first ever call: compute once, others wait for it
        ent = _INTEL_STATE.get(key)
        if ent:
            return ent["d"]
        d = fn()
        _INTEL_STATE[key] = {"t": time.time(), "d": d, "busy": False}
        return d

# Access gate (Sep 26 2026) - added BEFORE CORS so CORS stays the outermost layer.
from services.access_gate import install_gate
install_gate(app)

from services.kite_byot import router as kite_byot_router
app.include_router(kite_byot_router, tags=["BYOT"])
from services.earnings_calendar import router as earnings_router
app.include_router(earnings_router, tags=["Earnings"])
from api.price_alerts import router as price_alerts_router
app.include_router(price_alerts_router, tags=["PriceAlerts"])
from api.reality_check import router as reality_check_router   # preview, owner only
app.include_router(reality_check_router, tags=["RealityCheck"])

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://localhost:3001",
        "http://127.0.0.1:3000",
        "https://greeknova-frontend.vercel.app",
        "https://app.greeknova.com",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/")
def root(): return {"status": "GreekNova API running", "version": "0.1.0"}

@app.get("/health")
def health(): return {"status": "ok"}

# TEMP DEBUG (Sep 17 2026) -- audit endpoint to dump the true live F&O
# universe for reconciling it against the frontend/sector-map lists.
# Safe to delete after the audit is done.
@app.get("/admin/sector-daily/backfill")
def admin_sector_daily_backfill(start: str = "2026-10-30", end: str = None):
    """One-off: build sector_daily rows for past trading days (Strike Stealth history starts 30 Oct 2026)."""
    from datetime import datetime as _d, timedelta as _td
    from utils.market_calendar import is_trading_day, today_ist
    from services.sector_daily import run_sector_daily
    d = _d.strptime(start, "%Y-%m-%d").date()
    e = _d.strptime(end, "%Y-%m-%d").date() if end else today_ist()
    done = []
    while d <= e:
        if d.weekday() < 5 and is_trading_day(d):
            try:
                done.append({"date": d.isoformat(), "rows": run_sector_daily(get_supabase(), d.isoformat())})
            except Exception as ex:
                done.append({"date": d.isoformat(), "error": str(ex)})
        d += _td(days=1)
    return {"days": done}


@app.get("/admin/live-symbols-debug")
def live_symbols_debug():
    from api.iv_analysis import SYMBOLS
    from services.fno_universe import INDICES
    stocks = sorted(s for s in SYMBOLS if s not in INDICES)
    return {"count": len(stocks), "symbols": stocks}

@app.get("/admin/dropped-underlyings-debug")
def dropped_underlyings_debug():
    """TEMP (Sep 17 2026) -- shows what get_live_fno_symbols() is currently
    excluding as "not a real equity", so we can tell real missing stocks
    apart from genuine indices/SGBs/etc. Safe to delete after the audit."""
    from services.fno_universe import get_live_fno_symbols_debug
    stocks, dropped = get_live_fno_symbols_debug()
    return {"stock_count": len(stocks), "dropped_count": len(dropped), "dropped": dropped}

# TEMP DEBUG (Sep 17 2026) -- manually fire the same live-universe refresh
# the 8:35am daily cron runs, but on-demand and outside the boot-time
# login+capture race that was shrinking the tracked universe. Kite session
# is already warm at this point (not competing with startup login), so
# this should get the true, complete list. Safe to delete after the audit.
@app.get("/admin/refresh-fno-universe-debug")
def refresh_fno_universe_debug():
    from services.fno_universe import get_live_fno_symbols, INDICES as _fno_indices
    live = get_live_fno_symbols()
    if not live:
        return {"ok": False, "message": "got nothing back from Kite (still rate-limited or unreachable right now)"}
    import api.iv_analysis as _iv
    old_set = set(TOP30)
    new_symbols = _fno_indices + live
    _iv.SYMBOLS[:] = new_symbols
    TOP30[:] = [s for s in new_symbols if s not in INDICES]
    STOCK_NSE_MAP.clear()
    STOCK_NSE_MAP.update({s: f"NSE:{s}" for s in TOP30})
    new_set = set(TOP30)
    return {
        "ok": True,
        "count": len(TOP30),
        "added": sorted(new_set - old_set),
        "removed": sorted(old_set - new_set),
        "symbols": sorted(TOP30),
    }

@app.get("/capture-now")
def capture_now(): run_full_capture(); return {"status": "capture triggered"}


# ONE-OFF (Sep 12 2026): run_full_capture() correctly gates itself to
# weekdays + trading hours, which is right for the automatic 5-min job --
# but that also means it won't run over a weekend even to just refresh
# CMP. The Sep 2026 63-symbol batch landed in STOCK_NSE_MAP too late for
# Friday's last capture, so those symbols have no CMP row at all right
# now. Kite's quote() endpoint still returns last-traded price outside
# market hours, so this fetches CMP for every symbol (skipping the
# weekday/hours gate) without touching options-chain/OI capture --
# that genuinely has no data for the new symbols until Monday's capture
# runs, and there's no way to backfill history that was never captured.
@app.get("/admin/backfill-cmp")
def backfill_cmp():
    from services.kite_auth import get_kite_client
    from datetime import datetime, timezone
    kite = get_kite_client()
    supabase = get_supabase()
    timestamp = datetime.now(timezone.utc).isoformat()
    cmp_records = []
    errors = []
    try:
        idx_quotes = kite.quote(list(INDEX_NSE_MAP.values()))
        for sym, key in INDEX_NSE_MAP.items():
            q = idx_quotes.get(key, {})
            price = q.get("last_price", 0)
            if price:
                cmp_records.append({
                    "timestamp": timestamp, "symbol": sym, "cmp": float(price),
                    "volume": int(q.get("volume", 0)),
                })
    except Exception as e:
        errors.append(f"index: {e}")
    try:
        stk_quotes = kite.quote(list(STOCK_NSE_MAP.values()))
        for sym, key in STOCK_NSE_MAP.items():
            q = stk_quotes.get(key, {})
            price = q.get("last_price", 0)
            if price:
                cmp_records.append({
                    "timestamp": timestamp, "symbol": sym, "cmp": float(price),
                    "volume": int(q.get("volume", 0)),
                })
    except Exception as e:
        errors.append(f"stocks: {e}")
    if cmp_records:
        for i in range(0, len(cmp_records), 500):
            supabase.table("cmp_prices").insert(cmp_records[i:i+500]).execute()
    return {"status": "done", "records": len(cmp_records), "errors": errors}


@app.get("/cas-indicative")
def cas_indicative(symbol: str = None):
    """Live indicative closing price during the 15:15-15:35 IST Closing
    Auction Session, approximated from Kite market depth (see
    services/cas_indicative.py). Returns the latest snapshot per symbol
    for today's trade date. Optional `symbol` filters to one.
    """
    try:
        from datetime import datetime, timezone, timedelta
        ist = timezone(timedelta(hours=5, minutes=30))
        trade_date = datetime.now(ist).date().isoformat()
        supabase = get_supabase()
        q = supabase.from_("cas_indicative").select("*").eq("trade_date", trade_date)
        if symbol:
            q = q.eq("symbol", symbol.upper())
        rows = q.execute().data or []
        now = datetime.now(ist)
        cas_start = now.replace(hour=15, minute=15, second=0, microsecond=0)
        cas_end = now.replace(hour=15, minute=35, second=0, microsecond=0)
        return {
            "rows": rows,
            "cas_active": cas_start <= now <= cas_end,
            "server_time": now.isoformat(),
        }
    except Exception as e:
        return {"rows": [], "cas_active": False, "error": str(e)}

@app.get("/test-telegram")
def test_telegram():
    """Manual verification trigger (Aug 3 2026) -- added specifically to
    confirm the new Telegram bot token (set via TELEGRAM_BOT_TOKEN env var
    after the old bot was compromised and deleted) actually works
    end-to-end, without waiting for a real alert to fire organically
    during market hours.

    UPDATED (Aug 3 2026): Railway's dashboard log viewer was intermittently
    failing to show fresh log lines during debugging even though curl was
    getting real, correctly-timed responses -- so this now returns full
    diagnostics directly in the HTTP response body instead of relying on
    server-side logs at all. Token is masked (first 6 + last 4 chars only)
    so it's safe to see in a response without re-exposing the full secret."""
    import os, requests
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "5513733966")
    masked = f"{token[:6]}...{token[-4:]}" if len(token) > 10 else "(not set or too short)"
    if not token:
        return {"sent": False, "error": "TELEGRAM_BOT_TOKEN env var is empty/not set on this deployment"}
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": "✅ GreekNova test message"},
            timeout=10,
        )
        return {
            "sent": r.status_code == 200,
            "http_status": r.status_code,
            "telegram_response": r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text,
            "token_used_masked": masked,
            "chat_id_used": chat_id,
        }
    except Exception as e:
        return {"sent": False, "error": str(e), "token_used_masked": masked, "chat_id_used": chat_id}

@app.get("/force-login")
def force_login():
    try:
        from services.kite_auth import auto_login
        kite = auto_login()
        profile = kite.profile()
        return {"status": "success", "user": profile["user_name"]}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.get("/alerts")
def get_alerts(limit: int = 100, since_id: int = None, signal: str = None, symbol: str = None, date: str = None, partial: bool = False):
    """(Aug 26 2026): serves real alert history from alert_log so the
    in-app Alerts panel can catch up on load, rather than depending
    entirely on the live SW->open-tab postMessage relay.

    (Sept 2026): optional `signal` filter (comma-separated signal names) --
    high-volume signal types like OI_SPIKE push everything else out of a
    plain top-100 window within minutes, so a rarer/high-conviction type
    like NEAR_STRIKE_UNWIND needs its own dedicated query to not get
    silently buried before anyone sees it.

    (Oct 2 2026): optional `date` param (YYYY-MM-DD, IST) -- without it this
    always defaulted to TODAY only, for every query including a symbol or
    signal filter. That silently made yesterday's alerts unreachable the
    moment midnight passed (e.g. reviewing a trade the next day, or on a
    market holiday with zero alerts of its own) even though alert_log still
    has them. `date` lets the frontend ask for a specific past day instead."""
    try:
        supabase = get_supabase()
        q = supabase.from_("alert_log").select("*").order("id", desc=True)
        if since_id is not None:
            q = q.gt("id", since_id)
        else:
            from datetime import datetime, timezone, timedelta
            if date:
                try:
                    target = datetime.strptime(date, "%Y-%m-%d")
                except ValueError:
                    target = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
            else:
                target = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
            ist_day_start_utc = target.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5, minutes=30)
            ist_day_end_utc = ist_day_start_utc + timedelta(hours=24)
            q = q.gte("created_at", ist_day_start_utc.isoformat()).lt("created_at", ist_day_end_utc.isoformat())
        if signal:
            signals = [s.strip() for s in signal.split(",") if s.strip()]
            if signals:
                q = q.in_("signal", signals)
        if symbol:
            # A symbol search means "show me everything for this stock today",
            # not "whatever's left of it in the last 100 across all stocks" --
            # a busy morning (hundreds of OI_SPIKE alerts/hour) can push a
            # single symbol's earlier alerts out of a plain top-100 window
            # within minutes, so this bypasses that cap with its own limit.
            # Nov 11 2026: partial names now match too ("KAL" finds KALYANKJIL); the box used to need the exact full symbol,
            # so a partial search returned nothing for past days (the page only searches the full day by symbol).
            import re as _re
            _sym = _re.sub(r"[%_*,()\s]", "", symbol.strip().upper())
            if partial and _sym:
                q = q.ilike("symbol", f"%{_sym}%")
            else:
                q = q.eq("symbol", symbol.strip().upper())
            rows = q.limit(min(limit, 500)).execute().data or []
        else:
            rows = q.limit(min(limit, 200)).execute().data or []
        alerts = [{
            "id":         r["id"],
            "signal":     r.get("signal"),
            "symbol":     r.get("symbol"),
            "strike":     r.get("strike"),
            "optionType": r.get("option_type"),
            "message":    r.get("message"),
            "url":        r.get("url") or "/jungle",
            "receivedAt": r.get("created_at"),
            "score":      r.get("score"),
            "bias":       r.get("bias"),
            "oiPct":      r.get("oi_pct"),
            "volPct":     r.get("vol_pct"),
            "ltp":        r.get("ltp"),
            "spot":       r.get("spot"),
            "direction":  r.get("direction"),
            "strikesAway": r.get("strikes_away"),
        } for r in rows]
        return {"alerts": alerts, "count": len(alerts)}
    except Exception as e:
        return {"alerts": [], "count": 0, "error": str(e)}

@app.get("/alerts/day")
def get_alerts_full_day(date: str = None):
    """Oct 31 2026 (Vinod): every alert for one IST day (no 200-row cap) so the
    Alerts page can offer a complete end-of-day CSV download. Paged in 1000s."""
    try:
        from datetime import datetime, timezone, timedelta
        supabase = get_supabase()
        try:
            target = datetime.strptime(date, "%Y-%m-%d") if date else datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
        except ValueError:
            target = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
        start = target.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=5, minutes=30)
        end = start + timedelta(hours=24)
        out, offset = [], 0
        while offset < 20000:
            rows = supabase.from_("alert_log").select("*") \
                .gte("created_at", start.isoformat()).lt("created_at", end.isoformat()) \
                .order("id").range(offset, offset + 999).execute().data or []
            out.extend(rows)
            if len(rows) < 1000:
                break
            offset += 1000
        alerts = [{
            "id": r["id"], "signal": r.get("signal"), "symbol": r.get("symbol"),
            "strike": r.get("strike"), "optionType": r.get("option_type"),
            "message": r.get("message"), "receivedAt": r.get("created_at"),
            "score": r.get("score"), "bias": r.get("bias"), "oiPct": r.get("oi_pct"),
            "volPct": r.get("vol_pct"), "ltp": r.get("ltp"), "spot": r.get("spot"),
            "direction": r.get("direction"), "strikesAway": r.get("strikes_away"),
        } for r in out]
        return {"alerts": alerts, "count": len(alerts)}
    except Exception as e:
        return {"alerts": [], "count": 0, "error": str(e)}

@app.get("/alerts-test")
def alerts_test():
    try:
        from services.alert_engine import run_alert_check
        run_alert_check()
        return {"status": "alert check triggered"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.get("/oi-spikes")
def oi_spikes(threshold: float = 10.0, date: str = None):
    from api.oi_spike import get_oi_spikes
    return get_oi_spikes(threshold, date)

@app.get("/writer-buyer-score/{symbol}")
def writer_buyer_score(symbol: str):
    from utils.db import get_supabase
    from collections import defaultdict
    import datetime as _dt
    import pytz

    supabase = get_supabase()
    IST = pytz.timezone("Asia/Kolkata")
    sym = symbol.upper()

    today = _dt.datetime.now(IST).date()
    check = today
    for _ in range(7):
        if check.weekday() < 5:
            break
        check -= _dt.timedelta(days=1)
    last_trading_day = check.isoformat()

    # ── 1. Fetch ATM±10 strikes OI (EOD snapshot) ─────────────────────────
    from api.positional_radar import get_current_expiry, get_series_start
    expiry = get_current_expiry(today)

    cmp_res = supabase.from_("cmp_prices")\
        .select("cmp")\
        .eq("symbol", sym)\
        .gte("timestamp", f"{last_trading_day}T00:00:00+00:00")\
        .lte("timestamp", f"{last_trading_day}T23:59:59+00:00")\
        .order("timestamp", desc=True)\
        .limit(1).execute()

    cmp = float(cmp_res.data[0]["cmp"]) if cmp_res.data else 0
    if cmp <= 0:
        return {"symbol": sym, "error": "No CMP data"}

    # Auto detect interval
    oi_res = supabase.from_("oi_snapshots")\
        .select("strike, option_type, oi")\
        .eq("symbol", sym)\
        .eq("expiry", expiry)\
        .in_("option_type", ["CE", "PE"])\
        .gte("timestamp", f"{last_trading_day}T09:50:00+00:00")\
        .lte("timestamp", f"{last_trading_day}T10:05:00+00:00")\
        .limit(10000).execute()

    if not oi_res.data:
        return {"symbol": sym, "error": "No OI snapshot data"}

    strikes_list = sorted(set(float(r["strike"]) for r in oi_res.data))
    if len(strikes_list) >= 2:
        diffs = [strikes_list[i+1]-strikes_list[i] for i in range(min(5, len(strikes_list)-1))]
        interval = min(d for d in diffs if d > 0)
    else:
        interval = 5

    snapped_atm = round(cmp / interval) * interval

    # Compute ATM±3 and total OI
    atm3_ce = atm3_pe = total_ce = total_pe = 0
    atm10_ce = atm10_pe = 0

    for r in oi_res.data:
        strike = float(r["strike"])
        oi = int(r.get("oi") or 0)
        ot = r["option_type"]
        dist = abs(strike - snapped_atm) / interval  # distance in strike intervals

        if ot == "CE":
            total_ce += oi
            if dist <= 10:
                atm10_ce += oi
            if dist <= 3:
                atm3_ce += oi
        else:
            total_pe += oi
            if dist <= 10:
                atm10_pe += oi
            if dist <= 3:
                atm3_pe += oi

    total_oi = total_ce + total_pe
    atm3_oi = atm3_ce + atm3_pe
    atm10_oi = atm10_ce + atm10_pe

# Component 1: OI Concentration score (0-30) — TIGHTENED
    conc_pct = round(atm3_oi / atm10_oi * 100, 1) if atm10_oi > 0 else 0
    if conc_pct >= 60:   conc_score = 30
    elif conc_pct >= 50: conc_score = 20
    elif conc_pct >= 40: conc_score = 10
    else:                conc_score = 0

    # ── 2. PCR stability (0-20) ────────────────────────────────────────────
    pcr = round(atm10_pe / atm10_ce, 2) if atm10_ce > 0 else 0
    if 0.8 <= pcr <= 1.2:   pcr_score = 20  # tight balanced = writers
    elif 0.6 <= pcr <= 1.5: pcr_score = 10  # slightly skewed
    else:                    pcr_score = 0   # heavily skewed = buyers dominating

    # ── 3. FUT vs Options DIVERGENCE (0-25) — NEW LOGIC ──────────────────
    # Writers = FUT OI and Options OI move in OPPOSITE directions
    # (e.g. FUT longs building while CE OI also building = institutions
    #  writing calls against their FUT longs = writer behavior)
    # Buyers = Options OI spikes without FUT confirmation
    hist_res = supabase.from_("daily_oi_summary")\
        .select("trade_date, fut_oi_chg_pct, oi_chg_pct, price_chg_pct, fut_price_chg_pct")\
        .eq("symbol", sym)\
        .gte("trade_date", (check - _dt.timedelta(days=10)).isoformat())\
        .lte("trade_date", last_trading_day)\
        .order("trade_date", desc=False)\
        .limit(10).execute()

    hist_rows = hist_res.data or []

    # Writer signal: FUT OI meaningful + options OI also building (covered writing)
    # OR FUT OI meaningful + options OI shrinking (directional FUT only)
    writer_days = 0
    buyer_days = 0
    for r in hist_rows:
        fut_chg = float(r.get("fut_oi_chg_pct") or 0)
        opt_chg = float(r.get("oi_chg_pct") or 0)
        # Writer: FUT has meaningful position change (>1%) = institutional
        if abs(fut_chg) >= 1.0:
            writer_days += 1
        # Buyer: Options OI spikes (>5%) with minimal FUT activity (<0.5%)
        elif abs(opt_chg) >= 5.0 and abs(fut_chg) < 0.5:
            buyer_days += 1

    total_days = len(hist_rows)
    writer_pct = writer_days / total_days * 100 if total_days > 0 else 0
    if writer_pct >= 70:   fut_score = 25
    elif writer_pct >= 50: fut_score = 15
    elif writer_pct >= 30: fut_score = 5
    else:                  fut_score = 0

    # ── 4. OI consistency (0-25) — TIGHTENED ─────────────────────────────
    # Oct 15 2026: this classified fut_oi_chg_pct (FUTURES OI) together
    # with cash price_chg_pct -- same basis mismatch already fixed for
    # Stealth Buildup (api/daily_oi_summary.py, Oct 6 2026) and Volume
    # Breakout (api/positional_intelligence.py, same day as this fix).
    # Use fut_price_chg_pct instead; skip (don't fall back to cash) a day
    # with no FUT open+close snapshot pair rather than mislabel its
    # direction off the wrong basis.
    directions = []
    for r in hist_rows:
        fut_chg = float(r.get("fut_oi_chg_pct") or 0)
        # Nov 14 2026: cash close-to-close move, like every other tag (futures open->close hid overnight gaps).
        _raw_fut_price_chg = r.get("price_chg_pct")
        if _raw_fut_price_chg is None:
            continue
        price_chg = float(_raw_fut_price_chg)
        if abs(fut_chg) > 0.5:
            if fut_chg > 0 and price_chg >= 0.3:    directions.append("LONG")
            elif fut_chg > 0 and price_chg <= -0.3: directions.append("SHORT")
            elif fut_chg < 0 and price_chg >= 0.3:  directions.append("COVER")
            elif fut_chg < 0 and price_chg <= -0.3: directions.append("UNWIND")
            else:                                    directions.append("NEUTRAL")

    if directions:
        most_common = max(set(directions), key=directions.count)
        consistency_pct = directions.count(most_common) / len(directions) * 100
        if consistency_pct >= 75:   consec_score = 25  # very consistent
        elif consistency_pct >= 65: consec_score = 15
        elif consistency_pct >= 55: consec_score = 8
        else:                       consec_score = 0   # mixed = not writer
    else:
        consec_score = 0
        consistency_pct = 0
        most_common = "NEUTRAL"

    # Update fut_align note for breakdown
    fut_align_days = writer_days

    # ── Final score ────────────────────────────────────────────────────────
    total_score = conc_score + pcr_score + fut_score + consec_score

    if total_score >= 70:
        verdict = "WRITER_DOMINATED"
        verdict_label = "✍️ Writer Dominated"
        verdict_color = "EMERALD"
        verdict_note = "Institutional writers setting the range — high conviction positioning"
    elif total_score >= 45:
        verdict = "MIXED"
        verdict_label = "⚖️ Mixed Activity"
        verdict_color = "AMBER"
        verdict_note = "Both writers and buyers active — wait for clarity"
    else:
        verdict = "BUYER_DOMINATED"
        verdict_label = "🎯 Buyer Dominated"
        verdict_color = "RED"
        verdict_note = "Speculative/event-driven activity — options being bought not written"

    return {
        "symbol":            sym,
        "date":              last_trading_day,
        "cmp":               cmp,
        "score":             total_score,
        "verdict":           verdict,
        "verdict_label":     verdict_label,
        "verdict_color":     verdict_color,
        "verdict_note":      verdict_note,
        "breakdown": {
            "concentration": {
                "score":      conc_score,
                "max":        30,
                "atm3_pct":   conc_pct,
                "note":       f"ATM±3 = {conc_pct}% of ATM±10 OI"
            },
            "pcr_stability": {
                "score":      pcr_score,
                "max":        20,
                "pcr":        pcr,
                "note":       f"PCR {pcr} — {'balanced' if 0.7 <= pcr <= 1.3 else 'skewed'}"
            },
            "fut_alignment": {
                "score":      fut_score,
                "max":        25,
                "aligned_days": writer_days,
                "note":       f"FUT meaningful activity {writer_days} of {total_days} days ({round(writer_pct)}%)"
            },
            "oi_consistency": {
                "score":      consec_score,
                "max":        25,
                "consistency_pct": round(consistency_pct, 1),
                "dominant":   most_common,
                "note":       f"{most_common} signal {round(consistency_pct,1)}% of days"
            }
        },
        "atm_data": {
            "atm_strike":  snapped_atm,
            "interval":    interval,
            "atm3_ce_L":   round(atm3_ce/100000, 2),
            "atm3_pe_L":   round(atm3_pe/100000, 2),
            "atm10_ce_L":  round(atm10_ce/100000, 2),
            "atm10_pe_L":  round(atm10_pe/100000, 2),
            "pcr":         pcr,
        }
    }

if __name__ == "__main__":
    uvicorn.run("backend.main:app", host="0.0.0.0", port=8000, reload=False)

@app.get("/pcr-trend/{symbol}")
def pcr_trend(symbol: str = "NIFTY", expiry: str = None, last_session: int = 0):
    from api.pcr_trend import get_pcr_trend
    return get_pcr_trend(symbol.upper(), expiry, bool(last_session))

@app.post("/pcr-daily/run-now")
def pcr_daily_run_now():
    # Manual trigger for the end-of-day PCR job (runs in the background).
    import threading
    from services.pcr_daily import run_pcr_daily
    threading.Thread(target=run_pcr_daily, daemon=True).start()
    return {"started": True}


@app.post("/pcr-intraday/run-now")
def pcr_intraday_run_now():
    import threading
    from services.pcr_intraday import run_pcr_intraday
    threading.Thread(target=run_pcr_intraday, daemon=True).start()
    return {"started": True}


@app.get("/pcr-expiries/{symbol}")
def pcr_expiries(symbol: str = "NIFTY"):
    from utils.db import get_supabase
    from datetime import datetime, timezone
    supabase = get_supabase()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    result = supabase.from_("oi_snapshots").select("expiry").eq("symbol", symbol).gte("timestamp", f"{today}T00:00:00+00:00").execute()
    expiries = sorted(set(r["expiry"] for r in result.data if r["expiry"]))
    return {"symbol": symbol, "expiries": expiries}

@app.get("/stock-oi/{symbol}")
def stock_oi(symbol: str):
    from api.stock_oi import get_stock_oi
    return get_stock_oi(symbol.upper())

@app.get("/volume-spikes")
def volume_spikes(threshold: float = 50.0, date: str = None):
    from api.volume_spike import get_volume_spikes
    return get_volume_spikes(threshold, date)

@app.get("/confluence")
def confluence():
    from api.confluence import get_confluence
    return get_confluence()

@app.get("/max-pain")
def max_pain():
    from api.max_pain import get_max_pain_all
    return get_max_pain_all()

def archive_old_snapshots():
    """
    Weekly job — moves non-EOD intraday snapshots older than 7 days to archive.
    Keeps only last snapshot of each day for older dates.
    Nothing deleted without archiving first.

    Processes ONE DAY PER CALL (archive_single_day_oi_snapshots) instead of
    looping through every old day inside a single giant transaction — the
    old approach hit Postgres's statement timeout once there was more than
    about a week of backlog (e.g. after this job silently missed a few runs
    due to Railway container restarts wiping the in-memory weekly scheduler
    slot), which rolled back the ENTIRE multi-week batch every time, so nothing
    ever got archived. Per-day calls are small and fast, and one bad day can't
    block the rest.
    """
    from utils.db import get_supabase
    from datetime import datetime, timedelta
    import pytz
    ist = pytz.timezone('Asia/Kolkata')
    cutoff_date = (datetime.now(ist) - timedelta(days=7)).date()
    supabase = get_supabase()

    try:
        # BUG FIX (Jul 26 2026): this used to compute earliest_date from
        # oi_snapshots' own oldest row — but that row is the permanently-
        # kept EOD snapshot for the oldest old day, which never gets
        # deleted by design. That meant earliest_date was stuck at the
        # very first archived day FOREVER, and every single run rebuilt
        # the full day-range from there, re-scanning every already-done
        # day from scratch before ever reaching genuinely new days. Each
        # successful run only made that redundant backlog longer, so the
        # job got progressively slower and further behind over time even
        # while "succeeding" — exactly what happened here (stalled at
        # Jul 10, then Jul 17, each run's time budget increasingly eaten
        # by rescanning completed days instead of doing new work).
        # Resume from the day after the archive table's own newest entry
        # instead, so completed days are never touched again.
        archive_newest_res = supabase.from_("oi_snapshots_archive")\
            .select("timestamp").order("timestamp", desc=True).limit(1).execute()
        if archive_newest_res.data:
            archive_newest_date = datetime.fromisoformat(
                archive_newest_res.data[0]["timestamp"].replace("Z", "+00:00")).date()
            earliest_date = archive_newest_date + timedelta(days=1)
        else:
            earliest_res = supabase.from_("oi_snapshots").select("timestamp").order("timestamp", desc=False).limit(1).execute()
            if not earliest_res.data:
                print("[ARCHIVE] No data in oi_snapshots — nothing to do")
                return
            earliest_date = datetime.fromisoformat(earliest_res.data[0]["timestamp"].replace("Z", "+00:00")).date()

        old_days = []
        d = earliest_date
        while d < cutoff_date:
            old_days.append(d.isoformat())
            d += timedelta(days=1)

        print(f"[ARCHIVE] Starting archive — {len(old_days)} calendar day(s) from {earliest_date} to {cutoff_date}")

        # Chunk each day into small 2-hour windows instead of one call per
        # day — the biggest days (~1M rows) were still occasionally timing
        # out even with the proper index, since a single INSERT+DELETE over
        # that much data can just genuinely take a while. Small chunks stay
        # comfortably within any statement timeout regardless of day size.
        succeeded_chunks = 0
        failed_chunks = 0
        for day in old_days:
            day_dt = datetime.fromisoformat(day)
            day_start = ist.localize(datetime.combine(day_dt, datetime.min.time())).astimezone(pytz.utc)
            day_end = day_start + timedelta(days=1)

            try:
                eod_res = supabase.from_("oi_snapshots") \
                    .select("timestamp") \
                    .gte("timestamp", day_start.isoformat()) \
                    .lt("timestamp", day_end.isoformat()) \
                    .order("timestamp", desc=True) \
                    .limit(1).execute()
                if not eod_res.data:
                    continue  # no data this day, nothing to do
                eod_ts = eod_res.data[0]["timestamp"]
            except Exception as e:
                print(f"[ARCHIVE] Day {day} — couldn't find EOD timestamp, skipping: {e}")
                continue

            def _archive_chunk(c_start, c_end, depth=0):
                """
                Try a chunk; on timeout, split it in half and retry each half
                recursively (down to a 5-minute floor) instead of giving up
                until the next external trigger. Some 30-min windows during
                the busiest market-open/mid-day periods were consistently
                too dense to fit in one statement even after retrying the
                exact same 30-min chunk multiple times across separate runs —
                splitting finer (down to ~5 min) fits comfortably instead.
                """
                nonlocal succeeded_chunks, failed_chunks
                try:
                    supabase.rpc('archive_range_oi_snapshots', {
                        'range_start': c_start.isoformat(),
                        'range_end': c_end.isoformat(),
                        'eod_ts': eod_ts,
                    }).execute()
                    succeeded_chunks += 1
                except Exception as e:
                    width = c_end - c_start
                    if width > timedelta(minutes=5) and depth < 4:
                        mid = c_start + width / 2
                        _archive_chunk(c_start, mid, depth + 1)
                        _archive_chunk(mid, c_end, depth + 1)
                    else:
                        failed_chunks += 1
                        print(f"[ARCHIVE] Day {day} chunk {c_start.strftime('%H:%M')}-{c_end.strftime('%H:%M')} failed even at finest granularity (will retry next run): {e}")

            chunk_hours = 0.5  # was 2 — market-hours windows (9:15am-3:30pm IST) have much denser data than off-hours, so even 2-hour chunks there were still hitting timeout
            chunk_start = day_start
            while chunk_start < day_end:
                chunk_end = min(chunk_start + timedelta(hours=chunk_hours), day_end)
                _archive_chunk(chunk_start, chunk_end)
                chunk_start = chunk_end

        print(f"[ARCHIVE] Complete — {succeeded_chunks} chunk(s) succeeded, {failed_chunks} failed, across {len(old_days)} day(s) ✅")
    except Exception as e:
        print(f"[ARCHIVE] Error: {e}")

def watchdog_archive():
    """
    Watchdog job — runs Monday mornings, checking whether the weekly archival
    job (scheduled Sundays 8PM IST) actually fired. This exists because the
    scheduler is in-memory and Railway container restarts can silently wipe
    a scheduled slot without any error — exactly what happened Jul 5 and
    Jul 12 2026, when the archive job missed two consecutive Sundays and
    oi_snapshots grew unchecked to 10.89M rows before anyone noticed. Same
    self-healing pattern as watchdog_cpr/watchdog_participant_flow.
    """
    import pytz
    from datetime import datetime, timedelta
    ist = pytz.timezone('Asia/Kolkata')
    supabase = get_supabase()
    try:
        # BUG FIX (Oct 4 2026): this used to order by created_at, which has
        # NO index on oi_snapshots_archive (64M+ rows) -- Postgres's own
        # statement timeout was killing this query every single time before
        # it could even check staleness, so the self-heal never actually
        # ran despite the endpoint returning {"status":"triggered"} (the
        # outer try/except here swallows the error and the caller never
        # sees it). `timestamp` has a DESC index already (same one
        # archive_old_snapshots' own resume logic uses), so query that
        # instead -- it's effectively instant.
        #
        # Threshold is widened accordingly: `timestamp` is the archived
        # DATA's own time, not when the archive job ran, and archiving only
        # ever covers data older than 7 days (archive_old_snapshots'
        # cutoff_date) -- so under healthy weekly operation the newest
        # archived `timestamp` is normally ~7-8 days old even right after a
        # successful run. 15 days (7-day cutoff + the old 8-day run-missed
        # tolerance) preserves the original intent: flag it only once the
        # archive job has genuinely gone silent, not every normal week.
        recent = supabase.from_("oi_snapshots_archive") \
            .select("timestamp") \
            .order("timestamp", desc=True) \
            .limit(1).execute()
        last_archived_ts = None
        if recent.data:
            last_archived_ts = datetime.fromisoformat(recent.data[0]["timestamp"].replace("Z", "+00:00"))
        stale = (not last_archived_ts) or (datetime.now(pytz.utc) - last_archived_ts > timedelta(days=15))
        if stale:
            print("[ARCHIVE Watchdog] ⚠️ No archive progress in over 15 days — re-triggering...")
            archive_old_snapshots()
        else:
            print(f"[ARCHIVE Watchdog] ✅ Newest archived data {last_archived_ts.isoformat()} — within expected window")
    except Exception as e:
        print(f"[ARCHIVE Watchdog] Error: {e}")


def watchdog_cpr():
    """
    Watchdog job — runs at 5:15 PM IST.
    Checks if next trading day's CPR was computed by the 4:45 PM job.
    If missing (e.g. due to Railway restart), re-runs CPR compute automatically.
    """
    import pytz
    from datetime import datetime, timedelta
    ist = pytz.timezone('Asia/Kolkata')
    now = datetime.now(ist)
    if now.weekday() >= 5:
        return  # Skip weekends

    # Compute what trade_date should exist
    next_day = now.date() + timedelta(days=1)
    while next_day.weekday() >= 5:
        next_day += timedelta(days=1)
    expected_date = next_day.isoformat()

    # Check if CPR exists for that date
    try:
        from utils.db import get_supabase
        supabase = get_supabase()
        result = supabase.from_("cpr_levels")\
            .select("symbol")\
            .eq("trade_date", expected_date)\
            .limit(1).execute()

        if result.data:
            print(f"[CPR Watchdog] ✅ CPR for {expected_date} exists — no action needed")
            return

        # CPR missing — re-run
        print(f"[CPR Watchdog] ⚠️ CPR for {expected_date} missing — re-running compute...")
        from api.cpr import compute_and_store_cpr
        result = compute_and_store_cpr()
        print(f"[CPR Watchdog] ✅ Re-computed: {result}")

    except Exception as e:
        print(f"[CPR Watchdog] ❌ Error: {e}")

    # CLEANUP (Aug 7 2026): removed the positional radar cache safety-net
    # check that used to run here -- positional_radar_cache is fully
    # orphaned, nothing reads it, so there's nothing left to keep fresh.

def watchdog_participant_flow():
    """Watchdog — runs at 7 PM. Re-fetches if today's data missing."""
    import pytz
    from datetime import datetime, timedelta
    ist = pytz.timezone('Asia/Kolkata')
    now = datetime.now(ist)
    if now.weekday() >= 5:
        return
    today = now.date()
    try:
        from utils.db import get_supabase
        supabase = get_supabase()
        result = supabase.from_("participant_flow")\
            .select("participant")\
            .eq("trade_date", today.isoformat())\
            .limit(1).execute()
        if result.data:
            print(f"[ParticipantFlow Watchdog] ✅ Data exists for {today}")
            return
        print(f"[ParticipantFlow Watchdog] ⚠️ Missing — fetching...")
        from api.participant_flow import fetch_and_store_participant_flow
        fetch_and_store_participant_flow()
    except Exception as e:
        print(f"[ParticipantFlow Watchdog] ❌ {e}")

def save_eod_signal_log():
    import pytz
    from datetime import datetime
    ist = pytz.timezone('Asia/Kolkata')
    if datetime.now(ist).weekday() >= 5:
        return
    try:
        import api.signal_log as sl
        from utils.db import get_supabase
        original = sl.is_market_hours
        sl.is_market_hours = lambda: True
        try:
            result = sl.get_signal_log()
        finally:
            sl.is_market_hours = original
        if result.get("signals"):
            sl._save_eod_to_supabase(get_supabase(), result)
            print(f"[EOD Signal] ✅ Saved {len(result['signals'])} signals")
        else:
            print(f"[EOD Signal] ℹ️ No signals today")
    except Exception as e:
        print(f"[EOD Signal] ❌ {e}")

# CLEANUP (Aug 7 2026): removed refresh_radar_cache() here -- was only
# called by the now-removed scheduled job, writing to a table
# (positional_radar_cache) that nothing reads.

def auto_refresh_token():
    from datetime import datetime
    import pytz
    ist = pytz.timezone('Asia/Kolkata')
    now = datetime.now(ist)
    if now.weekday() >= 5: return
    from utils.market_calendar import is_trading_day
    if not is_trading_day(now.date()): return
    from services.kite_auth import scripted_login_enabled
    if not scripted_login_enabled():
        print("🔐 Railway auto-login skipped: scripted login is switched off (log in via app.greeknova.com)")
        return
    print(f"🔐 Railway auto-login at {now.strftime('%H:%M IST')}...")
    try:
        from services.kite_auth import auto_login, get_token_from_supabase
        # Oct 31 2026: if the owner already logged in early via app.greeknova.com
        # (which now saves the data token), don't make a fresh scripted login.
        if get_token_from_supabase():
            print("✅ Railway auto-login skipped: today's token already saved")
            return
        # Single attempt only -- Zerodha's CAPTCHA makes repeats pointless.
        kite = auto_login(max_retries=1, retry_delay=0)
        profile = kite.profile()
        print(f"✅ Railway auto-login successful: {profile['user_name']}")
    except Exception as e:
        print(f"❌ Railway auto-login failed (single attempt; the Telegram reminders follow if still not connected): {e}")

_UNIVERSE_DONE = None            # the IST day the F&O stock list was last read from Zerodha
_after_data_login_jobs = []      # filled at startup; run in the background once the data account has logged in


def _after_data_login():
    """Work that waits for the day's Zerodha login."""
    for job in list(_after_data_login_jobs):
        try:
            job(after_login=True)
        except Exception as e:
            print(f"[after_login] {getattr(job, '__name__', 'job')} failed: {e}")
    try:
        from services.kite_auth import main_app_has_history
        main_app_has_history(check=True)
    except Exception as e:
        print(f"[after_login] history check failed: {e}")

_KITE_ALERT_SENT = {}

LOGIN_LINK = "https://app.greeknova.com/connect"


def _logins_missing():
    """[] when both of today's Zerodha logins work. The saved session is tried, not just looked up: one made before about 6 am is
    dropped by Zerodha the same morning (31 Dec 2026: login at 00:01, dead by 8:15)."""
    from services.kite_auth import API_KEY, get_token_from_supabase
    from services.trading_bot_login import status
    out = []
    try:
        tok = get_token_from_supabase()
        if not tok:
            raise ValueError("no login today")
        from kiteconnect import KiteConnect
        k = KiteConnect(api_key=API_KEY)
        k.set_access_token(tok)
        k.profile()
    except Exception:
        out.append("live data")
    try:
        if not status()["connected"]:
            out.append("price history")
    except Exception as e:
        print(f"[KiteAlert] history login not checked: {e}")
    return out


def _login_alert(kind: str):
    """Dec 31 2026: one link that opens Zerodha directly and does both logins. 8:10, then 8:30 / 8:45 / 9:00 only if something is missing."""
    from datetime import datetime
    import pytz
    from utils.market_calendar import is_trading_day
    now = datetime.now(pytz.timezone('Asia/Kolkata'))
    if not is_trading_day(now.date()) or _KITE_ALERT_SENT.get(kind) == now.date():
        return
    try:
        missing = _logins_missing()
        if not missing:
            print(f"[KiteAlert:{kind}] both logins fine, no message")
            return
        # History alone is not urgent before the open: said once at 8:45, and the 15:20 reminder stays
        if missing == ["price history"] and kind in ("830", "900"):
            return
        if kind == "810":
            text = "Good morning. Tap to log in to Zerodha for today:"
        elif "live data" in missing:
            text = f"GreekNova: today's Zerodha login is still missing. The market opens at 9:15 and live data needs it. Tap to log in:"
        else:
            text = "GreekNova: live data is connected. Only the price history login is missing. Tap to finish it:"
        from services.alert_engine import send_telegram
        if send_telegram(f"{text}\n{LOGIN_LINK}", markdown=False):
            _KITE_ALERT_SENT[kind] = now.date()
            print(f"[KiteAlert:{kind}] Telegram sent, missing: {missing}")
    except Exception as e:
        print(f"[KiteAlert:{kind}] failed: {e}")

@app.get("/admin/complete-kite-login")
def admin_complete_kite_login(request_token: str):
    """One-time manual completion of the Kite Connect OAuth flow -- added
    Oct 24 2026 as an emergency path when the scripted password+TOTP login
    in kite_auth.auto_login() is blocked by a Zerodha-side CAPTCHA wall on
    the raw /api/login call (the real browser login flow isn't affected,
    since the browser silently solves the CAPTCHA). Caller logs in once by
    hand via https://kite.trade/connect/login?api_key=<KITE_API_KEY>&v=3,
    copies the request_token out of the resulting redirect URL, and passes
    it here -- this exchanges it for an access_token exactly like the main
    login flow's Step 4 does, and saves it the same way (local file +
    Supabase), so every endpoint that reads the cached token picks it up
    immediately without needing a fresh scripted login."""
    from kiteconnect import KiteConnect
    from services.kite_auth import API_KEY, API_SECRET, TOKEN_FILE, save_token_to_supabase
    import json, time
    try:
        kite = KiteConnect(api_key=API_KEY)
        session_data = kite.generate_session(request_token, api_secret=API_SECRET)
        access_token = session_data["access_token"]
        try:
            with open(TOKEN_FILE, 'w') as f:
                json.dump({
                    "access_token": access_token,
                    "timestamp":    time.time(),
                    "date":         time.strftime("%Y-%m-%d")
                }, f)
        except Exception:
            pass
        save_token_to_supabase(access_token)
        kite.set_access_token(access_token)
        profile = kite.profile()
        return {"ok": True, "user_name": profile.get("user_name"), "user_id": profile.get("user_id")}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.get("/admin/trigger-kite-login")
def admin_trigger_kite_login():
    """Manual on-demand trigger for the 8:30am Kite auto-login (see
    auto_refresh_token above) -- added Oct 24 2026 so a credential rotation
    (password/TOTP secret changed after the Oct 22 Railway breach) can be
    verified end-to-end right away instead of waiting for the next
    trading-day cron fire, which skips weekends entirely."""
    from services.kite_auth import auto_login
    try:
        kite = auto_login()
        profile = kite.profile()
        return {"ok": True, "user_name": profile.get("user_name"), "user_id": profile.get("user_id")}
    except Exception as e:
        return {"ok": False, "error": str(e)}

@app.get("/uoa")
def uoa(date: str = None, strike_zone: str = "all"):
    # Nov 3 2026: was uncached and took 8-30s per call (homepage timeout is 8s);
    # now served instantly from a stale-while-revalidate cache.
    from api.uoa import default_day, get_uoa
    date = date or default_day()  # part of the cache key, so yesterday's list is never served once today's session starts
    return _swr_cached(f"uoa|{date}|{strike_zone}", lambda: get_uoa(date, strike_zone), ttl_market=60, ttl_closed=600)

@app.get("/oi-added-today")
def oi_added_today(date: str = None):
    """Nov 5 2026: biggest OI (money) added since the previous close -- shown on the UOA page."""
    from services.oi_added_today import get_oi_added_today
    return _swr_cached(f"oi_added|{date}", lambda: get_oi_added_today(get_supabase(), date), ttl_market=60, ttl_closed=600)

@app.get("/gamma-squeeze")
def gamma_squeeze(date: str = None):
    # Replaced the old single-strike OI-unwind heuristic with real Gamma
    # Exposure (GEX): per-strike IV solved from traded premium, Black-Scholes
    # gamma, call/put walls, and the near-spot short/long-gamma regime.
    # Same route/URL so the frontend and any bookmarks keep working.
    from services.gamma_exposure import get_gamma_exposure
    return get_gamma_exposure(date)


@app.get("/gamma-by-strike/{symbol}")
def gamma_by_strike(symbol: str, date: str = None):
    from services.gamma_exposure import get_gex_by_strike
    return get_gex_by_strike(symbol.upper(), date)


@app.get("/gamma-history/{symbol}")
def gamma_history(symbol: str, days: int = 20):
    # Oct 16 2026: day-by-day gamma regime + wall migration for ANY F&O
    # symbol (stocks included, not just the 5 indices gamma-wall-trend/
    # session-replay are scoped to), computed on demand from oi_snapshots
    # -- see get_gamma_history's docstring in gamma_exposure.py for why this
    # isn't a new continuous-logging table. Powers Strategy Builder's
    # gamma-history panel.
    from services.gamma_exposure import get_gamma_history
    days = max(5, min(days, 60))
    return get_gamma_history(symbol.upper(), days)


@app.get("/wolves")
def wolves_today():
    # Reads today's Wolves hits from wolves_signal_log -- written by the
    # live tick (every 5 min, market hours) and the EOD cache refresh.
    # Cheap Supabase read, no Kite calls, safe to poll on every page load.
    from services.wolves_scanner import get_todays_wolves
    return get_todays_wolves()


@app.get("/wolves/fresh-events")
def wolves_fresh_events():
    # Standalone ADX Cross / RSI Cross / ADX Full Alignment / Grandfather-
    # Father-Son events -- independent of the full Wolves confluence gate
    # above. Same live tick writes both tables; this just reads the other
    # one. Cheap Supabase read, no Kite calls.
    from services.wolves_scanner import get_todays_fresh_events
    return get_todays_fresh_events()


@app.get("/wolves/history/{symbol}")
def wolves_symbol_history(symbol: str, days: int = 60):
    # Nov 16 2026: stored Wolves signals for one stock (stock page). Cheap
    # Supabase read of the same rows the Wolves page wrote, no recalculation.
    from services.wolves_scanner import get_symbol_history
    return get_symbol_history(symbol, days)


@app.get("/wolves/watchlist")
def wolves_watchlist():
    # Decision Watchlist -- Rank (A+/A/B/C), Confidence, Decision Score,
    # Sector Tailwind per symbol+direction, aggregated across all 4
    # timeframes. Rebuilt fresh every live tick (a snapshot of current
    # state, not a cumulative log). Cheap Supabase read, no Kite calls.
    from services.wolves_scanner import get_todays_watchlist
    return get_todays_watchlist()


@app.post("/wolves/run-now")
def wolves_run_now():
    # Manual trigger for the fast live tick (hourly candles only, reads the
    # cached Daily/Weekly/Monthly state) -- lets Manish fire a scan on
    # demand to compare against his local Fyers scanner, without waiting
    # for the next 5-minute cron tick. Requires wolves_tf_cache to already
    # be populated (the EOD refresh job, or /wolves/refresh-cache below).
    # Runs in a background thread and returns immediately -- even the fast
    # hourly-only path takes 2-4 minutes across the full universe, well
    # past what a browser fetch() will wait on before giving up with a
    # "Failed to fetch" (confirmed live: the backend kept running fine,
    # the browser just stopped listening). Poll GET /wolves for results.
    import threading
    def _run():
        from services.wolves_scanner import run_live_tick
        try:
            res = run_live_tick()
            print(f"[WOLVES] Manual live tick: {res}")
        except Exception as e:
            print(f"[WOLVES] Manual live tick failed: {e}")
    threading.Thread(target=_run, daemon=True).start()
    return {"status": "started", "note": "Running in the background -- poll GET /wolves in a couple of minutes for results."}


@app.post("/wolves/refresh-cache")
def wolves_refresh_cache():
    # Manual trigger for the slower Daily/Weekly/Monthly cache refresh --
    # only needed once a day normally (the 15:50 IST cron does this), but
    # exposed so the cache can be seeded/rebuilt on demand (e.g. right
    # after this feature first ships, before the first EOD cron has run).
    # Same background-thread treatment as /wolves/run-now -- this one takes
    # even longer (5-6 minutes, full daily history per symbol).
    import threading
    def _run():
        from services.wolves_scanner import refresh_tf_cache
        try:
            res = refresh_tf_cache()
            print(f"[WOLVES] Manual cache refresh: {res}")
        except Exception as e:
            print(f"[WOLVES] Manual cache refresh failed: {e}")
    threading.Thread(target=_run, daemon=True).start()
    return {"status": "started", "note": "Running in the background -- this takes 5-6 minutes for the full universe."}


@app.get("/gamma-wall-trend/{symbol}")
def gamma_wall_trend(symbol: str, date: str = None):
    # Oct 9 2026: session history of Call Wall / Put Wall / Net GEX for an
    # index, read back from gex_regime_log (already captured every 3-min
    # refresh cycle -- see gamma_exposure.py's _compute_gamma_exposure).
    # Powers the wall-velocity sparkline: tells apart "wall rebuilding at
    # the same strike" (squeeze absorbed) from "wall genuinely retreating"
    # (real squeeze) -- the question that prompted this.
    from services.gamma_exposure import get_wall_trend
    return get_wall_trend(symbol.upper(), date)


@app.get("/session-replay/{symbol}")
def session_replay(symbol: str, date: str = None):
    # Oct 13 2026: full-day GEX/DEX/price replay + hourly alert bias counts
    # for one index, powering the Session Replay page (post-mortem view of
    # how a session unfolded -- see services/gamma_exposure.py for context).
    from services.gamma_exposure import get_session_replay
    return get_session_replay(symbol.upper(), date)


@app.get("/vrp-scan/{symbol}")
def vrp_scan(symbol: str = "NIFTY", expiry: str = None):
    # Oct 2026: weekly short-strike VRP (Volatility Risk Premium) scanner --
    # ranks index strikes by IV-minus-realized-vol plus a recent IV spike,
    # for someone looking to sell weekly premium. See gamma_exposure.py's
    # get_vrp_scan docstring for the methodology.
    # Oct 8 2026: optional ?expiry= so later expiries can be scanned too,
    # not just the nearest weekly -- falls back to nearest if omitted/invalid.
    from services.gamma_exposure import get_vrp_scan
    return get_vrp_scan(symbol.upper(), expiry)


@app.get("/vol-surface/{symbol}")
def vol_surface(symbol: str = "NIFTY", expiry: str = None):
    # Oct 8 2026: IV-by-strike ("smile") for one expiry + ATM IV across
    # every expiry ("term structure") -- context so a seller can see WHY
    # the VRP scanner ranked a strike the way it did, rather than taking
    # its VRP number on faith. See gamma_exposure.py's get_vol_surface
    # docstring.
    from services.gamma_exposure import get_vol_surface
    return get_vol_surface(symbol.upper(), expiry)


@app.get("/gap-iv-scan/{symbol}")
def gap_iv_scan(symbol: str = "NIFTY"):
    # Oct 8 2026: passive gap-down/gap-up + IV-spike detector, per Manish's
    # request to explore trading IV spikes/crashes off a gap open. Context
    # only (gap %, which strike's IV is unusually rich for ITSELF right
    # now) -- no auto-trade, no push alert yet (alerting comes later once
    # Manish is satisfied watching this passively). See gamma_exposure.py's
    # get_gap_iv_scan docstring for exactly what counts as a "spike".
    from services.gamma_exposure import get_gap_iv_scan
    return get_gap_iv_scan(symbol.upper())


@app.get("/option-chain/{symbol}")
def option_chain(symbol: str = "NIFTY", expiry: str = None):
    from api.option_chain import get_option_chain
    return get_option_chain(symbol.upper(), expiry)

@app.get("/option-chain-spikes/{symbol}")
def option_chain_spikes(symbol: str = "NIFTY", expiry: str = None):
    from api.option_chain import get_option_chain_spikes
    return get_option_chain_spikes(symbol.upper(), expiry)

@app.get("/historical-chain/dates/{symbol}")
def historical_chain_dates(symbol: str):
    from api.historical_chain import get_available_dates
    return get_available_dates(symbol)

@app.get("/historical-chain/snapshots/{symbol}")
def historical_chain_snapshots(symbol: str, date: str):
    from api.historical_chain import get_available_snapshots
    return get_available_snapshots(symbol, date)

@app.get("/historical-chain/{symbol}")
def historical_chain(symbol: str, date: str, timestamp: str = None, expiry: str = None):
    from api.historical_chain import get_historical_chain
    return get_historical_chain(symbol, date, timestamp, expiry)

@app.get("/oi-history/{symbol}")
def oi_history(symbol: str = "NIFTY", date_a: str = None, date_b: str = None, expiry: str = None):
    from api.oi_history import get_oi_comparison
    return get_oi_comparison(symbol.upper(), date_a, date_b, expiry)

@app.get("/oi-dates/{symbol}")
def oi_dates(symbol: str = "NIFTY"):
    from api.oi_history import get_available_dates
    return get_available_dates(symbol.upper())

@app.get("/strike-history/{symbol}")
def strike_history(symbol: str, date: str, strike: float, option_type: str, expiry: str = None):
    # Oct 25 2026: one strike's intraday OI+Premium time series, same
    # oi_snapshots data as the Historical Chain tools above, sliced
    # differently (one strike all day, instead of all strikes at one
    # moment) -- see api/historical_chain.py's get_strike_history docstring.
    from api.historical_chain import get_strike_history
    return get_strike_history(symbol.upper(), date, strike, option_type.upper(), expiry)

@app.get("/eod-analysis/{symbol}")
def eod_analysis(symbol: str = "NIFTY", date: str = None, expiry: str = None):
    from api.eod_analysis import get_eod_analysis
    return get_eod_analysis(symbol.upper(), date, expiry)

@app.get("/oi-pulse")
@_short_cache()
def oi_pulse():
    from api.oi_pulse import get_oi_pulse
    return get_oi_pulse()

@app.get("/vix-pulse")
def vix_pulse():
    from api.vix_pulse import get_vix_pulse
    return get_vix_pulse()

@app.get("/vix-history")
def vix_history(range: str = "6m"):
    from api.vix_pulse import get_vix_daily_history
    return get_vix_daily_history(range)

@app.get("/admin/backfill-vix-history")
def admin_backfill_vix_history(daily_years: int = 5, intraday_days: int = 60):
    from api.vix_backfill import backfill_vix_history
    return backfill_vix_history(daily_years, intraday_days)

@app.get("/admin/append-vix-daily-close")
def admin_append_vix_daily_close(days_back: int = 20):
    """Lightweight catch-up for vix_daily_history gaps (see vix_daily_close
    scheduled job). days_back=20 is enough to cover the 2026-10-02..10-14
    gap found on Oct 14 2026."""
    from api.vix_backfill import append_vix_daily_close
    return append_vix_daily_close(days_back)

@app.get("/admin/run-strike-iv-capture")
def admin_run_strike_iv_capture():
    # Oct 8 2026: manual trigger for the 15:37 IST strike_iv_daily cron --
    # lets a day's capture be seeded on demand instead of waiting for the
    # next scheduled fire (e.g. the day this job was added, or catching up
    # after a missed run).
    from services.gamma_exposure import capture_strike_iv_daily
    from services.fno_universe import INDICES as _idx
    results = {}
    for sym in _idx:
        try:
            results[sym] = capture_strike_iv_daily(sym)
        except Exception as e:
            results[sym] = f"error: {e}"
    return {"captured": results}

@app.get("/admin/job-status")
def admin_job_status():
    """Glance-able health check for background jobs that fail/skip silently
    in Railway logs (bhavcopy delivery fetch today; add more jobs here by
    calling _record_job_status from them). Flags a job as stale if its last
    successful run is more than 2 trading-relevant days old."""
    from utils.db import get_supabase
    import pytz
    from datetime import datetime, timedelta
    supabase = get_supabase()
    res = supabase.from_("job_status").select("*").execute()
    now = datetime.now(pytz.utc)
    out = []
    for row in (res.data or []):
        last_run = datetime.fromisoformat(row["last_run_at"].replace("Z", "+00:00"))
        age_hours = round((now - last_run).total_seconds() / 3600, 1)
        out.append({
            **row,
            "age_hours": age_hours,
            "stale": row["status"] != "success" or age_hours > 48,
        })
    return {"jobs": out}

@app.get("/admin/trial-status")
def admin_trial_status(request: Request):
    """Oct 9 2026: conversion-campaign list for trial_users (see /auth/kite-login
    and services/access_gate.py for how a trial starts and expires). Groups
    into active / expiring_today / expired_not_converted, each with enough
    contact info (email, name) to paste into an email/Telegram campaign.
    Protected the same way as the other /admin/ routes -- send the shared
    admin key as header x-gate-key."""
    import hmac
    key = os.getenv("GATE_STATS_KEY", "")
    sent = request.headers.get("x-gate-key", "")
    if not key or not hmac.compare_digest(key, sent):
        raise HTTPException(status_code=404, detail="Not Found")

    from utils.db import get_supabase
    from utils.market_calendar import today_ist
    today = today_ist().isoformat()
    supabase = get_supabase()
    res = supabase.from_("trial_users").select(
        "email,name,trial_start_date,trial_expires_date,login_count,converted"
    ).order("trial_expires_date").execute()

    # Oct 9 2026: a paid member (any plan -- annual/quarterly/monthly/founding,
    # added to beta_users manually or by a future payment webhook) must drop
    # off this list regardless of whatever trial_users.converted says, since
    # nothing currently sets that flag. Checking live beta_users membership
    # here -- rather than trusting a flag -- is what keeps a paying customer
    # from confusingly showing up as "still needs chasing".
    member_emails = {
        (r.get("email") or "").strip().lower()
        for r in (supabase.from_("beta_users").select("email").execute().data or [])
    }

    active, expiring_today, expired = [], [], []
    for r in (res.data or []):
        email = (r.get("email") or "").strip().lower()
        if r.get("converted") or email in member_emails:
            continue
        exp = r.get("trial_expires_date")
        if exp == today:
            expiring_today.append(r)
        elif exp and exp > today:
            active.append(r)
        else:
            expired.append(r)

    return {
        "as_of": today,
        "active": active,
        "expiring_today": expiring_today,
        "expired_not_converted": expired,
        "counts": {"active": len(active), "expiring_today": len(expiring_today),
                   "expired_not_converted": len(expired)},
    }

# Shared demo login (Oct 2026) - lets Manish hand a batch of ~50 preview
# users one common credential (demo@greeknova.com + a fixed passcode)
# instead of adding each person to beta_users individually. We never touch
# the person's own email/OTP flow for this -- the frontend calls this
# endpoint with just the passcode, we generate a magic-link token server
# side for the shared demo@greeknova.com account via the Supabase admin
# API (no email actually sent), and hand back the token_hash for the
# frontend to redeem with supabase.auth.verifyOtp(). The passcode is a
# shared-knowledge gate, not a security boundary -- this account should
# only ever be read-only / non-sensitive.
from pydantic import BaseModel as _BaseModel

class DemoLoginRequest(_BaseModel):
    code: str

DEMO_LOGIN_EMAIL = "demo@greeknova.com"

@app.post("/auth/demo-login")
def auth_demo_login(body: DemoLoginRequest):
    # Oct 20 2026: retired per Manish's explicit call -- Zerodha's multi-user
    # access is live now (approved Oct 19), so the whole reason this shared
    # email+code backdoor existed (letting preview users in before everyone
    # could do a real Zerodha OAuth login) is gone. Zerodha's own stated
    # requirement is "no Zerodha login, no data, any domain" -- this was the
    # one path left that got a real Supabase session (and therefore real
    # market data) without ever touching Zerodha, since an email with no
    # kite_login_log row skips the daily-freshness check entirely (see
    # access_gate.py's _kite_session_stale). Left the route + body model in
    # place (unreachable past this line) rather than deleting the block, so
    # it's trivial to see what this used to do or revert if ever needed.
    raise HTTPException(status_code=410, detail="Demo login has been retired. Please log in with Zerodha.")
    expected = os.getenv("DEMO_LOGIN_CODE", "123456")
    if body.code.strip() != expected:
        raise HTTPException(status_code=401, detail="Invalid code")

    from utils.db import get_supabase_admin
    try:
        admin = get_supabase_admin()
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))

    # Make sure the shared demo account is on the beta list (idempotent).
    try:
        admin.from_("beta_users").upsert({"email": DEMO_LOGIN_EMAIL, "name": "Demo User"}).execute()
    except Exception as e:
        print(f"[DemoLogin] beta_users upsert warning: {e}")

    try:
        link_res = admin.auth.admin.generate_link({
            "type": "magiclink",
            "email": DEMO_LOGIN_EMAIL,
        })
    except Exception as e:
        print(f"[DemoLogin] generate_link failed: {e}")
        raise HTTPException(status_code=500, detail="Could not create demo session")

    props = getattr(link_res, "properties", None) or link_res.get("properties", {})
    token_hash = getattr(props, "hashed_token", None) if not isinstance(props, dict) else props.get("hashed_token")
    if not token_hash:
        raise HTTPException(status_code=500, detail="Demo session link missing token")

    return {"email": DEMO_LOGIN_EMAIL, "token_hash": token_hash}


# ---------------------------------------------------------------------------
# Zerodha "Continue with Zerodha" login (Oct 2026) -- a Sensibull/Streak-style
# one-click login: ONE GreekNova-owned Kite Connect app (KITE_API_KEY /
# KITE_API_SECRET, already set on Railway -- same app used by the personal
# data-capture auto-login in services/kite_auth.py) handles every user's
# authentication. The end user never sees or enters an API key/secret --
# they just approve on Zerodha's own page, we exchange the request_token for
# an access_token scoped to THEIR account using our app's secret (server-side
# only, never sent to the browser), and sign them into the same Supabase
# session every other page expects.
#
# Distinct from the separate app/connect-kite BYOT flow (services/kite_byot.py),
# where each member registers and pays for their OWN Kite Connect app. That
# flow still exists and is unaffected by this one. This is specifically the
# flow being demoed to Zerodha (Nagaveni Jalihal / Z-Connect) ahead of their
# decision on approving GreekNova for genuine multi-user Kite Connect access --
# until that's approved, Zerodha may reject anyone logging in here who isn't
# the app's own linked account (ZERODHA_USER_ID), which is expected during
# review, not a bug.
#
# Registered Redirect URL for this app (set in the Kite developer console,
# fixed, cannot be changed per-request): https://greeknova-frontend.vercel.app/auth/callback
# -- confirmed live Oct 7 2026 (the legacy vercel.app domain, handled by
# app/auth/callback/page.tsx in the frontend repo, not the app.greeknova.com
# custom domain).
class KiteLoginRequest(_BaseModel):
    request_token: str

@app.post("/auth/kite-login")
def auth_kite_login(body: KiteLoginRequest):
    import hashlib
    import requests

    api_key = os.getenv("KITE_API_KEY")
    api_secret = os.getenv("KITE_API_SECRET")
    if not api_key or not api_secret:
        raise HTTPException(status_code=500, detail="Zerodha login is not configured (missing KITE_API_KEY/KITE_API_SECRET)")

    request_token = body.request_token.strip()
    if not request_token:
        raise HTTPException(status_code=400, detail="Missing request_token")

    # Kite's own checksum scheme: sha256(api_key + request_token + api_secret).
    checksum = hashlib.sha256(f"{api_key}{request_token}{api_secret}".encode()).hexdigest()

    try:
        resp = requests.post(
            "https://api.kite.trade/session/token",
            data={"api_key": api_key, "request_token": request_token, "checksum": checksum},
            headers={"X-Kite-Version": "3"},
            timeout=10,
        )
    except Exception as e:
        print(f"[KiteLogin] token exchange request failed: {e}")
        raise HTTPException(status_code=502, detail="Could not reach Zerodha")

    if resp.status_code != 200:
        # Expected failure mode pre-approval: Zerodha rejects any account
        # that isn't this app's own linked user until multi-user access is
        # granted. Relay Zerodha's own message rather than a generic one so
        # it's clear this is Zerodha's decision, not a GreekNova bug.
        print(f"[KiteLogin] token exchange rejected: {resp.status_code} {resp.text[:300]}")
        try:
            zmsg = resp.json().get("message")
        except Exception:
            zmsg = None
        raise HTTPException(status_code=401, detail=zmsg or "Zerodha login could not be verified")

    kite_data = (resp.json() or {}).get("data") or {}
    kite_email = kite_data.get("email")
    kite_user_id = kite_data.get("user_id")
    kite_user_name = kite_data.get("user_name")
    access_token = kite_data.get("access_token")

    if not kite_email or not kite_user_id:
        raise HTTPException(status_code=502, detail="Zerodha did not return a usable profile")

    from utils.db import get_supabase_admin
    try:
        admin = get_supabase_admin()
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))

    # Oct 9 2026: who gets permanent access vs. a timed trial, on first-ever
    # Zerodha login. Identity is proven by Zerodha itself here, so there's no
    # separate "is this email allowed" gate to check first -- the question is
    # only permanent-member vs. new-trial vs. existing-trial.
    #   - Already in beta_users (paid/founding/manually-added) -> permanent,
    #     untouched. This is the ONLY path with standing access.
    #   - Not in beta_users, never seen before -> brand new trial: 5 trading
    #     days starting today (today counts as day 1), so even a Friday
    #     login gets a real trading week, not just one session.
    #   - Not in beta_users, already in trial_users -> just update their
    #     last-seen/login_count. Their expiry is set once at trial start and
    #     never resets on a later login (so a trial can't be "renewed" by
    #     simply logging out and back in).
    # Oct 19 2026 fix: a paid member's Zerodha-registered email very often
    # does not match the email they actually paid with (KYC email vs. the
    # one on their payment/WhatsApp) -- matching on email alone silently
    # dropped real paying customers into a 7-day trial instead of their
    # paid access. kite_user_id (the Zerodha Client ID, e.g. "WLY524") is
    # immutable and exact, so beta_users now also carries an optional
    # kite_client_id column Manish fills in by hand as he collects IDs from
    # customers. A client-ID match counts as "permanent member" just like
    # an email match -- the only extra step is recording which live Kite
    # email resolved to that row (linked_kite_email, NOT the primary-key
    # email column, which stays the original payment identity) so every
    # later page load's access_gate.py membership check -- which only has
    # the Kite email to go on, not the client ID -- also recognizes them.
    beta_row = None
    try:
        by_email = admin.from_("beta_users").select("email,kite_client_id").eq("email", kite_email).execute().data
        if not by_email and kite_email:
            # Nov 16 2026: a member who logs in with a second Zerodha account
            # (e.g. their own account after first being matched on a family
            # member's) already has that Kite email recorded in
            # linked_kite_email. The access gate honours it, but this login
            # check did not, so they were wrongly started on a trial and
            # Manish got an "unrecognized login" alert. Check it here too.
            by_email = admin.from_("beta_users").select("email,kite_client_id") \
                .ilike("linked_kite_email", kite_email.strip()).limit(1).execute().data
        if by_email:
            beta_row = by_email[0]
        else:
            by_client_id = admin.from_("beta_users").select("email,kite_client_id") \
                .ilike("kite_client_id", (kite_user_id or "").strip()).limit(1).execute().data
            if by_client_id:
                beta_row = by_client_id[0]
    except Exception as e:
        print(f"[KiteLogin] beta_users lookup warning: {e}")
    is_member = bool(beta_row)
    is_new_trial = False  # set True below only when a brand-new trial_users row is created

    if is_member:
        # Oct 23 2026: the existing "unrecognized login" Telegram ping below
        # only ever fires for new TRIAL signups -- a recognized PAID member's
        # first-ever login silently went through with no notification at
        # all. Mirror that alert here, gated on kite_login_log having no row
        # yet for this email (i.e. this really is their first login, not a
        # routine re-login), so Manish gets a signal for both trial and paid
        # without being pinged on every ordinary session.
        try:
            already_seen = admin.from_("kite_login_log").select("email").eq("email", kite_email).limit(1).execute().data
            if not already_seen:
                from services.alert_engine import send_telegram
                # FIX (Oct 24 2026): plain text, not Markdown -- see the
                # note on send_telegram() in alert_engine.py. A real name
                # or email is free-form text Claude/Manish don't control,
                # so there's no safe way to Markdown-escape it; this alert
                # doesn't need bold formatting anyway.
                send_telegram(
                    f"\U0001F4B0 GreekNova: paid member's first login\n"
                    f"Name: {kite_user_name or '-'}\n"
                    f"Kite email: {kite_email or '-'}\n"
                    f"Client ID: {kite_user_id or '-'}\n"
                    f"Matched beta_users row: {beta_row['email']}",
                    markdown=False,
                )
        except Exception as e:
            print(f"[KiteLogin] paid-login telegram notify skipped: {e}")
        # Nov 19 2026: record the member's Zerodha ID / email the first time, and alert (never block) if the same
        # member later logs in with a different Zerodha ID or email. See services/member_identity.py.
        try:
            from services.member_identity import record_member_identity
            from services.alert_engine import send_telegram as _tg
            _did = record_member_identity(admin, beta_row["email"], kite_email, kite_user_id, kite_user_name,
                                          notify=lambda m: _tg(m, markdown=False))
            if _did:
                print(f"[KiteLogin] member identity: {beta_row['email']} {_did}")
        except Exception as e:
            print(f"[KiteLogin] member identity record skipped: {e}")
        try:
            if beta_row["email"] == kite_email:
                admin.from_("beta_users").upsert({"email": kite_email, "name": kite_user_name or kite_email}).execute()
            else:
                # Matched by client ID on a row whose primary-key email is
                # still their original payment email -- link this Kite
                # email to that row instead of touching the primary key.
                admin.from_("beta_users").update({"linked_kite_email": kite_email}).eq("email", beta_row["email"]).execute()
                print(f"[KiteLogin] linked {kite_email} (client {kite_user_id}) to paid row {beta_row['email']}")
        except Exception as e:
            print(f"[KiteLogin] beta_users upsert/link warning: {e}")
    else:
        # Oct 19 2026: nobody's ever blocked here -- the trial below still
        # starts normally -- but ping Manish so he can check whether this
        # is actually a paid customer logging in with an email/Client ID he
        # doesn't recognize yet (a spreadsheet typo, an unregistered ID,
        # etc.) rather than finding out only when they complain.
        #
        # Oct 25 2026 FIX: this used to fire on EVERY login from a non-
        # member, not just their first -- so an existing trial user simply
        # re-opening the app every day re-sent "unrecognized Zerodha login
        # / Started on a 7-day trial" on every single login, even days
        # into an already-running trial (reported: Akshay Satish Patil,
        # trial_start_date Oct 20, still got this exact ping on a routine
        # re-login on Oct 25). Gate it the same way the paid-member ping
        # above already is: only send when kite_login_log has no row yet
        # for this email, i.e. this really is their first-ever login.
        try:
            already_seen_trial = (
                admin.from_("kite_login_log").select("email").eq("email", kite_email).limit(1).execute().data
            )
        except Exception as e:
            print(f"[KiteLogin] kite_login_log lookup (trial notify) warning: {e}")
            already_seen_trial = None

        if not already_seen_trial:
            try:
                from services.alert_engine import send_telegram
                # Oct 19 2026 fix: Telegram's "Markdown" parse_mode treats _ * ` [
                # as formatting characters -- a kite_user_name or kite_email with
                # an underscore (very common in real emails, e.g. john_doe@...)
                # left an odd/invalid entity and Telegram silently rejected the
                # whole message (400, "can't parse entities"), so this ping never
                # actually arrived even though the code ran with no exception
                # until the send() call itself. Escape the few Markdown special
                # characters in every dynamic value before building the message.
                # FIX (Oct 24 2026): plain text -- see send_telegram() note in
                # alert_engine.py. The Oct 19 backslash-escaping fix didn't
                # actually work (legacy Telegram Markdown has no \-escapes),
                # so this kept silently 400-ing on names/emails with an odd
                # number of _ * ` [ characters.
                # Nov 19 2026: a returning user whose trial already ran (an old early-access user, say)
                # does NOT get a new trial -- the gate shows "trial has ended, upgrade". Say so, instead of
                # claiming a new 7-day trial started.
                _old_trial = None
                try:
                    _tr = admin.from_("trial_users").select("trial_expires_date,converted").eq("email", kite_email).limit(1).execute().data
                    _old_trial = _tr[0] if _tr else None
                except Exception:
                    _old_trial = None
                if _old_trial:
                    _tail = (f"Returning trial user: their trial ended on {_old_trial.get('trial_expires_date')}, so they are "
                             f"asked to subscribe (no new trial). If this is a paid customer, add their Client ID "
                             f"and this Kite email (as linked_kite_email) to their beta_users row.")
                else:
                    _tail = ("Started on a 7-day trial. If this is a paid customer, "
                             "add their Client ID to their beta_users row to upgrade them.")
                send_telegram(
                    f"\U0001F514 GreekNova: unrecognized Zerodha login\n"
                    f"Name: {kite_user_name or '-'}\n"
                    f"Kite email: {kite_email or '-'}\n"
                    f"Client ID: {kite_user_id or '-'}\n"
                    + _tail,
                    markdown=False,
                )
            except Exception as e:
                print(f"[KiteLogin] telegram notify skipped: {e}")
        try:
            existing_trial = (
                admin.from_("trial_users").select("email,login_count").eq("email", kite_email).execute().data
            )
        except Exception as e:
            print(f"[KiteLogin] trial_users lookup warning: {e}")
            existing_trial = None

        if existing_trial:
            try:
                from datetime import datetime, timezone
                prev_count = (existing_trial[0] or {}).get("login_count") or 1
                admin.from_("trial_users").update({
                    "last_login_at": datetime.now(timezone.utc).isoformat(),
                    "login_count": int(prev_count) + 1,
                }).eq("email", kite_email).execute()
            except Exception as e:
                print(f"[KiteLogin] trial_users touch warning: {e}")
        else:
            # Oct 14 2026: changed from a 5-TRADING-day trial to a strict
            # 7-CALENDAR-day trial per Manish's call -- the clock runs on
            # real days from first Zerodha login, weekends/holidays included,
            # no extension for non-trading days. Trial users are Zerodha-
            # authenticated like everyone else, so they're still bound by
            # access_gate.py's daily-freshness check on top of this window.
            from utils.market_calendar import today_ist
            from datetime import timedelta
            start = today_ist()
            expires = start + timedelta(days=7)
            try:
                admin.from_("trial_users").insert({
                    "email": kite_email,
                    "name": kite_user_name or kite_email,
                    "kite_user_id": kite_user_id,
                    "trial_start_date": start.isoformat(),
                    "trial_expires_date": expires.isoformat(),
                }).execute()
                print(f"[KiteLogin] new trial for {kite_email}: {start} -> {expires}")
                is_new_trial = True
            except Exception as e:
                print(f"[KiteLogin] trial_users insert warning: {e}")

    # Oct 20 2026: the kite_identities access_token storage below was
    # removed per Manish's explicit call -- it was written on every login
    # for a "pull the user's own positions/holdings later" feature that was
    # never built, and grep across the whole backend confirmed nothing
    # reads it. Keeping an unused per-user access token around is a real
    # liability with no offsetting benefit (an access_token is a live
    # credential for that person's own Zerodha account), so it's cut
    # rather than left as a loose end for any future audit. If a feature
    # like this is ever actually built, add the storage back deliberately
    # at that point, scoped to only what it needs.

    # Oct 14 2026: Zerodha was explicit that without a Zerodha login a user
    # shouldn't see data at all, including someone who logged in earlier and
    # has since logged out of Zerodha. GreekNova's own sign-in (Supabase)
    # stays valid far longer than that, so access_gate.py enforces a separate
    # rule on top of plain membership: anyone who has ever logged in via
    # Zerodha must have done so again TODAY (Asia/Kolkata), checked against
    # this table. Must not block login if it fails -- worst case someone's
    # daily check is a day stale, not that no one can log in.
    try:
        from utils.market_calendar import today_ist
        login_date = today_ist().isoformat()
        admin.from_("kite_login_log").upsert({
            "email": kite_email,
            "kite_user_id": kite_user_id,
            "last_login_date": login_date,
            "last_login_at": "now()",
        }, on_conflict="email").execute()
        # Oct 16 2026: "going in loop from this screen" -- the gate's
        # kite_login_log cache only refreshes every 60s (_MEMBER_TTL), so
        # the very first gated request right after this login could still
        # see yesterday's cached date and bounce the person straight back
        # to /login?error=kite_session_stale. Update the gate's in-memory
        # cache immediately so a request one second after login already
        # sees today's date, not whatever was cached up to a minute ago.
        try:
            from services.access_gate import note_kite_login
            note_kite_login(kite_email, login_date)
        except Exception as e:
            print(f"[KiteLogin] gate cache update failed: {e}")
    except Exception as e:
        print(f"[KiteLogin] kite_login_log upsert failed: {e}")

    try:
        link_res = admin.auth.admin.generate_link({"type": "magiclink", "email": kite_email})
    except Exception as e:
        print(f"[KiteLogin] generate_link failed: {e}")
        raise HTTPException(status_code=500, detail="Could not create session")

    props = getattr(link_res, "properties", None) or link_res.get("properties", {})
    token_hash = getattr(props, "hashed_token", None) if not isinstance(props, dict) else props.get("hashed_token")
    if not token_hash:
        raise HTTPException(status_code=500, detail="Kite login session link missing token")

    # Oct 31 2026: when the DATA account itself (ZERODHA_USER_ID) logs in via
    # the normal button, also save today's token for the server's data session.
    # Only that one account; every other user's token is still discarded.
    data_session_refreshed = False
    try:
        from services.kite_auth import USER_ID as _DATA_USER_ID, TOKEN_FILE, save_token_to_supabase
        if access_token and (kite_user_id or "").strip().upper() == (_DATA_USER_ID or "").strip().upper():
            import json as _json, time as _time
            try:
                with open(TOKEN_FILE, 'w') as f:
                    _json.dump({"access_token": access_token, "timestamp": _time.time(),
                                "date": _time.strftime("%Y-%m-%d")}, f)
            except Exception:
                pass
            save_token_to_supabase(access_token)
            data_session_refreshed = True
            print("[KiteLogin] data-account login: server data token refreshed")
            import threading as _threading
            _threading.Thread(target=_after_data_login, daemon=True).start()
    except Exception as e:
        print(f"[KiteLogin] data token save failed: {e}")

    return {"email": kite_email, "token_hash": token_hash, "is_new_trial": is_new_trial,
            "data_session_refreshed": data_session_refreshed}


@app.get("/me/trial-status")
def me_trial_status(request: Request):
    """Oct 22 2026: lets the frontend show a trial member their own
    countdown ("Trial: N days left, expires Oct 29") instead of them finding
    out only when the gate (access_gate.py) starts 403ing every request on
    expiry day. Reuses the gate's own token verification and access-status
    classification so this never disagrees with what actually gates access.
    Members and signed-out visitors just get a bare status back -- nothing
    to show them, the frontend only renders a badge for trial_active."""
    from services.access_gate import _verify_token, _access_status
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token:
        raise HTTPException(status_code=401, detail="Sign in required")
    email, err = _verify_token(token)
    if err or not email:
        raise HTTPException(status_code=401, detail="Sign in required")

    status = _access_status(email)
    result = {"status": status, "trial_expires_date": None, "days_left": None, "phone_captured": None, "whatsapp_clicked": None}
    if status in ("trial_active", "trial_expired"):
        from utils.db import get_supabase
        row = get_supabase().from_("trial_users")\
            .select("trial_expires_date, phone, whatsapp_clicked_at")\
            .eq("email", email).limit(1).execute()
        if row.data:
            exp = row.data[0]["trial_expires_date"]
            result["trial_expires_date"] = exp
            result["phone_captured"] = bool(row.data[0].get("phone"))
            result["whatsapp_clicked"] = bool(row.data[0].get("whatsapp_clicked_at"))
            if status == "trial_active":
                from utils.market_calendar import today_ist
                from datetime import date
                result["days_left"] = (date.fromisoformat(exp) - today_ist()).days
    elif status == "member":
        # FIX (Oct 24 2026): paid members had no visible countdown at all --
        # expires_at is tracked on beta_users (services/admin_members.py)
        # but never surfaced to the member themselves, only in the admin
        # panel. Informational only, same as the trial badge -- this does
        # NOT gate access; access_gate.py still only checks "is this email
        # in beta_users" (see its own module docstring). Reusing
        # trial_expires_date/days_left as the field names so the one
        # frontend badge component can render either case.
        from utils.db import get_supabase
        row = get_supabase().from_("beta_users")\
            .select("expires_at")\
            .eq("email", email).limit(1).execute()
        if row.data and row.data[0].get("expires_at"):
            from datetime import datetime, timezone
            exp_dt = datetime.fromisoformat(row.data[0]["expires_at"].replace("Z", "+00:00"))
            result["trial_expires_date"] = exp_dt.date().isoformat()
            result["days_left"] = (exp_dt - datetime.now(timezone.utc)).days
    return result


@app.post("/me/update-phone")
def me_update_phone(request: Request, payload: dict = Body(...)):
    """Oct 24 2026: lets a logged-in trial user (or member) share a WhatsApp
    number so support/renewal/expiry outreach can reach them directly --
    Kite's OAuth profile never returns a phone number, so this is the only
    way it gets captured. Optional/skippable on the frontend by design: the
    Zerodha-only login is a selling point (zero extra friction), so this
    must never become a second mandatory signup field."""
    from services.access_gate import _verify_token, _access_status
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token:
        raise HTTPException(status_code=401, detail="Sign in required")
    email, err = _verify_token(token)
    if err or not email:
        raise HTTPException(status_code=401, detail="Sign in required")

    raw_phone = str(payload.get("phone", "")).strip()
    digits = re.sub(r"[^0-9]", "", raw_phone)
    # Accept a bare 10-digit Indian mobile, or the same with a 91/0 prefix.
    if digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    if len(digits) != 10 or digits[0] not in "6789":
        raise HTTPException(status_code=400, detail="Enter a valid 10-digit Indian mobile number")

    status = _access_status(email)
    from utils.db import get_supabase
    sb = get_supabase()
    if status in ("trial_active", "trial_expired"):
        sb.from_("trial_users").update({"phone": digits}).eq("email", email).execute()
    elif status in ("member", "member_expired"):
        sb.from_("beta_users").update({"mobile": digits}).eq("email", email).execute()
    else:
        raise HTTPException(status_code=403, detail="No active trial or membership found for this account")
    return {"ok": True}


@app.post("/me/whatsapp-clicked")
def me_whatsapp_clicked(request: Request):
    """Nov 23 2026: records that a trial member tapped the "Join the WhatsApp
    trial group" button, so the in-app card stops showing for them and we can
    see how many trial members actually reach the group. WhatsApp itself never
    tells us who joined, so a tap is the closest signal we have. Trial users only."""
    from services.access_gate import _verify_token, _access_status
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token:
        raise HTTPException(status_code=401, detail="Sign in required")
    email, err = _verify_token(token)
    if err or not email:
        raise HTTPException(status_code=401, detail="Sign in required")
    if _access_status(email) not in ("trial_active", "trial_expired"):
        return {"ok": False}
    from utils.db import get_supabase
    from datetime import datetime, timezone
    get_supabase().from_("trial_users").update(
        {"whatsapp_clicked_at": datetime.now(timezone.utc).isoformat()}
    ).eq("email", email).is_("whatsapp_clicked_at", "null").execute()
    return {"ok": True}


@app.get("/chart-data/{symbol}")
def chart_data(symbol: str, interval: str = "day", range: str = "6m"):
    from api.chart_data import get_chart_data
    return get_chart_data(symbol.upper(), interval, range)

@app.get("/cpr-levels/{symbol}")
def cpr_levels(symbol: str):
    from api.cpr import get_cpr_levels_for_symbol
    return get_cpr_levels_for_symbol(symbol.upper())

@app.get("/method-study")
def method_study(symbol: str = "ALL"):
    """Dec 22 2026, TRIAL: past behaviour of common price rules (daily bars only)."""
    from services.method_study import get_method_study
    try:
        return get_method_study(symbol)
    except Exception as e:
        print(f"[method_study] failed: {e}")
        return {"error": "Could not load the study right now"}


@app.get("/index-ratio")
def index_ratio(a: str = "BANKNIFTY", b: str = "NIFTY", days: int = 120):
    from api.index_ratio import get_index_ratio
    try:
        return get_index_ratio(a, b, days)
    except Exception as e:
        print(f"[INDEX-RATIO] failed: {e}")
        return {"error": "Could not load", "daily": [], "today": []}

@app.get("/index-data")
def index_data():
    import time
    # FIX (Oct 24 2026): "page loading is repetitive" -- this endpoint does
    # 2-3 sequential Supabase round trips (NIFTY FUT timestamp lookup,
    # SENSEX-completeness check, then the batch OI+cmp fetch), measured at
    # Railway p50 ~7-8s and spiking to 29s under load. The 60s cache was
    # never wrong, but it's too short to matter once market hours end --
    # outside trading hours the underlying oi_snapshots data literally
    # cannot change (capture only runs during market hours), so every
    # request past the first one in a given evening/weekend was paying the
    # full multi-second cost for an answer that was already sitting in
    # cache, unchanged, for hours. Extend the TTL to 10 minutes whenever
    # it's not a live trading session.
    from utils.market_calendar import is_trading_day, today_ist
    from datetime import datetime
    import pytz
    _ist_now = datetime.now(pytz.timezone("Asia/Kolkata"))
    _market_hours_now = is_trading_day(today_ist()) and (9, 15) <= (_ist_now.hour, _ist_now.minute) <= (15, 30)
    cache_ttl = 60 if _market_hours_now else 600
    cache = getattr(index_data, '_cache', None)
    cache_time = getattr(index_data, '_cache_time', 0)
    # Dec 30 2026: official closes for the price on the cards after hours; "cmps" stays the price the options were read at.
    # Added on the way out, so a saved copy never carries last night's close into the session.
    def _with_closes(res):
        from utils.final_price import official_closes
        _oc = official_closes(get_supabase())
        return {**res, "closes": {k: _oc[k] for k in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX") if k in _oc}}

    if cache and (time.time() - cache_time) < cache_ttl:
        return _with_closes(cache)

    supabase = get_supabase()
    try:
        # BUG FIX (Sep 12 2026): this query intermittently throws
        # httpx.RemoteProtocolError (ConnectionTerminated) -- a transient
        # Supabase/PostgREST connection reset, unrelated to query cost (this
        # is a simple indexed lookup). Previously any such failure fell all
        # the way to the outer except and returned an empty-but-200 payload,
        # which is indistinguishable from "no data" to the frontend and left
        # the Market Pulse homepage stuck on "Loading index data..." even
        # though the underlying oi_snapshots rows were there all along. One
        # retry clears it in practice since the reset doesn't repeat back
        # to back.
        # BUG FIX (Oct 12 2026): picking the single latest NIFTY FUT
        # timestamp and trusting it to be a complete snapshot for every
        # index broke in practice -- some capture cycles write TWO distinct
        # NIFTY FUT timestamps a few hundred ms to a couple seconds apart
        # (one complete batch with all 5 indices, one partial batch missing
        # SENSEX, most likely from SENSEX's separate BFO instrument/quote
        # fetch occasionally lagging or failing independently of NFO's).
        # When the partial, SENSEX-less write happens to land LATER than
        # the complete one, this picked it as "latest" and the exact-
        # timestamp join below returned zero SENSEX rows -- silently
        # dropping SENSEX's card from the Market Pulse homepage for up to
        # one 5-min cycle, reported live by Manish on a Monday open.
        # Fix: scan back through the last few distinct NIFTY FUT
        # timestamps (newest first) and use the first one that SENSEX also
        # has a FUT row at, instead of blindly trusting the newest.
        def _fetch_recent_nifty_fut_timestamps():
            return supabase.from_("oi_snapshots")\
                .select("timestamp")\
                .eq("symbol", "NIFTY")\
                .eq("option_type", "FUT")\
                .order("timestamp", desc=True)\
                .limit(10)\
                .execute()
        try:
            ts_res = _fetch_recent_nifty_fut_timestamps()
        except Exception as e:
            print(f"[INDEX-DATA] timestamp query failed, retrying once: {e}")
            ts_res = _fetch_recent_nifty_fut_timestamps()
        if not ts_res.data:
            return {"timestamp": None, "rows": [], "cmps": []}
        candidate_timestamps = [r["timestamp"] for r in ts_res.data]
        ts = candidate_timestamps[0]
        try:
            sensex_ts_res = supabase.from_("oi_snapshots")\
                .select("timestamp")\
                .eq("symbol", "SENSEX")\
                .eq("option_type", "FUT")\
                .in_("timestamp", candidate_timestamps)\
                .execute()
            sensex_timestamps = {r["timestamp"] for r in (sensex_ts_res.data or [])}
            for cand in candidate_timestamps:
                if cand in sensex_timestamps:
                    ts = cand
                    break
            else:
                print(f"[INDEX-DATA] none of the last {len(candidate_timestamps)} NIFTY FUT timestamps have a matching SENSEX row -- falling back to the latest NIFTY-only one")
        except Exception as e:
            print(f"[INDEX-DATA] SENSEX-completeness check failed, using latest NIFTY FUT timestamp: {e}")

        # Fetch index OI data + CMP in parallel
        from concurrent.futures import ThreadPoolExecutor
        # BUG FIX (Sep 12 2026): the ts_res retry above wasn't enough -- the
        # ConnectionTerminated reset was actually landing here just as often,
        # in these parallel batch queries, which had no retry at all. Each
        # one now retries once on its own thread.
        def fetch_oi_batch(rng):
            def _q():
                return supabase.from_("oi_snapshots")\
                    .select("symbol,strike,option_type,oi,volume,last_price,expiry")\
                    .eq("timestamp", ts)\
                    .in_("symbol", ["NIFTY","BANKNIFTY","FINNIFTY","MIDCPNIFTY","SENSEX"])\
                    .range(rng[0], rng[1])\
                    .execute()
            try:
                return _q()
            except Exception as e:
                print(f"[INDEX-DATA] oi_batch {rng} failed, retrying once: {e}")
                return _q()
        def fetch_cmps():
            def _q():
                return supabase.from_("cmp_prices")\
                    .select("symbol,cmp")\
                    .order("timestamp", desc=True)\
                    .limit(200)\
                    .execute()
            try:
                return _q()
            except Exception as e:
                print(f"[INDEX-DATA] cmps failed, retrying once: {e}")
                return _q()

        with ThreadPoolExecutor(max_workers=3) as ex:
            f1 = ex.submit(fetch_oi_batch, (0, 999))
            f2 = ex.submit(fetch_oi_batch, (1000, 1999))
            f3 = ex.submit(fetch_cmps)
            b1, b2, cmps = f1.result(), f2.result(), f3.result()

        rows = (b1.data or []) + (b2.data or [])
        result = {"timestamp": ts, "rows": rows, "cmps": cmps.data or []}
        index_data._cache = result
        index_data._cache_time = time.time()
        return _with_closes(result)
    except Exception as e:
        print(f"[INDEX-DATA] Error: {e}")
        return {"timestamp": None, "rows": [], "cmps": []}

@app.get("/options-jungle")
def options_jungle(oi_threshold: float = 10.0, vol_threshold: float = 50.0, date: str = None, strike_zone: str = "all"):
    from api.options_jungle import get_options_jungle
    # Dec 11 2026: was uncached, so every visit re-ran a ~30s full scan. Now one shared copy per filter
    # combination (60s live / 10 min closed); an expired copy is served instantly while it refreshes behind.
    return _swr_cached(f"jungle|{oi_threshold}|{vol_threshold}|{date}|{strike_zone}",
                       lambda: get_options_jungle(oi_threshold, vol_threshold, date, strike_zone),
                       ttl_market=60, ttl_closed=600)

@app.get("/relative-strength")
def relative_strength(benchmark: str = "NIFTY"):
    from api.relative_strength import get_relative_strength
    return get_relative_strength(benchmark)

@app.get("/iv-analysis")
def iv_analysis_all(date: str = None):
    from api.iv_analysis import get_iv_analysis
    return get_iv_analysis(symbol=None, date=date)

@app.get("/iv-analysis/{symbol}")
def iv_analysis_symbol(symbol: str, date: str = None):
    from api.iv_analysis import get_iv_analysis
    return get_iv_analysis(symbol=symbol.upper(), date=date)

@app.post("/ask-claude")
async def ask_claude(request: dict):
    import os
    import anthropic
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        return {"error": "ANTHROPIC_API_KEY not set in environment"}
    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=3000,
            system=request.get("system", ""),
            messages=request.get("messages", []),
        )
        return {"content": response.content[0].text}
    except Exception as e:
        return {"error": str(e)}

@app.get("/ask-context/{symbol}")
def ask_context(symbol: str = "NIFTY"):
    from api.ask_context import get_ask_context
    return get_ask_context(symbol.upper())

@app.get("/ask-context")
def ask_context_default():
    from api.ask_context import get_ask_context
    return get_ask_context("NIFTY")

@app.get("/radar-cache-clear")
def radar_cache_clear():
    from api.positional_radar import clear_radar_cache
    return clear_radar_cache()

@app.get("/oi-buildup/{symbol}")
def oi_buildup(symbol: str, days: int = 15):
    from utils.db import get_supabase
    from datetime import datetime, timezone, timedelta
    from collections import defaultdict
    supabase = get_supabase()

    # Get last N+1 trading days with FUT snapshots
    hist_start = (datetime.now(timezone.utc) - timedelta(days=days + 10)).strftime('%Y-%m-%d')
    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')

    # Fetch all FUT snapshots for this symbol in date range
    rows = supabase.from_("oi_snapshots")\
        .select("timestamp, oi, last_price, expiry")\
        .eq("symbol", symbol.upper())\
        .eq("option_type", "FUT")\
        .gte("timestamp", f"{hist_start}T00:00:00+00:00")\
        .lte("timestamp", f"{today}T23:59:59+00:00")\
        .order("timestamp", desc=False)\
        .limit(50000)\
        .execute()

    if not rows.data:
        return {"symbol": symbol.upper(), "days": 0, "data": []}

    # Group by date + expiry — pick nearest active expiry per day
    date_expiry_map = defaultdict(lambda: defaultdict(list))
    for r in rows.data:
        date_str = r["timestamp"][:10]
        expiry = str(r.get("expiry") or "")
        if expiry >= date_str:  # only future/same-day expiries
            date_expiry_map[date_str][expiry].append(r)

    # For each date pick nearest expiry (smallest expiry >= that date)
    date_map = {}
    for date_str, expiry_groups in date_expiry_map.items():
        nearest = min(expiry_groups.keys())
        date_map[date_str] = expiry_groups[nearest]

    # Build daily summary — FUT OI only
    daily = []
    for date_str in sorted(date_map.keys()):
        snaps = date_map[date_str]
        first = snaps[0]
        last = snaps[-1]
        open_oi = int(first.get("oi") or 0)
        close_oi = int(last.get("oi") or 0)
        open_price = float(first.get("last_price") or 0)
        close_price = float(last.get("last_price") or 0)
        daily.append({
            "date": date_str,
            "open_oi": open_oi,
            "close_oi": close_oi,
            "open_price": open_price,
            "close_price": close_price,
        })

    def classify(oi, price):
        MIN = 0.3
        if oi > 0 and price >= MIN:  return "LONG_BUILDUP",   "Long Buildup"
        if oi > 0 and price <= -MIN: return "SHORT_BUILDUP",  "Short Buildup"
        if oi < 0 and price >= MIN:  return "SHORT_COVERING", "Short Covering"
        if oi < 0 and price <= -MIN: return "LONG_UNWINDING", "Long Unwinding"
        return "NEUTRAL", "Neutral"

    data = []
    for i in range(1, len(daily)):
        today_d = daily[i]
        prev_d = daily[i - 1]

        # FUT OI change: prev day close OI → today close OI
        prev_close_oi = prev_d["close_oi"]
        today_close_oi = today_d["close_oi"]
        oi_chg_pct = round((today_close_oi - prev_close_oi) / prev_close_oi * 100, 2) if prev_close_oi > 0 else 0

        # Price change: today open → today close (candle body — more accurate for signal classification)
        today_open_price = today_d["open_price"]
        today_close_price = today_d["close_price"]
        price_chg_pct = round((today_close_price - today_open_price) / today_open_price * 100, 2) if today_open_price > 0 else 0

        sig, label = classify(oi_chg_pct, price_chg_pct)

        data.append({
            "date":          today_d["date"],
            "oi_chg_pct":    oi_chg_pct,
            "price_chg_pct": price_chg_pct,
            "close_price":   today_close_price,
            "close_oi":      today_close_oi,
            "signal":        sig,
            "label":         label,
        })

    # Filter to current series only — avoids rollover confusion
    try:
        from api.positional_radar import get_current_expiry, get_series_start
        import datetime as _dt
        _today = _dt.date.today()
        _expiry = get_current_expiry(_today)
        _series_start = get_series_start(_expiry)
        data = [d for d in data if d["date"] > _series_start]
    except Exception as e:
        print(f"[OI Buildup] Series filter failed: {e}")
        data = data[-days:]

    return {"symbol": symbol.upper(), "days": len(data), "data": data}

@app.get("/positional-volume-alert")
def positional_volume_alert():
    from utils.db import get_supabase
    from datetime import datetime, timezone, timedelta
    from collections import defaultdict
    supabase = get_supabase()

    today = datetime.now(timezone.utc).strftime('%Y-%m-%d')

    # Get last 21 days of daily OI summary for all symbols
    hist_start = (datetime.now(timezone.utc) - timedelta(days=35)).strftime('%Y-%m-%d')
    rows = supabase.from_("daily_oi_summary")\
        .select("symbol, trade_date, total_volume, fut_vol, oi_chg_pct, price_chg_pct, close_price")\
        .gte("trade_date", hist_start)\
        .order("trade_date", desc=False)\
        .limit(10000)\
        .execute()

    # Group by symbol
    sym_rows = defaultdict(list)
    for r in (rows.data or []):
        sym_rows[r["symbol"]].append(r)

    # Get today's positional radar for context
    try:
        from api.positional_radar import get_positional_radar
        radar_data = get_positional_radar(min_consec=0)
        radar_map = {r["symbol"]: r for r in radar_data.get("results", [])}
    except:
        radar_map = {}

    alerts = []
    for sym, sym_data in sym_rows.items():
        # Sort by date
        sym_data = sorted(sym_data, key=lambda x: x["trade_date"])

        # Need at least 21 days for 20D avg
        if len(sym_data) < 5:
            continue

        today_row = sym_data[-1]  # last available trading day
        today_vol = int(today_row.get("fut_vol") or today_row.get("total_volume") or 0)
        if today_vol == 0:
            continue

        # Historical rows (exclude today)
        hist = sym_data[:-1]
        hist_vols = [int(r.get("fut_vol") or r.get("total_volume") or 0) for r in hist if (r.get("fut_vol") or r.get("total_volume") or 0) > 0]

        if len(hist_vols) < 5:
            continue

        avg_10d = sum(hist_vols[-10:]) / len(hist_vols[-10:]) if len(hist_vols) >= 10 else None
        avg_20d = sum(hist_vols[-20:]) / len(hist_vols[-20:]) if len(hist_vols) >= 20 else None

        # Check thresholds
        ratio_10d = round(today_vol / avg_10d, 2) if avg_10d and avg_10d > 0 else 0
        ratio_20d = round(today_vol / avg_20d, 2) if avg_20d and avg_20d > 0 else 0

        # Must exceed 1.5x either avg
        if ratio_10d < 1.5 and ratio_20d < 1.5:
            continue

        # OI confirmation — must have meaningful OI change
        oi_chg = float(today_row.get("oi_chg_pct") or 0)
        if abs(oi_chg) < 2.0:
            continue

        # Tier
        best_ratio = max(ratio_10d, ratio_20d)
        if ratio_20d >= 2.0:
            tier = "🔴 Elite"
            tier_color = "RED"
        elif ratio_20d >= 1.5:
            tier = "🟠 Strong"
            tier_color = "ORANGE"
        elif ratio_10d >= 2.0:
            tier = "🟡 Notable"
            tier_color = "AMBER"
        else:
            tier = "⚪ Watch"
            tier_color = "GRAY"

        # Radar context
        radar = radar_map.get(sym, {})

        alerts.append({
            "symbol":           sym,
            "today_vol":        today_vol,
            "avg_10d":          round(avg_10d) if avg_10d else None,
            "avg_20d":          round(avg_20d) if avg_20d else None,
            "ratio_10d":        ratio_10d,
            "ratio_20d":        ratio_20d,
            "best_ratio":       best_ratio,
            "oi_chg_pct":       round(oi_chg, 2),
            "price_chg_pct":    round(float(today_row.get("price_chg_pct") or 0), 2),
            "close_price":      float(today_row.get("close_price") or 0),
            "tier":             tier,
            "tier_color":       tier_color,
            # Radar context
            "in_radar":         sym in radar_map,
            "radar_signal":     radar.get("signal"),
            "radar_bias":       radar.get("bias"),
            "radar_conviction": radar.get("conviction_label"),
            "radar_consec":     radar.get("consec_days"),
            "radar_consistency": radar.get("consistency_pct"),
        })

    # Sort: radar stocks first, then by best ratio
    alerts.sort(key=lambda x: (-int(x["in_radar"]), -x["best_ratio"]))

    return {
        "date":   today,
        "total":  len(alerts),
        "alerts": alerts
    }

@app.get("/watch-today")
def watch_today():
    from api.watch_today import get_watch_today
    from utils.db import get_supabase
    return get_watch_today(get_supabase())

@app.get("/clear-radar-cache")
def clear_radar_cache_endpoint():
    from api.positional_radar import clear_radar_cache
    return clear_radar_cache()

@app.get("/positional-radar")
def positional_radar(min_consec: int = 0):
    from api.positional_radar import get_positional_radar
    return get_positional_radar(min_consec=min_consec)

@app.get("/admin/data-quality")
def admin_data_quality(kind: str = "evening", notify: int = 0, force: int = 1):
    """Run the daily data-quality checks on demand and return the results (no Telegram unless notify=1).
    Without arguments it runs the evening checks against the last trading day."""
    from services.data_quality import run_data_quality
    return {"kind": kind, "results": run_data_quality(get_supabase(), kind=kind, notify=bool(notify), force=bool(force))}


@app.get("/admin/official-close-sync")
def admin_official_close_sync(date: str, mode: str = "dry"):
    """Make close, % change, signal and next-day CPR match NSE's file for one day. mode=dry (default) only reports."""
    from services.official_close_sync import sync_official_close
    return sync_official_close(get_supabase(), date, dry_run=(mode != "write"))


@app.get("/admin/fill-missing-day")
def admin_fill_missing_day(date: str, symbols: str = "", mode: str = "dry"):
    """Add rows missing for a past day from NSE's files; never changes a row we hold. mode=dry (default) only reports."""
    from services.fill_missing_days import fill_missing_day
    return fill_missing_day(get_supabase(), date, [x.strip() for x in symbols.split(",") if x.strip()], dry=(mode != "write"))


@app.get("/admin/fut-oi-final")
def admin_fut_oi_final(date: str, mode: str = "dry"):
    """Bring one day's stored futures OI (near, next, % and label) to NSE's final file. mode=dry (default) only reports."""
    from services.fut_oi_final import run_fut_oi_final
    return {"date": date, "mode": mode, "result": run_fut_oi_final(get_supabase(), start=date, end=date, dry_run=(mode != "write"))}


@app.get("/admin/oi-audit")
def admin_oi_audit(date: str):
    """Read-only: stored closing futures OI and % change for one day against NSE's final F&O file."""
    from services.oi_audit import audit_oi
    return audit_oi(get_supabase(), date)


@app.get("/admin/bars-check")
def admin_bars_check(days: int = 5, symbols: str = "HINDALCO,RELIANCE,DATAPATTNS"):
    """Read-only: compare spot_daily_bars with NSE's cash end-of-day file for the last `days` sessions."""
    from services.bars_check import run_bars_check
    return {"results": run_bars_check(get_supabase(), days=min(days, 8), sample={x.strip().upper() for x in symbols.split(",") if x.strip()})}


@app.get("/admin/bars-final")
def admin_bars_final(start: str, end: str, mode: str = "dry", symbols: str = "HINDALCO,RELIANCE,DATAPATTNS", background: int = 0):
    """Make spot_daily_bars match NSE's cash end-of-day file for start..end. mode=dry (default) only reports;
    mode=write updates. Limited to 40 calendar days per call."""
    from datetime import datetime as _d
    if background and mode == "write":
        from services.bars_final import run_bars_history_background
        run_bars_history_background(get_supabase(), start, end)
        return {"started": True, "watch": "job_status bars_final_history"}
    if (_d.strptime(end, "%Y-%m-%d") - _d.strptime(start, "%Y-%m-%d")).days > 40:
        return {"error": "range too long; max 40 days per call"}
    from services.bars_final import run_bars_final
    return run_bars_final(get_supabase(), start, end, dry_run=(mode != "write"),
                          sample={x.strip().upper() for x in symbols.split(",") if x.strip()})


@app.get("/admin/refresh-eod-caches")
def admin_refresh_eod_caches():
    """Rebuild the saved/in-memory copies of end-of-day numbers (Positional, Radar, Delivery Confluence,
    Vol+OI Breakout). The nightly final-OI job calls this itself; this is for a manual run."""
    from services.fut_oi_final import refresh_eod_caches
    return refresh_eod_caches(get_supabase())


@app.get("/data-status")
def data_status():
    """Small status for the 'Live / Finalising / Final' tag next to MARKET CLOSED on the Pulse page.
    state: live (market open), finalising (today closed, final figures not written yet),
    final (final figures written for `for_date`), provisional (a past day that never got final figures)."""
    import pytz
    from datetime import datetime as _dtm
    from utils.market_calendar import today_ist, is_trading_day, get_prev_trading_day
    now = _dtm.now(pytz.timezone("Asia/Kolkata"))
    today = today_ist()
    mins = now.hour * 60 + now.minute
    if is_trading_day(today) and 9 * 60 + 15 <= mins < 15 * 60 + 30:
        return {"state": "live", "for_date": today.isoformat()}
    if is_trading_day(today) and mins >= 15 * 60 + 30:
        ref = today
    else:
        ref = get_prev_trading_day(today)
    # Both have to be in: the futures OI file and the official closes. OI can now arrive first (from 18:45), closes at 19:30.
    got = {}
    try:
        for r in get_supabase().from_("job_status").select("job_name,detail,last_run_at").in_("job_name", ["fut_oi_final", "bars_final"]).execute().data or []:
            got[r["job_name"]] = ((r.get("detail") or "")[:10], str(r.get("last_run_at") or ""))
    except Exception as e:
        print(f"[data-status] read failed: {e}")
    if len(got) == 2 and all(d >= ref.isoformat() for d, _ in got.values()):
        return {"state": "final", "for_date": ref.isoformat(),
                "at": max(t for _, t in got.values()) if all(d == ref.isoformat() for d, _ in got.values()) else None}
    return {"state": "finalising" if ref == today else "provisional", "for_date": ref.isoformat()}


@app.get("/market-status")
def market_status():
    from utils.market_calendar import get_market_status
    return get_market_status()


@app.get("/symbols")
def get_symbols():
    """Permanent public endpoint: the live, currently-tracked F&O universe
    (indices + stocks) plus current lot sizes, refreshed daily by the
    8:35am/8:40am Kite sync jobs. Single source of truth for the frontend's
    search/autocomplete lists and lot-size lookups, so neither goes stale."""
    from services.fno_universe import LOT_SIZES
    return {
        "indices": INDICES,
        "stocks": TOP30,
        "all": INDICES + TOP30,
        "lot_sizes": LOT_SIZES,
    }

@app.get("/delivery-confluence")
def delivery_confluence():
    from api.delivery_confluence import get_delivery_confluence
    from utils.db import get_supabase
    return get_delivery_confluence(get_supabase())

@app.get("/stock-intel/{symbol}")
def stock_intel(symbol: str):
    """Unified stock intelligence — aggregates all signals for one symbol."""
    from utils.db import get_supabase
    import pytz
    from datetime import datetime, timedelta
    supabase = get_supabase()
    sym = symbol.upper()
    ist = pytz.timezone("Asia/Kolkata")
    today = datetime.now(ist).date()

    # Last trading day
    try:
        from utils.market_calendar import is_trading_day
        check = today
        if not is_trading_day(check):
            check -= timedelta(days=1)
            while not is_trading_day(check):
                check -= timedelta(days=1)
        last_trading_day = check.isoformat()
    except:
        last_trading_day = today.isoformat()

    result = {"symbol": sym, "last_trading_day": last_trading_day}

    # ── 1. FUT Signal (today) ─────────────────────────────────────────
    try:
        fut_res = supabase.from_("daily_oi_summary")\
            .select("trade_date, fut_signal, fut_oi_chg_pct, fut_oi_chg_pct_next, fut_oi_close, fut_oi_close_next, price_chg_pct, close_price, fut_vol")\
            .eq("symbol", sym)\
            .eq("trade_date", last_trading_day)\
            .limit(1).execute()
        _fut_row = fut_res.data[0] if fut_res.data else None
        if _fut_row is not None:
            _next_raw = _fut_row.get("fut_oi_chg_pct_next")
            _oi_next = float(_next_raw) if _next_raw is not None else None
            _oi_now = float(_fut_row.get("fut_oi_chg_pct") or 0)
            from utils.oi_math import combined_oi_pct
            _fut_row["fut_oi_chg_pct_combined"] = combined_oi_pct(_fut_row.get("fut_oi_close"), _oi_now, _fut_row.get("fut_oi_close_next"), _oi_next)
            # Nov 23 2026: expiry day -> real day-over-day change in total (near + next) OI, matching the stored signal
            try:
                from datetime import datetime as _dty
                from utils.oi_math import is_real_expiry_day, totals_change_pct
                _dd = _dty.strptime(str(_fut_row["trade_date"])[:10], "%Y-%m-%d").date()
                if is_real_expiry_day(_dd):
                    _pv = supabase.from_("daily_oi_summary").select("fut_oi_close, fut_oi_close_next") \
                        .eq("symbol", sym).lt("trade_date", str(_fut_row["trade_date"])[:10]) \
                        .order("trade_date", desc=True).limit(1).execute().data
                    if _pv:
                        _tc = totals_change_pct(_fut_row, _pv[0])
                        if _tc is not None:
                            _fut_row["fut_oi_chg_pct_combined"] = _tc
            except Exception:
                pass
        result["fut_signal"] = _fut_row
    except:
        result["fut_signal"] = None

    # ── 2. Signal History (last 20 days) ──────────────────────────────
    try:
        hist_res = supabase.from_("daily_oi_summary")\
            .select("trade_date, fut_signal, fut_oi_chg_pct, price_chg_pct, fut_price_chg_pct, close_price, fut_vol")\
            .eq("symbol", sym)\
            .order("trade_date", desc=True)\
            .limit(20).execute()
        vols = [int(r.get("fut_vol") or 0) for r in (hist_res.data or [])[1:6] if r.get("fut_vol")]
        avg_vol = sum(vols) / len(vols) if vols else 0
        history = []
        for r in (hist_res.data or []):
            vol = int(r.get("fut_vol") or 0)
            # Oct 16 2026: show the FUT contract's own price move
            # (fut_price_chg_pct), not cash price_chg_pct -- this is the
            # same basis-mismatch class fixed Oct 6/15 2026 in
            # api/positional_intelligence.py's Stealth Buildup / Volume
            # Breakout cards. Those cards already switched to
            # fut_price_chg_pct because they're paired with FUT OI change;
            # this history feed (the "FUT Signal History" popup) was still
            # reading cash price_chg_pct, so the popup and the card could
            # show different, even opposite-signed, "Price Chg" for the
            # exact same symbol/day (confirmed live: LTF -0.04% card vs
            # -3.42% popup on Oct 16). Fall back to cash price_chg_pct only
            # for older rows predating the fut_price_chg_pct column.
            _fut_pc = r.get("fut_price_chg_pct")
            _price_chg = float(_fut_pc) if _fut_pc is not None else float(r.get("price_chg_pct") or 0)
            # Nov 3 2026: same Stealth test as api/positional_intelligence.py (EOD branch): futures OI up and the
            # CASH price move within 1% -- keep these thresholds in sync with that file.
            _oi_chg = float(r.get("fut_oi_chg_pct") or 0)
            _cash_pc = float(r.get("price_chg_pct") or 0)
            _stealth = None
            if _oi_chg > 0 and abs(_cash_pc) <= 1.0:
                if _oi_chg >= 2.0 and abs(_cash_pc) <= 0.5:
                    _stealth = "ELITE"
                elif _oi_chg >= 1.5:
                    _stealth = "STRONG"
                elif _oi_chg >= 1.0:
                    _stealth = "WATCH"
            history.append({
                "stealth": _stealth,
                "cash_price_chg": round(_cash_pc, 2),
                "date": r["trade_date"],
                "signal": r.get("fut_signal") or "NEUTRAL",
                "fut_oi_chg": round(float(r.get("fut_oi_chg_pct") or 0), 2),
                "price_chg": round(_price_chg, 2),
                "close_price": round(float(r.get("close_price") or 0), 2),
                "volume": vol,
                "vol_ratio": round(vol / avg_vol, 2) if avg_vol > 0 else None,
            })
        result["signal_history"] = history
    except:
        result["signal_history"] = []

    # ── 3. Delivery ───────────────────────────────────────────────────
    try:
        del_res = supabase.from_("delivery_data")\
            .select("trade_date, delivery_pct")\
            .eq("symbol", sym)\
            .order("trade_date", desc=True)\
            .limit(5).execute()
        result["delivery"] = del_res.data or []
    except:
        result["delivery"] = []

    # ── 4. CPR ────────────────────────────────────────────────────────
    try:
        cpr_res = supabase.from_("cpr_levels")\
            .select("trade_date, tc, bc, pivot, width_pct, cpr_trend, cpr_status")\
            .eq("symbol", sym)\
            .order("trade_date", desc=True)\
            .limit(1).execute()
        result["cpr"] = cpr_res.data[0] if cpr_res.data else None
    except:
        result["cpr"] = None

    # ── 5. UOA ────────────────────────────────────────────────────────────
    try:
        uoa_data = uoa()
        result["uoa"] = [s for s in (uoa_data.get("signals") or []) if s.get("symbol") == sym]
    except:
        result["uoa"] = []

    # ── 6. Options Jungle — writing signals ───────────────────────────────
    try:
        from api.options_jungle import get_options_jungle
        jungle = _swr_cached("jungle", get_options_jungle)
        sym_jungle = [s for s in (jungle.get("oi_spikes") or []) if s.get("symbol") == sym]
        result["jungle"] = sym_jungle
        result["put_writing"] = [s for s in sym_jungle if s.get("interpretation") == "PUT_WRITING"]
        result["call_writing"] = [s for s in sym_jungle if s.get("interpretation") == "CALL_WRITING"]
    except:
        result["jungle"] = []
        result["put_writing"] = []
        result["call_writing"] = []

    # ── 7. Max Pain ───────────────────────────────────────────────────────
    try:
        from api.max_pain import get_max_pain_all
        mp_data = _swr_cached("maxpain", get_max_pain_all)
        mp_item = next((s for s in (mp_data.get("symbols") or []) if s.get("symbol") == sym), None)
        result["max_pain"] = mp_item
    except:
        result["max_pain"] = None

    return result

@app.get("/rollover")
def rollover():
    from api.rollover import get_rollover
    from services.rollover_report import last_report
    from utils.db import get_supabase
    out = get_rollover(get_supabase())
    if isinstance(out, dict):
        out["last_report"] = last_report(get_supabase())
    return out

@app.get("/rollover/report")
def rollover_report():
    """Excel of the last finished monthly expiry. Behind the member gate like every other route."""
    from services.rollover_report import get_report
    from utils.db import get_supabase
    info, data = get_report(get_supabase())
    if not data:
        raise HTTPException(status_code=404, detail="No finished expiry to report yet")
    return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{info["filename"]}"', "Cache-Control": "private, no-store"})

@app.get("/eod-report")
def eod_report(date: str = None):
    from api.eod_report import get_eod_report
    from utils.db import get_supabase
    return get_eod_report(get_supabase(), date)

@app.get("/positional-intelligence")
def positional_intelligence(min_consec: int = 0):
    from api.positional_intelligence import get_positional_intelligence
    return get_positional_intelligence(min_consec=min_consec)

@app.get("/stock-signal-history/{symbol}")
def stock_signal_history(symbol: str, days: int = 20):
    """
    Returns day-by-day FUT signal history for a single stock.
    Used by the Positional Intelligence signal history popup.
    """
    from datetime import datetime, timedelta
    from utils.db import get_supabase
    import pytz

    try:
        supabase = get_supabase()
        ist = pytz.timezone('Asia/Kolkata')
        today = datetime.now(ist).date().isoformat()
        start = (datetime.now(ist).date() - timedelta(days=60)).isoformat()

        result = supabase.from_("daily_oi_summary") \
            .select("trade_date, fut_oi_chg_pct, price_chg_pct, fut_price_chg_pct, fut_signal, close_price, fut_vol, fut_oi_close, fut_oi_close_next, fut_oi_chg_pct_next") \
            .eq("symbol", symbol.upper()) \
            .gte("trade_date", start) \
            .lte("trade_date", today) \
            .order("trade_date", desc=True) \
            .limit(days) \
            .execute()

        rows = result.data or []

        # Nov 23 2026: rollover week. Near-month OI drains into the next month, so the near-month change alone reads
        # as a big fall (INFY on expiry day: -28% and 'Short Covering' while near + next month was UP). The stored
        # signal is already judged on near + next month combined on those days, so show the same combined change here.
        def _rollover_oi_chg(r, prev=None):
            try:
                from datetime import datetime as _dt
                from api.positional_radar import get_current_expiry
                from services.fut_oi_final import ROLLOVER_DAYS
                from utils.oi_math import combined_oi_pct
                d = _dt.strptime(str(r["trade_date"])[:10], "%Y-%m-%d").date()
                exp = _dt.strptime(get_current_expiry(d), "%Y-%m-%d").date()
                if not (0 <= (exp - d).days <= ROLLOVER_DAYS):
                    return None
                # Nov 23 2026: on the expiry day itself use the real day-over-day change in total (near + next) OI,
                # the same basis the stored signal now uses.
                # The calendar "last Tuesday" can be a trading holiday (Tue 24 Nov 2026); the real expiry is then the
                # previous trading day (Mon 23 Nov).
                try:
                    from datetime import timedelta as _td
                    from utils.market_calendar import is_trading_day as _itd
                    _real_exp = exp
                    while not _itd(_real_exp):
                        _real_exp -= _td(days=1)
                except Exception:
                    _real_exp = exp
                if d == _real_exp and prev:
                    _cn, _cx = r.get("fut_oi_close"), r.get("fut_oi_close_next")
                    _pn, _px = prev.get("fut_oi_close"), prev.get("fut_oi_close_next")
                    if _cn and _cx and _pn and _px and float(_pn) > 0 and float(_px) > 0:
                        return round((float(_cn) + float(_cx)) / (float(_pn) + float(_px)) * 100 - 100, 2)
                return combined_oi_pct(r.get("fut_oi_close"), r.get("fut_oi_chg_pct"),
                                       r.get("fut_oi_close_next"), r.get("fut_oi_chg_pct_next"))
            except Exception:
                return None

        # Compute 5-day avg volume for context (is today's volume high or low vs recent norm)
        vols = [int(r.get("fut_vol") or 0) for r in rows if r.get("fut_vol")]
        avg_vol = sum(vols[1:6]) / len(vols[1:6]) if len(vols) > 1 else 0

        history = []
        for _i, r in enumerate(rows):
            vol = int(r.get("fut_vol") or 0)
            vol_ratio = round(vol / avg_vol, 2) if avg_vol > 0 else None
            # BUG FIX (Oct 18 2026): reverting the Oct 16 2026 change above.
            # fut_price_chg_pct is the FUT contract's TODAY-ONLY open->close
            # move and hides overnight gaps (see api/positional_intelligence.py's
            # Oct 18 2026 fix for the full writeup -- 360ONE on Oct 16 2026
            # showed +0.37% cash close-to-close but -3.51% FUT open->close,
            # which made this popup show "Short Buildup -3.51%" for a stock
            # that had actually barely moved and was being quietly
            # accumulated). Back to the cash close-to-close basis, which is
            # also what the dashboard card and fut_signal classification
            # now use again.
            # Nov 12 2026: no previous close on file (a stock's first tracked day) -> None, not a fake 0.00%
            _price_chg = float(r["price_chg_pct"]) if r.get("price_chg_pct") is not None else None
            _roll = _rollover_oi_chg(r, rows[_i + 1] if _i + 1 < len(rows) else None)
            history.append({
                "date":         r["trade_date"],
                "signal":       r.get("fut_signal") or "NEUTRAL",
                "fut_oi_chg":   round(_roll if _roll is not None else float(r.get("fut_oi_chg_pct") or 0), 2),
                "oi_basis":     "near+next" if _roll is not None else "near",
                "price_chg":    round(_price_chg, 2) if _price_chg is not None else None,
                "close_price":  round(float(r.get("close_price") or 0), 2),
                "volume":       vol,
                "vol_ratio":    vol_ratio,
            })

        return {
            "symbol":  symbol.upper(),
            "history": history,
            "total":   len(history),
        }

    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"symbol": symbol.upper(), "history": [], "total": 0, "error": str(e)}

@app.get("/oi-profile/{symbol}")
def oi_profile(symbol: str, date: str = None, expiry: str = None, strike_zone: str = "all", at_time: str = None):
    from api.oi_profile import get_oi_profile
    return get_oi_profile(symbol=symbol, date=date, expiry=expiry, strike_zone=strike_zone, at_time=at_time)

# Open Interest Timeline slider (Task #38, Oct 12 2026) -- lightweight list
# of today's capture timestamps, used to populate the slider; the actual
# per-timestamp OI profile comes from /oi-profile's at_time param above.
@app.get("/oi-timeline-times/{symbol}")
def oi_timeline_times(symbol: str, date: str = None):
    from api.oi_profile import get_oi_timeline_times
    return get_oi_timeline_times(symbol=symbol, date=date)

@app.post("/custom-scanner")
async def custom_scanner(request: Request):
    from services.custom_scanner import run_custom_scan
    body = await request.json()
    conditions = body.get("conditions")
    date = body.get("date")
    if not conditions or not isinstance(conditions, list):
        return {"error": "conditions (a non-empty list) is required", "matches": [], "total": 0}
    return run_custom_scan(conditions, date)

import threading as _threading
_STEALTH_SCAN_CACHE: dict = {}
_STEALTH_SCAN_LOCK = _threading.Lock()

@app.get("/option-stealth-buildup")
def option_stealth_buildup(date: str = None, zone: str = None, window: str = None, adj: int = 0):
    """(Oct 27 2026): Option Strike Stealth Buildup -- per-strike OI piling
    up hard while that strike's own premium stays quiet. `zone` is the same
    selectable ATM/+-1/+-2/+-5/+-10/All strike-zone filter already used on
    Jungle/UOA/OI Profile/Alerts (services/strike_zones.py) -- defaults to
    "5" per Manish's own call to keep this quiet out of the box. A
    "Confluence" flag separately marks symbols that ALSO have a live
    FUT-level Stealth Buildup hit right now (api/positional_intelligence.py),
    always capped to ATM+-5 regardless of the zone picked above -- that cap
    is Manish's Oct 25 2026 scope call and isn't meant to be adjustable.
    `window` picks the comparison baseline -- "5min" (default, the original
    instant-pulse window), "hourly" (new, intraday monitoring), or "eod"
    (new, since-today's-market-open, live-running -- for next-day trade
    planning the same way Positional Intelligence's Elite Setups are used).
    See services/option_stealth_buildup.py's module docstring for the full
    design rationale and for why the tier thresholds there (especially
    hourly/eod, added Oct 27 2026) are a first pass pending Manish watching
    a normal, non-expiry session."""
    from services.option_stealth_buildup import run_option_stealth_scan, DEFAULT_ZONE, DEFAULT_WINDOW
    # Oct 31 2026: the scan takes ~30-40s (whole F&O universe), and every page
    # open / window click re-ran it from scratch. Short per-(date,zone,window)
    # cache -- 60s while the market is live (data only changes every 5 min),
    # 15 min when closed -- plus a lock so concurrent callers share ONE scan
    # instead of each starting their own.
    # Nov 19 2026: ONE whole-market scan per (date, window, adj) answers every zone -- the zone is only a
    # filter on each hit's distance from ATM. The 5-min background job keeps it warm, so a click on ATM / +-5 /
    # +-10 / All is instant instead of starting its own 1-2 minute scan (the page gave up at 20s: "Failed to load").
    want_zone = zone or DEFAULT_ZONE
    key = (date, "all", window or DEFAULT_WINDOW, bool(adj))
    live = _market_hours_now()
    ttl = 330 if live else 900   # the background job refreshes every 5 min
    hit = _STEALTH_SCAN_CACHE.get(key)
    if hit:
        age = time.time() - hit[0]
        if age < ttl:
            return _stealth_zone_view(hit[1], want_zone)
        # Nov 16 2026: stale-while-revalidate. A full scan takes 15-20s, longer than the page's
        # patience at the open, so the page showed "Failed to load". While the market is live we
        # hand back the last good result at once (it carries its own ts_new, so the page shows the
        # data time) and refresh in the background.
        if live and age < 1800:
            _stealth_bg_refresh(key)
            return _stealth_zone_view(hit[1], want_zone)
    with _STEALTH_SCAN_LOCK:
        hit = _STEALTH_SCAN_CACHE.get(key)
        if hit and time.time() - hit[0] < ttl:
            return _stealth_zone_view(hit[1], want_zone)
        return _stealth_zone_view(_stealth_compute_and_cache(key), want_zone)

def _stealth_zone_view(result, zone):
    from services.option_stealth_buildup import filter_result_zone
    return filter_result_zone(result, zone)

def _stealth_store_full(window, full):
    """Called by the 5-min background job with the whole-market result of each window. EOD is enriched first
    (day range / last-hour read), in a side thread so the job itself is never held up; the cache only ever
    receives the finished, enriched result."""
    def _run():
        try:
            res = full
            if window == "eod":
                from services.option_stealth_buildup import enrich_intraday
                res = enrich_intraday(get_supabase(), full)
            from services.option_stealth_buildup import attach_since
            res = attach_since(get_supabase(), window, res)
            _STEALTH_SCAN_CACHE[(None, "all", window, False)] = (time.time(), res)
        except Exception as e:
            print(f"[OptionStealth] cache warm failed for {window}: {e}")
    _threading.Thread(target=_run, daemon=True).start()

_STEALTH_BG_LOCK = _threading.Lock()
_STEALTH_REFRESHING: set = set()

def _stealth_compute_and_cache(key):
    from services.option_stealth_buildup import run_option_stealth_scan
    result = run_option_stealth_scan(get_supabase(), key[0], key[1], key[2], adj=key[3])
    if key[2] == "eod" and isinstance(result, dict) and not result.get("error"):
        from services.option_stealth_buildup import enrich_intraday
        result = enrich_intraday(get_supabase(), result)
    if not (isinstance(result, dict) and result.get("error")):
        from services.option_stealth_buildup import attach_since
        result = attach_since(get_supabase(), key[2], result)
        _STEALTH_SCAN_CACHE[key] = (time.time(), result)
    return result

def _stealth_bg_refresh(key):
    with _STEALTH_BG_LOCK:
        if key in _STEALTH_REFRESHING:
            return
        _STEALTH_REFRESHING.add(key)
    def _run():
        try:
            with _STEALTH_SCAN_LOCK:
                _stealth_compute_and_cache(key)
        except Exception as e:
            print(f"[OptionStealth] background refresh failed: {e}")
        finally:
            with _STEALTH_BG_LOCK:
                _STEALTH_REFRESHING.discard(key)
    _threading.Thread(target=_run, daemon=True).start()

@app.get("/option-stealth-buildup/saved")
def option_stealth_buildup_saved(date: str = None, zone: str = None, window: str = None):
    """(Oct 31 2026): hits saved by the 5-min background job, with
    Fresh Now / Still Active / Seen Earlier Today tags -- nothing is lost
    when nobody has the page open. Falls back to the latest day with data."""
    from services.option_stealth_buildup import get_saved_events, DEFAULT_ZONE, DEFAULT_WINDOW
    return get_saved_events(get_supabase(), date, window or DEFAULT_WINDOW, zone or DEFAULT_ZONE)

@app.get("/option-stealth-buildup/intraday")
def option_stealth_buildup_intraday(date: str = None, symbols: str = ""):
    """(Nov 7 2026): day range + last-hour read for a few saved EOD hits (the Buyer's shortlist). Max 60 contracts."""
    from services.option_stealth_buildup import intraday_for_events
    syms = [x.strip() for x in (symbols or "").split(",") if x.strip()]
    return {"date": date, "data": intraday_for_events(get_supabase(), date, syms)}

@app.get("/option-stealth-buildup/greeks")
def option_stealth_buildup_greeks(date: str = None, window: str = "eod"):
    """(Nov 28 2026) PREVIEW: Greeks-based extras (size in Rs, IV cheap/rich, move needed) for the saved hits of a day.
    Read-only; the live scan and the saved rows are untouched. The frontend merges these by event_key behind ?v=greeks."""
    from services.stealth_greeks import greeks_for_day
    try:
        return greeks_for_day(get_supabase(), date, window if window in ("5min", "hourly", "eod") else "eod")
    except Exception as e:
        print(f"[StealthGreeks] failed: {e}")
        return {"date": date, "window": window, "rows": {}, "error": "unavailable"}

@app.post("/option-stealth-buildup/greeks-live")
def option_stealth_buildup_greeks_live(payload: dict = Body(...)):
    """(Nov 30 2026) PREVIEW: Greeks-based extras for the hits on the Live view (they have no saved event_key, so rows
    are keyed by symbol|expiry|strike|type). Read-only; nothing is stored. The frontend merges them behind ?v=greeks."""
    from services.stealth_greeks import greeks_for_live
    try:
        return greeks_for_live(get_supabase(), payload.get("hits") or [])
    except Exception as e:
        print(f"[StealthGreeks] live failed: {e}")
        return {"rows": {}, "error": "unavailable"}

@app.post("/option-stealth-buildup/run-now")
def option_stealth_buildup_run_now():
    """Manual trigger of the same persist tick the cron runs (background
    thread -- the scan takes a while; poll /option-stealth-buildup/saved)."""
    import threading
    def _bg():
        try:
            from services.option_stealth_buildup import run_persist_tick
            print(f"[OptionStealth] manual tick: {run_persist_tick(get_supabase(), on_full=_stealth_store_full)}")
        except Exception as e:
            print(f"[OptionStealth] manual tick failed: {e}")
    threading.Thread(target=_bg, daemon=True).start()
    return {"status": "started"}

@app.post("/option-stealth-buildup/restamp-confluence-now")
def option_stealth_restamp_confluence_now(date: str = None):
    """Manual trigger: make the saved hits' Confluence flag agree with the final futures list (background).
    The nightly final-OI job does this by itself; this is for fixing a day that was already finalised."""
    import threading
    def _bg():
        try:
            from api.positional_intelligence import clear_positional_intelligence_cache
            clear_positional_intelligence_cache()
            from services.option_stealth_buildup import restamp_confluence
            restamp_confluence(get_supabase(), date)
        except Exception as e:
            print(f"[OptionStealth] manual confluence re-stamp failed: {e}")
    threading.Thread(target=_bg, daemon=True).start()
    return {"status": "started"}

@app.post("/option-stealth-buildup/close-refresh-now")
def option_stealth_close_refresh_now():
    """Manual trigger of the after-close re-read of frozen EOD rows (background)."""
    import threading
    def _bg():
        try:
            from services.option_stealth_buildup import refresh_frozen_at_close
            print(f"[OptionStealth] manual close refresh: {refresh_frozen_at_close(get_supabase())}")
        except Exception as e:
            print(f"[OptionStealth] manual close refresh failed: {e}")
    threading.Thread(target=_bg, daemon=True).start()
    return {"status": "started"}

@app.get("/straddle-chart/{symbol}")
def straddle_chart(symbol: str, strike: float = None, expiry: str = None, date: str = None):
    from api.straddle_chart import get_straddle_chart
    return get_straddle_chart(symbol=symbol, strike=strike, expiry=expiry, date=date)

@app.get("/vacuum-scanner")
def vacuum_scanner(max_distance_pct: float = 10.0):
    from api.vacuum_scanner import get_vacuum_scanner
    return get_vacuum_scanner(max_distance_pct=max_distance_pct)

@app.get("/cpr-scanner")
@_short_cache()
def cpr_scanner():
    from api.cpr import get_cpr_scanner
    return get_cpr_scanner()
    
@app.get("/expiry-week-state")
def expiry_week_state_route():
    """Rollover week: is today's futures OI still provisional, and which day is the last confirmed one."""
    from utils.expiry_week import expiry_week_state
    return expiry_week_state(get_supabase())

@app.get("/cpr-scanner-timeframe")
def cpr_scanner_timeframe(timeframe: str = "daily"):
    from api.cpr import get_cpr_scanner_timeframe
    return get_cpr_scanner_timeframe(timeframe)

@app.get("/cpr-compute-weekly")
def cpr_compute_weekly(trade_date: str = None):
    from api.cpr import compute_and_store_weekly_monthly_cpr
    return compute_and_store_weekly_monthly_cpr(trade_date=trade_date)

@app.get("/participant-flow")
def participant_flow_endpoint(days: int = 20):
    from api.participant_flow import get_participant_flow
    return get_participant_flow(days)

@app.get("/participant-flow/fetch")
def participant_flow_fetch(trade_date: str = None):
    from api.participant_flow import fetch_and_store_participant_flow
    return fetch_and_store_participant_flow(trade_date)

@app.get("/participant-flow/cash")
def participant_flow_cash(days: int = 20):
    from api.fii_dii_cash import get_fii_dii_cash
    return get_fii_dii_cash(days)

@app.get("/participant-flow/backfill")
def participant_flow_backfill(days: int = 20):
    from api.participant_flow import fetch_and_store_participant_flow
    from datetime import date, timedelta
    results = []
    d = date.today() - timedelta(days=1)
    fetched = 0
    attempts = 0
    while fetched < days and attempts < 40:
        if d.weekday() < 5:
            result = fetch_and_store_participant_flow(d.isoformat())
            results.append({"date": d.isoformat(), **result})
            if "stored" in result:
                fetched += 1
        d -= timedelta(days=1)
        attempts += 1
    return {"fetched": fetched, "results": results}
    
@app.get("/cpr-compute")
def cpr_compute(trade_date: str = None):
    from api.cpr import compute_and_store_cpr
    return compute_and_store_cpr(trade_date=trade_date)

@app.get("/signal-log")
def signal_log(date: str = None, symbol: str = None):
    from api.signal_log import get_signal_log
    return get_signal_log(date)

@app.get("/stealth-buildup")
def stealth_buildup():
    from utils.db import get_supabase
    from collections import defaultdict
    import datetime as _dt
    import pytz

    supabase = get_supabase()
    IST = pytz.timezone("Asia/Kolkata")

    # ── Get last trading day ──────────────────────────────────────────────
    today = _dt.datetime.now(IST).date()
    check = today
    for _ in range(7):
        if check.weekday() < 5:
            break
        check -= _dt.timedelta(days=1)
    last_trading_day = check.isoformat()

    # ── Get series start ──────────────────────────────────────────────────
    from api.positional_radar import get_current_expiry, get_series_start
    expiry = get_current_expiry(today)
    series_start = get_series_start(expiry)

    # ── Fetch last 15 days of FUT OI change from daily_oi_summary ────────
    hist_start = (check - _dt.timedelta(days=25)).isoformat()
    hist_res = supabase.from_("daily_oi_summary")\
        .select("symbol, trade_date, fut_oi_chg_pct, close_price")\
        .gte("trade_date", hist_start)\
        .lte("trade_date", last_trading_day)\
        .gt("fut_oi_chg_pct", 0)\
        .order("trade_date", desc=False)\
        .limit(10000)\
        .execute()

    # Group by symbol — get last 15 trading days
    from collections import defaultdict
    sym_history = defaultdict(list)
    for r in (hist_res.data or []):
        sym_history[r["symbol"]].append({
            "date": r["trade_date"],
            "fut_oi_chg_pct": float(r.get("fut_oi_chg_pct") or 0),
            "close_price": float(r.get("close_price") or 0),
        })

    # ── Get today's price change (open-to-close candle body) + volume ─────
    price_res = supabase.from_("daily_oi_summary")\
        .select("symbol, close_price, fut_vol")\
        .eq("trade_date", last_trading_day)\
        .limit(200)\
        .execute()
    price_map = {r["symbol"]: r for r in (price_res.data or [])}

    # ── 5-day avg volume per symbol for context ────────────────────────────
    vol_hist_res = supabase.from_("daily_oi_summary")\
        .select("symbol, trade_date, fut_vol")\
        .gte("trade_date", (check - _dt.timedelta(days=10)).isoformat())\
        .lt("trade_date", last_trading_day)\
        .order("trade_date", desc=True)\
        .limit(2000)\
        .execute()
    vol_hist_map = defaultdict(list)
    for r in (vol_hist_res.data or []):
        if r.get("fut_vol"):
            vol_hist_map[r["symbol"]].append(int(r["fut_vol"]))
    avg_vol_map = {sym: sum(v[:5]) / len(v[:5]) for sym, v in vol_hist_map.items() if v}


    # ── Get CMP for ATM calculation ───────────────────────────────────────
    cmp_res = supabase.from_("cmp_prices")\
        .select("symbol, cmp")\
        .gte("timestamp", f"{last_trading_day}T00:00:00+00:00")\
        .lte("timestamp", f"{last_trading_day}T23:59:59+00:00")\
        .order("timestamp", desc=True)\
        .limit(500)\
        .execute()
    cmp_map = {}
    seen = set()
    for r in (cmp_res.data or []):
        if r["symbol"] not in seen:
            cmp_map[r["symbol"]] = float(r["cmp"])
            seen.add(r["symbol"])

    # ── Fetch ATM±5 strikes CE/PE OI for last trading day ────────────────
    STRIKE_INTERVALS = {"NIFTY": 50, "BANKNIFTY": 100, "FINNIFTY": 50, "MIDCPNIFTY": 25, "SENSEX": 100}

    oi_res = supabase.from_("oi_snapshots")\
        .select("symbol, strike, option_type, oi, expiry, timestamp")\
        .in_("option_type", ["CE", "PE"])\
        .gte("timestamp", f"{last_trading_day}T09:45:00+00:00")\
        .lte("timestamp", f"{last_trading_day}T23:59:59+00:00")\
        .order("timestamp", desc=True)\
        .limit(50000)\
        .execute()

    # Group CE/PE OI by symbol → strike
    sym_strikes = defaultdict(lambda: defaultdict(lambda: {"ce_oi": 0, "pe_oi": 0}))
    sym_expiry = {}
    for r in (oi_res.data or []):
        sym = r["symbol"]
        exp = str(r.get("expiry") or "")
        if not exp or exp < last_trading_day:
            continue
        if sym not in sym_expiry or exp < sym_expiry[sym]:
            sym_expiry[sym] = exp

    # Build latest timestamp per symbol — use EOD OI (3:29 PM), not morning snapshot
    latest_ts_per_sym = {}
    for r in (oi_res.data or []):
        sym = r["symbol"]
        if str(r.get("expiry") or "") != sym_expiry.get(sym, ""):
            continue
        ts = r.get("timestamp") or ""
        if sym not in latest_ts_per_sym or ts > latest_ts_per_sym[sym]:
            latest_ts_per_sym[sym] = ts

    for r in (oi_res.data or []):
        sym = r["symbol"]
        if str(r.get("expiry") or "") != sym_expiry.get(sym, ""):
            continue
        if r.get("timestamp") != latest_ts_per_sym.get(sym):
            continue
        strike = float(r["strike"])
        ot = r["option_type"]
        oi = int(r.get("oi") or 0)
        sym_strikes[sym][strike][f"{ot.lower()}_oi"] += oi

    # Compute Net Delta (ATM±5 strikes only)
    def compute_net_delta(sym, cmp):
        if cmp <= 0 or sym not in sym_strikes:
            return None, 0, 0
        strikes_data = sym_strikes[sym]
        interval = STRIKE_INTERVALS.get(sym, None)
        if not interval:
            strikes_sorted = sorted(strikes_data.keys())
            if len(strikes_sorted) >= 2:
                diffs = [strikes_sorted[i+1]-strikes_sorted[i] for i in range(min(5, len(strikes_sorted)-1))]
                valid = [d for d in diffs if d > 0]
                interval = min(valid) if valid else 5
            else:
                interval = 5
        snapped_atm = round(cmp / interval) * interval
        lower = snapped_atm - (5 * interval)
        upper = snapped_atm + (5 * interval)
        ce_total = 0
        pe_total = 0
        for strike, v in strikes_data.items():
            if lower <= strike <= upper:
                ce_total += v.get("ce_oi", 0)
                pe_total += v.get("pe_oi", 0)
        net_delta = pe_total - ce_total
        return net_delta, pe_total, ce_total

    # ── Score each symbol ─────────────────────────────────────────────────
    results = []
    for sym, history in sym_history.items():
        if len(history) < 8:
            continue

        # Get last 15 days OI values
        last_15 = history[-15:]
        today_data = next((h for h in reversed(last_15) if h["date"] == last_trading_day), None)
        if not today_data:
            continue

        today_oi_chg = today_data["fut_oi_chg_pct"]
        if today_oi_chg <= 0:
            continue

        # Rank today's OI vs last 15 days
        all_oi_values = sorted([h["fut_oi_chg_pct"] for h in last_15], reverse=True)
        rank = all_oi_values.index(today_oi_chg) + 1 if today_oi_chg in all_oi_values else 99

        # Price change — close-to-close (prev day close → today close)
        # This correctly identifies days where price DIDN'T react to OI accumulation
        price_data = price_map.get(sym, {})
        close_price = float(price_data.get("close_price") or 0)
        cmp = cmp_map.get(sym, close_price)
        # Get price change directly from daily_oi_summary (most accurate — uses official EOD)
        # Skip if price_chg_pct is null — means no previous day data (new stock)
        if price_data.get("price_chg_pct") is None:
            continue
        price_chg = round(float(price_data.get("price_chg_pct") or 0), 2)

        # Skip if price moved too much either way — stealth = quiet accumulation
        if price_chg < -0.3 or price_chg > 1.0:
            continue

        # Net Delta (ATM±5)
        net_delta, pe_oi, ce_oi = compute_net_delta(sym, cmp)
        net_delta_L = round(net_delta / 100000, 2) if net_delta is not None else None
        net_delta_bullish = net_delta is not None and net_delta > 0

        # Classify tier
        abs_price = abs(price_chg)
        if rank <= 3 and abs_price <= 0.5 and net_delta_bullish:
            tier = "ELITE"
            tier_label = "🥇 Elite"
            tier_color = "GOLD"
        elif rank <= 2 and abs_price <= 1.0:
            tier = "STRONG"
            tier_label = "🥈 Strong"
            tier_color = "SILVER"
        elif rank <= 5 and abs_price <= 1.5:
            tier = "WATCH"
            tier_label = "🥉 Watch"
            tier_color = "BRONZE"
        else:
            continue

        today_vol = int(price_data.get("fut_vol") or 0)
        avg_vol = avg_vol_map.get(sym, 0)
        vol_ratio = round(today_vol / avg_vol, 2) if avg_vol > 0 else None

        results.append({
            "symbol":           sym,
            "tier":             tier,
            "tier_label":       tier_label,
            "tier_color":       tier_color,
            "rank":             rank,
            "total_days":       len(last_15),
            "fut_oi_chg_pct":   round(today_oi_chg, 2),
            "price_chg_pct":    round(price_chg, 2),
            "close_price":      close_price,
            "cmp":              cmp,
            "net_delta_L":      net_delta_L,
            "net_delta_bullish": net_delta_bullish,
            "pe_oi_L":          round(pe_oi / 100000, 2),
            "ce_oi_L":          round(ce_oi / 100000, 2),
            "oi_history":       [round(h["fut_oi_chg_pct"], 2) for h in last_15],
            "volume":           today_vol,
            "vol_ratio":        vol_ratio,
        })

    # Sort: Elite first, then Strong, then Watch, then by OI rank
    tier_order = {"ELITE": 0, "STRONG": 1, "WATCH": 2}
    results.sort(key=lambda x: (tier_order.get(x["tier"], 3), x["rank"]))

    return {
        "date":         last_trading_day,
        "series_start": series_start,
        "expiry":       expiry,
        "total":        len(results),
        "elite":        sum(1 for r in results if r["tier"] == "ELITE"),
        "strong":       sum(1 for r in results if r["tier"] == "STRONG"),
        "watch":        sum(1 for r in results if r["tier"] == "WATCH"),
        "results":      results,
    }

@app.get("/signal-log/seed-eod")
def seed_signal_log_eod(date: str = None):
    """Manually force-compute and save EOD snapshot. Defaults to today if market closed, else yesterday."""
    from api.signal_log import _save_eod_to_supabase
    from utils.db import get_supabase
    import datetime, pytz
    ist = pytz.timezone("Asia/Kolkata")
    now = datetime.datetime.now(ist)
    
    if date:
        last_trading_day = date
    else:
        # Use today if post-market, else yesterday
        today = now.date()
        if now.hour >= 15 and now.minute >= 30 and today.weekday() < 5:
            last_trading_day = today.isoformat()
        else:
            for i in range(1, 6):
                d = today - datetime.timedelta(days=i)
                if d.weekday() < 5:
                    last_trading_day = d.isoformat()
                    break

    supabase = get_supabase()

    # Force compute by monkey-patching market hours check
    import api.signal_log as sl
    original = sl.is_market_hours
    sl.is_market_hours = lambda: True
    try:
        result = sl.get_signal_log(date=last_trading_day)
    finally:
        sl.is_market_hours = original

    if result.get("signals"):
        _save_eod_to_supabase(supabase, result)
        return {"status": "saved", "date": last_trading_day, "signals": len(result["signals"])}
    return {"status": "no signals found", "date": last_trading_day, "snapshots": result.get("snapshots", 0)}
    
    if result.get("signals"):
        _save_eod_to_supabase(get_supabase(), result)
        return {"status": "saved", "date": last_trading_day, "signals": len(result["signals"])}
    return {"status": "no signals found", "date": last_trading_day}
    
@app.get("/daily-oi-summary/compute")
def trigger_daily_oi_summary(date: str = None, force: int = 0):
    from utils.db import get_supabase
    result = compute_daily_summary(get_supabase(), trade_date=date, force=bool(force))
    try:
        from api.positional_intelligence import clear_positional_intelligence_cache
        clear_positional_intelligence_cache()
    except Exception as e:
        print(f"[EOD] Positional Intelligence cache clear failed: {e}")
    return result

@app.get("/wall-migration")
def wall_migration():
    from api.wall_migration import get_wall_migration
    from utils.db import get_supabase
    return get_wall_migration(get_supabase())
    
@app.get("/vol-oi-breakout")
@_short_cache()
def vol_oi_breakout_endpoint():
    from api.vol_oi_breakout import get_vol_oi_breakout
    from utils.db import get_supabase
    return get_vol_oi_breakout(get_supabase())

@app.get("/oi-heatmap/{symbol}")
def oi_heatmap(symbol: str, date: str = None, expiry: str = None):
    from api.oi_heatmap import get_oi_heatmap
    return get_oi_heatmap(symbol=symbol, date=date, expiry=expiry)

@app.get("/debug-cpr-candle/{symbol}")
def debug_cpr_candle(symbol: str):
    from services.kite_auth import get_kite_client
    from datetime import datetime, timedelta
    import pytz
    ist = pytz.timezone('Asia/Kolkata')
    today = datetime.now(ist).date()
    from_date = (today - timedelta(days=5)).isoformat()
    to_date = today.isoformat()
    kite = get_kite_client()
    instruments = kite.instruments("NSE")
    token = None
    for inst in instruments:
        if inst["tradingsymbol"] == symbol.upper():
            token = inst["instrument_token"]
            break
    if not token:
        return {"error": "token not found"}
    candles = kite.historical_data(
        instrument_token=token,
        from_date=from_date,
        to_date=to_date,
        interval="day",
        continuous=False,
        oi=False,
    )
    return {
        "today_ist": today.isoformat(),
        "candles": [
            {
                "date": str(c["date"]),
                "date_type": type(c["date"]).__name__,
                "high": c["high"],
                "low": c["low"],
                "close": c["close"],
            }
            for c in candles
        ]
    }

def keepalive_ping():
    try:
        import requests
        requests.get("https://greeknova-backend-production.up.railway.app/health", timeout=5)
        print("💓 Keepalive ping sent")
    except Exception as e:
        print(f"⚠️ Keepalive failed: {e}")

    # ── Token health check every 30 mins ──────────────────────────────────────
    try:
        from services.kite_auth import check_and_refresh_token
        check_and_refresh_token()
    except Exception as e:
        print(f"⚠️ Token health check error: {e}")

@app.get("/oi-walls/{symbol}")
def oi_walls_detail(symbol: str):
    from utils.db import get_supabase
    from datetime import datetime, timedelta
    import pytz
    ist = pytz.timezone('Asia/Kolkata')
    check = datetime.now(ist).date()
    for _ in range(5):
        if check.weekday() < 5:
            break
        check -= timedelta(days=1)
    today = check.isoformat()
    supabase = get_supabase()

    # Latest snapshot timestamp
    latest = supabase.from_("oi_snapshots")\
        .select("timestamp")\
        .eq("symbol", symbol.upper())\
        .gte("timestamp", f"{today}T00:00:00+00:00")\
        .order("timestamp", desc=True)\
        .limit(1).execute()
    if not latest.data:
        return {"symbol": symbol, "strikes": [], "cmp": 0}

    ts = latest.data[0]["timestamp"]

    # Latest CMP
    cmp_row = supabase.from_("cmp_prices")\
        .select("cmp")\
        .eq("symbol", symbol.upper())\
        .gte("timestamp", f"{today}T00:00:00+00:00")\
        .order("timestamp", desc=True)\
        .limit(1).execute()
    cmp = float(cmp_row.data[0]["cmp"]) if cmp_row.data else 0

    # Strike OI within 15% of CMP
    rows = supabase.from_("oi_snapshots")\
        .select("strike, option_type, oi, last_price")\
        .eq("symbol", symbol.upper())\
        .eq("timestamp", ts)\
        .in_("option_type", ["CE", "PE"])\
        .limit(2000).execute()

    strike_map: dict = {}
    for r in (rows.data or []):
        s = float(r["strike"])
        if cmp > 0 and abs(s - cmp) / cmp > 0.15:
            continue
        if s not in strike_map:
            strike_map[s] = {"strike": s, "ce_oi": 0, "pe_oi": 0,
                             "ce_ltp": 0, "pe_ltp": 0}
        if r["option_type"] == "CE":
            strike_map[s]["ce_oi"] += int(r["oi"] or 0)
            strike_map[s]["ce_ltp"] = float(r["last_price"] or 0)
        else:
            strike_map[s]["pe_oi"] += int(r["oi"] or 0)
            strike_map[s]["pe_ltp"] = float(r["last_price"] or 0)

    strikes = sorted(strike_map.values(), key=lambda x: x["strike"], reverse=True)
    if not strikes:
        return {"symbol": symbol.upper(), "strikes": [], "cmp": cmp}

    # REPLACE WITH:
    # ── Max OI walls — highest OI anywhere in range (no CMP filter) ──────
    ce_wall_s = max(strikes, key=lambda x: x["ce_oi"])
    pe_wall_s = max(strikes, key=lambda x: x["pe_oi"])
    ce_wall = ce_wall_s["strike"]
    pe_wall = pe_wall_s["strike"]
    ce_wall_oi = ce_wall_s["ce_oi"]
    pe_wall_oi = pe_wall_s["pe_oi"]

   # ── Intraday walls — nearest significant strike above/below CMP ───────
    # Significant = OI >= 10% of max OI in that direction
    ce_threshold = ce_wall_oi * 0.10
    pe_threshold = pe_wall_oi * 0.10

    ce_above = [s for s in strikes if s["strike"] > cmp]
    pe_below = [s for s in strikes if s["strike"] < cmp]
    if not ce_above: ce_above = strikes
    if not pe_below: pe_below = strikes

    ce_significant = [s for s in ce_above if s["ce_oi"] >= ce_threshold]
    pe_significant = [s for s in pe_below if s["pe_oi"] >= pe_threshold]

    # Nearest = smallest distance from CMP
    intraday_ce = min(ce_significant, key=lambda x: x["strike"])["strike"] if ce_significant else ce_wall
    intraday_pe = max(pe_significant, key=lambda x: x["strike"])["strike"] if pe_significant else pe_wall

    # ── Trade range ───────────────────────────────────────────────────────
    intraday_range = round(abs(intraday_ce - intraday_pe), 1)
    intraday_range_pct = round(intraday_range / cmp * 100, 1) if cmp > 0 else 0
    maxoi_range = round(abs(ce_wall - pe_wall), 1)
    maxoi_range_pct = round(maxoi_range / cmp * 100, 1) if cmp > 0 else 0

    return {
        "symbol":              symbol.upper(),
        "cmp":                 cmp,
        "strikes":             strikes,
        # Max OI walls — highest committed OI (positional/writing context)
        "ce_wall":             ce_wall,
        "pe_wall":             pe_wall,
        "ce_wall_oi_L":        round(ce_wall_oi / 100000, 2),
        "pe_wall_oi_L":        round(pe_wall_oi / 100000, 2),
        "trade_range":         maxoi_range,
        "trade_range_pct":     maxoi_range_pct,
        # Intraday walls — nearest significant strike (intraday context)
        "intraday_ce_wall":    intraday_ce,
        "intraday_pe_wall":    intraday_pe,
        "intraday_range":      intraday_range,
        "intraday_range_pct":  intraday_range_pct,
    }

@app.get("/archive-snapshots-now")
def archive_snapshots_now():
    try:
        archive_old_snapshots()
        return {"status": "triggered"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.get("/run-archive-watchdog")
def run_archive_watchdog():
    """FIX (Aug 8 2026): scheduler reliability -- weekly_archive and
    archive_watchdog used to live on the in-process APScheduler, which
    goes down silently on any Railway restart with no alerting. Real
    incident: weekly_archive missed every Sunday from 24-Jul to 9-Aug
    (16 days), oi_snapshots grew to 12.77M rows before anyone noticed --
    and archive_watchdog, whose entire job is catching exactly this,
    was on the same scheduler, so it went down with the very restart it
    was supposed to guard against. Not an independent safety net if it
    can be taken out by the same failure it's watching for.

    Fix: both archive_old_snapshots() (see /archive-snapshots-now /
    /run-archive above) and watchdog_archive() are now meant to be
    triggered externally via Railway's own Cron Jobs feature instead of
    the in-process scheduler -- decouples scheduling from app-process
    uptime entirely. watchdog_archive()'s own internal logic (check
    staleness > 8 days, self-heal by calling archive_old_snapshots())
    is unchanged; only WHERE it runs from has changed.

    Set up in Railway: Cron Jobs -> new job -> schedule "0 9 * * 1"
    (Mon 9AM IST -- Railway cron schedules run in UTC, so use "30 3 * * 1"
    for 9:00 AM IST) -> command hits this endpoint's URL."""
    try:
        watchdog_archive()
        return {"status": "triggered"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.get("/52-week-high")
@_short_cache()
def week52_high():
    """52-week high per symbol, computed from spot_daily_bars (see
    api/week52_high.py). Flags stocks trading at/near their 52-week high
    so the Market Pulse Feed can surface them at a glance."""
    try:
        from api.week52_high import compute_52_week_high
        supabase = get_supabase()
        rows = compute_52_week_high(supabase, dict(_last_cmp))
        return {"rows": rows, "count": len(rows)}
    except Exception as e:
        return {"rows": [], "count": 0, "error": str(e)}

def _hist_kite():
    """Kite client for historical_data calls: Trading Bot app, falling back to the main session."""
    try:
        from services.kite_auth import get_historical_kite_client
        return get_historical_kite_client()
    except Exception:
        from services.kite_auth import get_kite_client
        return get_kite_client()

@app.get("/spot-volume/backfill")
def spot_volume_backfill(days_back: int = 180):
    from services.kite_auth import get_kite_client
    from api.spot_volume_scanner import backfill_spot_daily_bars
    from api.iv_analysis import SYMBOLS
    try:
        result = backfill_spot_daily_bars(get_supabase(), _hist_kite(), SYMBOLS, days_back=days_back)
        return result
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.get("/spot-volume/eod-append")
def spot_volume_eod_append():
    from services.kite_auth import get_kite_client
    from api.spot_volume_scanner import append_todays_spot_bar
    from api.iv_analysis import SYMBOLS
    try:
        result = append_todays_spot_bar(get_supabase(), _hist_kite(), SYMBOLS)
        return result
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.get("/spot-volume/scan")
def spot_volume_scan():
    from api.spot_volume_scanner import get_volume_breakout_scan
    from api.iv_analysis import SYMBOLS
    try:
        return get_volume_breakout_scan(get_supabase(), SYMBOLS)
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.get("/first-hour-breakout/scan")
def first_hour_breakout_scan():
    from api.first_hour_breakout import get_first_hour_breakout_scan
    from api.iv_analysis import SYMBOLS
    try:
        return get_first_hour_breakout_scan(get_supabase(), SYMBOLS)
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.get("/public/corp-action/{token}")
def corp_action_page(token: str):
    """Review page for one possible split / bonus. Opened from the owner's Telegram link; looking at it changes nothing."""
    from fastapi.responses import HTMLResponse
    from services.corp_actions import page
    code, body = page(get_supabase(), token)
    return HTMLResponse(body, status_code=code, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@app.post("/public/corp-action/{token}")
def corp_action_decide(token: str, do: str = ""):
    from fastapi.responses import HTMLResponse
    from services.corp_actions import decide
    import threading
    code, body = decide(get_supabase(), token, do, background=lambda fn: threading.Thread(target=fn, daemon=True).start())
    return HTMLResponse(body, status_code=code, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@app.get("/public/landing-highlights")
def public_landing_highlights(response: Response):
    """Curated, public-safe summary of real recent GreekNova signals, built
    for external showcase use (e.g. the Claude Design landing page) --
    Aug 9 2026. Deliberately NOT the same as opening up the full API:
    - Only a small, curated subset of fields (no raw internal data)
    - Its own permissive CORS header, set manually on just this route,
      so the main API's origin allowlist (protecting authenticated
      production traffic) is completely untouched
    - Framed with plain-language, SEBI-safe wording baked into the
      response itself, not left to whoever consumes it to get right

    PERF FIX (Oct 21 2026, launch-day incident): this ran 4 full
    whole-universe scans (volume breakout, first-hour breakout, weekly
    OI buildup, fresh-build winners) from scratch on every single call,
    completely uncached and unauthenticated -- once get.greeknova.com
    started getting real traffic from the trial/launch push, concurrent
    visitors hammering this one public route stacked up DB connections
    and dragged down latency platform-wide (traced via Railway's HTTP
    metrics: one call measured 80+ seconds). Added the same
    function-attribute TTL cache already used by /index-data -- 2 min is
    safe since underlying data only refreshes every 5 min anyway.
    """
    import time
    cache = getattr(public_landing_highlights, '_cache', None)
    cache_time = getattr(public_landing_highlights, '_cache_time', 0)
    if cache and (time.time() - cache_time) < 120:
        response.headers["Access-Control-Allow-Origin"] = "*"
        return cache
    response.headers["Access-Control-Allow-Origin"] = "*"
    try:
        from datetime import datetime
        import pytz
        from api.iv_analysis import SYMBOLS
        supabase = get_supabase()
        highlights = []

        from api.spot_volume_scanner import get_volume_breakout_scan
        spot = get_volume_breakout_scan(supabase, SYMBOLS)
        for r in (spot.get("results") or []):
            if r.get("state") == "breakout" and r.get("confirmed") and r.get("burst_high") and r.get("cmp"):
                move_pct = round((r["cmp"] - r["burst_high"]) / r["burst_high"] * 100, 2)
                highlights.append({
                    "symbol": r["symbol"],
                    "signal": "Spot Volume Breakout — confirmed",
                    "reference_price": r["burst_high"],
                    "current_price": r["cmp"],
                    "move_since_signal_pct": move_pct,
                    "signal_date": r.get("burst_date"),
                })

        from api.first_hour_breakout import get_first_hour_breakout_scan
        fhb = get_first_hour_breakout_scan(supabase, SYMBOLS)
        for r in (fhb.get("results") or []):
            if r.get("state") == "sustaining" and r.get("first_hour_high") and r.get("cmp"):
                move_pct = round((r["cmp"] - r["first_hour_high"]) / r["first_hour_high"] * 100, 2)
                highlights.append({
                    "symbol": r["symbol"],
                    "signal": "First Hour Breakout — sustaining",
                    "reference_price": r["first_hour_high"],
                    "current_price": r["cmp"],
                    "move_since_signal_pct": move_pct,
                    "signal_date": None,
                })

        # Weekly OI Buildup story (Aug 10 2026 addition): "heavy OI
        # activity, then a big move followed" -- uses the ACTUAL
        # signal_type/signal_label recorded rather than assuming
        # direction, since a SHORT_BUILDUP week can still be followed
        # by a rally (real example: MCX built 40% OI on a down week,
        # then ran +5% afterward -- the honest story is "heavy
        # positioning preceded a big move," not "we called it bullish").
        from api.oi_buildup_period import get_oi_buildup_period
        weekly = get_oi_buildup_period(supabase, "weekly")
        weekly_results = [r for r in (weekly.get("results") or []) if abs(r.get("cumulative_oi_pct", 0)) >= 25]
        if weekly_results:
            wk_symbols = [r["symbol"] for r in weekly_results]
            cmp_res = supabase.from_("cmp_prices")\
                .select("symbol, cmp, timestamp")\
                .in_("symbol", wk_symbols)\
                .order("timestamp", desc=True)\
                .limit(len(wk_symbols) * 5).execute()
            latest_cmp = {}
            for row in (cmp_res.data or []):
                if row["symbol"] not in latest_cmp:
                    latest_cmp[row["symbol"]] = float(row["cmp"])
            for r in weekly_results:
                cur = latest_cmp.get(r["symbol"])
                ref = r.get("close_price")
                if cur and ref:
                    move_pct = round((cur - ref) / ref * 100, 2)
                    if abs(move_pct) >= 3:
                        highlights.append({
                            "symbol": r["symbol"],
                            "signal": f"Weekly OI Buildup — {r.get('signal_label', r.get('signal_type', ''))} ({r['cumulative_oi_pct']}% OI)",
                            "reference_price": ref,
                            "current_price": cur,
                            "move_since_signal_pct": move_pct,
                            "signal_date": r.get("end_date"),
                        })

        # Fresh Build premium winners (Aug 10 2026 addition): options
        # premium moves, expressed the way traders naturally talk about
        # them (e.g. "2x premium") alongside the equivalent % move so
        # this story type can be ranked in the same list as the others.
        from api.fresh_build_tracker import get_fresh_build_winners
        fb_winners = get_fresh_build_winners(supabase, days_back=5, min_multiple=1.5)
        for w in fb_winners[:10]:
            move_pct = round((w["multiple"] - 1) * 100, 2)
            highlights.append({
                "symbol": w["symbol"],
                "signal": f"Fresh Build — {w['strike']}{w['option_type']} premium {w['multiple']}x",
                "reference_price": w["entry_premium"],
                "current_price": w["peak_premium"],
                "move_since_signal_pct": move_pct,
                "signal_date": w["entry_timestamp"][:10] if w.get("entry_timestamp") else None,
            })

        # FIX (Aug 10 2026): this public showcase endpoint should surface
        # genuine wins for marketing use, not a random mix including
        # misses -- but stays honest by saying so explicitly in the
        # disclaimer, rather than silently curating and letting the
        # omission imply something false about overall win rate.
        highlights = [h for h in highlights if h["move_since_signal_pct"] > 0]
        highlights.sort(key=lambda h: -h["move_since_signal_pct"])

        # Oct 22 2026 fix: the cache-store lines below used to sit AFTER
        # this return, making them unreachable dead code -- the cache was
        # never actually being populated, so every single call recomputed
        # all 4 full-universe scans from scratch regardless of the 120s
        # TTL check at the top. Confirmed live: every call was taking
        # ~48s. Now builds the dict first, caches it, then returns it.
        result = {
            "highlights": highlights[:6],
            "count": len(highlights[:6]),
            "generated_at": datetime.now(pytz.timezone("Asia/Kolkata")).isoformat(),
            "disclaimer": "For informational and educational purposes only. Not SEBI registered. Not investment advice. This is a curated selection of positive outcomes for illustration, not an exhaustive or representative sample of all signals, and does not reflect overall win rate. Past signals do not guarantee future results.",
        }
        public_landing_highlights._cache = result
        public_landing_highlights._cache_time = time.time()
        return result
    except Exception as e:
        return {"highlights": [], "count": 0, "error": str(e)}

@app.get("/public/live-signals")
def public_live_signals(response: Response):
    """Public, curated live signal ticker for external showcase use (the
    Claude Design landing page's "Top Signals" strip) -- Aug 10 2026.
    Blends the real signal categories from Positional Intelligence
    (STEALTH, LONG_BUILDUP, SHORT_BUILDUP, SHORT_COVERING,
    LONG_UNWINDING) into one ranked list. Uses the genuine vocabulary
    already used throughout the app, not placeholder tag names.

    PERF FIX (Oct 21 2026): same launch-day incident as
    /public/landing-highlights -- added the same 2-min TTL cache so
    concurrent landing-page visitors don't each trigger a fresh
    get_positional_intelligence() scan."""
    import time
    cache = getattr(public_live_signals, '_cache', None)
    cache_time = getattr(public_live_signals, '_cache_time', 0)
    if cache and (time.time() - cache_time) < 120:
        response.headers["Access-Control-Allow-Origin"] = "*"
        return cache
    response.headers["Access-Control-Allow-Origin"] = "*"
    try:
        from api.positional_intelligence import get_positional_intelligence
        pi = get_positional_intelligence(min_consec=0)

        rows = []
        for s in (pi.get("stealth_buildup") or [])[:5]:
            rows.append({
                "symbol": s["symbol"], "ltp": s["cmp"], "chg_pct": s.get("latest_price_chg", 0),
                "oi_chg_pct": s.get("today_oi_chg", 0), "signal": "STEALTH",
            })
        for s in (pi.get("active_conviction") or [])[:5]:
            rows.append({
                "symbol": s["symbol"], "ltp": s["cmp"], "chg_pct": s.get("latest_price_chg", 0),
                "oi_chg_pct": s.get("latest_fut_oi_chg", 0), "signal": s.get("signal"),
            })
        for s in (pi.get("vol_breakout") or [])[:5]:
            rows.append({
                "symbol": s["symbol"], "ltp": s["cmp"], "chg_pct": s.get("latest_price_chg", 0),
                "oi_chg_pct": s.get("latest_fut_oi_chg", 0), "signal": s.get("signal"),
            })

        seen = set()
        deduped = []
        for r in rows:
            if r["symbol"] not in seen:
                seen.add(r["symbol"])
                deduped.append(r)

        result = {"signals": deduped[:8], "count": len(deduped[:8])}
        public_live_signals._cache = result
        public_live_signals._cache_time = time.time()
        return result
    except Exception as e:
        return {"signals": [], "count": 0, "error": str(e)}

@app.get("/public/stealth-featured")
def public_stealth_featured(response: Response):
    """Public, single best current Stealth Buildup detection for the
    landing page's flagship-feature visual -- Aug 10 2026. Returns the
    highest-tier, most-established one (ELITE beats STRONG beats WATCH,
    more sessions beats fewer) with its real oi_history for the curve.

    PERF FIX (Oct 21 2026): same launch-day incident -- added the same
    2-min TTL cache."""
    import time
    cache = getattr(public_stealth_featured, '_cache', None)
    cache_time = getattr(public_stealth_featured, '_cache_time', 0)
    if cache and (time.time() - cache_time) < 120:
        response.headers["Access-Control-Allow-Origin"] = "*"
        return cache
    response.headers["Access-Control-Allow-Origin"] = "*"
    try:
        from api.positional_intelligence import get_positional_intelligence
        pi = get_positional_intelligence(min_consec=0)
        stealth = pi.get("stealth_buildup") or []
        if not stealth:
            return {"featured": None}

        _tier_rank = {"ELITE": 0, "STRONG": 1, "WATCH": 2}
        best = min(stealth, key=lambda s: (_tier_rank.get(s.get("tier"), 3), -len(s.get("oi_history") or [])))

        result = {
            "featured": {
                "symbol": best["symbol"],
                "cmp": best["cmp"],
                "price_chg_pct": best.get("price_chg", 0),
                "tier": best.get("tier"),
                "tier_label": best.get("tier_label"),
                "fut_oi_chg_pct": best.get("today_oi_chg", 0),
                "oi_history": best.get("oi_history") or [],
                "sessions": len(best.get("oi_history") or []),
            }
        }
        public_stealth_featured._cache = result
        public_stealth_featured._cache_time = time.time()
        return result
    except Exception as e:
        return {"featured": None, "error": str(e)}

@app.get("/adx-map")
def adx_map():
    from api.adx_analysis import get_combined_adx_map
    from api.iv_analysis import SYMBOLS
    return {"data": get_combined_adx_map(get_supabase(), symbols=SYMBOLS)}


# Oct 16 2026: manual payment-logging stopgap (see services/admin_members.py
# docstring) -- no Razorpay webhook exists yet, so this is how a payment Manish
# sees in his Razorpay dashboard gets turned into a plan + expiry record
# instead of a bare email with no tracking. Auth is a real identity check
# (the signed-in Supabase account must be Manish's own), independent of
# GATE_MODE/ADMIN_GATE, because this endpoint grants paid access.
@app.post("/admin/log-payment")
async def admin_log_payment(request: Request):
    from services.admin_members import verify_admin, log_payment
    if not verify_admin(request.headers.get("authorization", "")):
        return JSONResponse({"error": "Not authorized"}, status_code=403)
    body = await request.json()
    result = log_payment(get_supabase(), body.get("email"), body.get("name"), body.get("plan"), body.get("payment_date"))
    if "error" in result:
        return JSONResponse(result, status_code=400)
    return result

@app.get("/admin/members-overview")
def admin_members_overview(request: Request):
    from services.admin_members import verify_admin, members_overview
    if not verify_admin(request.headers.get("authorization", "")):
        return JSONResponse({"error": "Not authorized"}, status_code=403)
    return members_overview(get_supabase())

@app.get("/admin/sector-intel")
def admin_sector_intel(request: Request, refresh: int = 0):
    # Nov 22 2026 experiment: admin-only sector accumulation / turning read. Not linked for members.
    from services.admin_members import verify_admin
    if not verify_admin(request.headers.get("authorization", "")):
        return JSONResponse({"error": "Not authorized"}, status_code=403)
    from services.sector_intel import compute
    return compute(get_supabase(), force=bool(refresh))

@app.get("/admin/sector-rs")
def admin_sector_rs(request: Request, refresh: int = 0, universe: str = "all"):
    # Dec 5 2026 experiment: price-first sector rotation (relative strength, participation, momentum) + market breadth.
    from services.admin_members import verify_admin
    if not verify_admin(request.headers.get("authorization", "")):
        return JSONResponse({"error": "Not authorized"}, status_code=403)
    from services.sector_rs import compute
    return compute(get_supabase(), force=bool(refresh), universe=universe)

@app.get("/sector-rotation")
def sector_rotation_member(refresh: int = 0, universe: str = "all"):
    # Dec 12 2026: member version of the sector rotation page (replaces Sector Strength). Member-gated by the access
    # gate like any other user path. The experimental fields (quiet-build share, early flag, history check) stay admin-only.
    from services.sector_rs import compute
    data = compute(get_supabase(), force=False, universe=universe)
    if not isinstance(data, dict) or data.get("error"):
        return data
    out = {k: v for k, v in data.items() if k not in ("history_check", "note")}
    out["sectors"] = [{k: v for k, v in s.items() if k not in ("stealth", "early")} for s in data.get("sectors", [])]
    return out

@app.post("/waitlist-join")
async def waitlist_join(request: Request):
    body = await request.json()
    email = (body.get("email") or "").strip().lower()
    if not email or "@" not in email:
        return {"error": "Please enter a valid email"}
    try:
        supabase = get_supabase()
        res = supabase.from_("waitlist_emails").select("email").eq("email", email).limit(1).execute()
        if res.data:
            return {"status": "already_joined"}
        supabase.from_("waitlist_emails").insert({"email": email}).execute()
        return {"status": "joined"}
    except Exception as e:
        print(f"[Waitlist] Failed: {e}")
        return {"error": "Something went wrong, please try again"}

@app.get("/push-preferences")
def push_preferences_get(endpoint: str):
    from api.push_notifications import get_preferences
    return get_preferences(get_supabase(), endpoint)

@app.post("/push-preferences")
async def push_preferences_post(request: Request):
    from api.push_notifications import save_preferences
    body = await request.json()
    endpoint = body.get("endpoint")
    enabled_signals = body.get("enabled_signals", [])
    spike_threshold = body.get("spike_threshold")
    vol_threshold = body.get("vol_threshold")
    strike_zone = body.get("strike_zone")
    if not endpoint:
        return JSONResponse({"error": "endpoint required"}, status_code=400)
    result = save_preferences(get_supabase(), endpoint, enabled_signals, spike_threshold, vol_threshold, strike_zone)
    # Oct 19 2026 fix: this used to return {"error": ...} with a plain 200
    # on a Supabase failure, which looks like success to fetch() (it only
    # throws on a network error, never on a 200 with an error body) --
    # the frontend's toggle would show "muted" while the DB row never
    # actually changed and kept sending real pushes. A real error status
    # lets the caller (usePushPreferences.toggleSignal) tell the two apart.
    if "error" in result:
        return JSONResponse(result, status_code=500)
    return result

def _is_owner_email(email: str) -> bool:
    import os as _os
    return bool(email) and email.strip().lower() == _os.getenv("ADMIN_EMAIL", "megha.jethmalani@gmail.com").strip().lower()

@app.get("/admin/trading-bot")
async def trading_bot_status(request: Request):
    """Owner-only: is the Trading Bot app logged in today, and where to log in. Everyone else gets is_owner false."""
    from api.price_alerts import _who
    from fastapi.concurrency import run_in_threadpool
    email, bad = await _who(request)
    if bad or not _is_owner_email(email):
        return {"is_owner": False}
    from services.trading_bot_login import status
    return await run_in_threadpool(status)


@app.post("/admin/trading-bot")
async def trading_bot_finish(request: Request):
    """Owner-only: finish today's Trading Bot login with the one-time token Zerodha sent to the callback page."""
    from api.price_alerts import _who
    from fastapi.concurrency import run_in_threadpool
    email, bad = await _who(request)
    if bad:
        return bad
    if not _is_owner_email(email):
        return JSONResponse({"error": "Not available"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    from services.trading_bot_login import finish
    code, reply = await run_in_threadpool(finish, str((body or {}).get("request_token") or ""))
    return JSONResponse(reply, status_code=code)


@app.get("/push-telegram")
async def push_telegram_get(request: Request, endpoint: str = ""):
    """Owner-only: is this device the one mirrored to the owner's Telegram? Everyone else just gets is_owner false."""
    from api.price_alerts import _who
    email, bad = await _who(request)
    if bad or not _is_owner_email(email):
        return {"is_owner": False}
    on = False
    try:
        r = get_supabase().from_("push_subscriptions").select("telegram_mirror").eq("endpoint", endpoint).limit(1).execute().data
        on = bool(r and r[0].get("telegram_mirror"))
    except Exception:
        pass
    return {"is_owner": True, "mirror": on}

@app.post("/push-telegram")
async def push_telegram_post(request: Request):
    from api.price_alerts import _who
    email, bad = await _who(request)
    if bad:
        return bad
    if not _is_owner_email(email):
        return JSONResponse({"error": "Not available"}, status_code=403)
    body = await request.json()
    sb = get_supabase()
    if body.get("test"):
        from services.alert_engine import send_telegram
        ok = send_telegram("GreekNova test: your Telegram will show the alerts you choose on the Alerts page.", markdown=False)
        return {"ok": bool(ok)} if ok else JSONResponse({"error": "Telegram did not accept the message"}, status_code=502)
    endpoint = body.get("endpoint")
    if not endpoint:
        return JSONResponse({"error": "endpoint required"}, status_code=400)
    on = bool(body.get("on"))
    try:
        if on:   # only one device is ever mirrored
            sb.from_("push_subscriptions").update({"telegram_mirror": False}).eq("telegram_mirror", True).execute()
        sb.from_("push_subscriptions").update({"telegram_mirror": on}).eq("endpoint", endpoint).execute()
        return {"ok": True, "mirror": on}
    except Exception:
        return JSONResponse({"error": "Could not save"}, status_code=500)

@app.get("/push-screens")
def push_screens_get(endpoint: str):
    from api.push_notifications import get_screens
    return get_screens(get_supabase(), endpoint)

@app.post("/push-screens")
async def push_screens_post(request: Request):
    from api.push_notifications import save_screens
    body = await request.json()
    endpoint = body.get("endpoint")
    if not endpoint:
        return JSONResponse({"error": "endpoint required"}, status_code=400)
    result = save_screens(get_supabase(), endpoint, body)
    if "error" in result:
        return JSONResponse(result, status_code=500)
    return result

@app.get("/premarket-brief")
def premarket_brief():
    from api.premarket_brief import get_premarket_brief
    return get_premarket_brief(get_supabase())

@app.get("/push-check-now")
def push_check_now():
    try:
        from services.push_checker import run_push_checks
        run_push_checks(get_supabase())
        return {"status": "triggered"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.post("/push-subscribe")
async def push_subscribe(request: Request):
    from api.push_notifications import save_subscription
    body = await request.json()
    subscription = body.get("subscription")
    threshold = body.get("spikeThreshold", 10)
    # Oct 7 2026: volThreshold/enabledSignals are optional -- a brand new
    # subscription (first-ever enable) won't have them yet, which is fine,
    # the column defaults (20 / null-means-all) cover that case. But this
    # endpoint also fires on every RE-subscribe (disable->enable cycle,
    # or the browser invalidating a dead subscription and recreating it),
    # which gets a new push endpoint and therefore a new DB row -- without
    # passing these along too, that new row silently reset vol_threshold
    # and enabled_signals back to defaults, discarding whatever the person
    # had customized, even though spike_threshold (passed every time)
    # correctly carried over. See AlertsContext.enableAlerts().
    vol_threshold = body.get("volThreshold")
    enabled_signals = body.get("enabledSignals")
    strike_zone = body.get("strikeZone")
    if not subscription:
        return {"error": "Missing subscription"}
    supabase = get_supabase()
    return save_subscription(supabase, subscription, threshold, vol_threshold, enabled_signals, strike_zone)

@app.post("/push-unsubscribe")
async def push_unsubscribe(request: Request):
    from api.push_notifications import remove_subscription
    body = await request.json()
    endpoint = body.get("endpoint")
    if not endpoint:
        return {"error": "Missing endpoint"}
    supabase = get_supabase()
    return remove_subscription(supabase, endpoint)

@app.get("/oi-buildup-period")
def oi_buildup_period(period: str = "weekly", symbol: str = None, sector: str = None, stealth: int = 0):
    from api.oi_buildup_period import get_oi_buildup_period
    if period not in ("weekly", "monthly"):
        return {"error": "period must be 'weekly' or 'monthly'"}
    sym = (symbol or "").strip().upper()
    if sym and not re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym):
        return {"error": "invalid symbol", "results": []}
    sec = (sector or "").strip() or None
    if sec:
        from services.sector_map import SECTOR_MAP
        if sec not in SECTOR_MAP:
            return {"error": "unknown sector", "results": []}
    return get_oi_buildup_period(get_supabase(), period, only_symbol=sym or None, sector=sec, stealth=bool(stealth))

@app.get("/fetch-delivery")
def fetch_delivery():
    try:
        fetch_delivery_data()
        return {"status": "triggered"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

@app.get("/run-archive")
def run_archive():
    try:
        archive_old_snapshots()
        return {"status": "archive triggered"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}

# ── CommodityNova routes ───────────────────────────────────────────────────
app.include_router(mcx_router, prefix="/mcx", tags=["MCX"])
app.include_router(mcx_oi_map_router, prefix="/mcx", tags=["MCX"])
# ──────────────────────────────────────────────────────────────────────────
