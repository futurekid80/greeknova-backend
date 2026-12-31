"""Dec 29 2026: the daily login of the Trading Bot app (Kite Connect app with the history add-on), done by the owner with one tap.

The server used to log in by itself with the stored password and 2FA. Zerodha does not support that, and from 28 Dec it stopped
handing over the session. Now the owner taps "Log in" on app.greeknova.com; Zerodha sends a one-time request token to our callback
page, and it is exchanged here for the day's session. Only the data account itself is accepted. Without a login, stock bars still come
from NSE's evening file (services/bars_final.py); index and sector bars, VIX close and commodity history wait for the next login."""
import hashlib
import threading
import time

import requests


after_login = []  # filled by main.py: work that needs the price-history login


def status():
    from services.kite_auth import HISTORICAL_API_KEY, HISTORICAL_API_SECRET, _get_historical_token_from_supabase, main_app_has_history
    ready = bool(HISTORICAL_API_KEY and HISTORICAL_API_SECRET)
    return {"is_owner": True, "configured": ready, "connected": bool(main_app_has_history() or (ready and _get_historical_token_from_supabase())),
            "login_url": f"https://kite.zerodha.com/connect/login?v=3&api_key={HISTORICAL_API_KEY}" if ready else None}


def finish(request_token):
    """-> (http status, reply). Never logs or returns a token."""
    from services.kite_auth import HISTORICAL_API_KEY as key, HISTORICAL_API_SECRET as secret, USER_ID, _save_historical_token_to_supabase
    rt = (request_token or "").strip()
    if not key or not secret:
        return 500, {"error": "The Trading Bot app is not set up on the server."}
    if not rt or len(rt) > 200:
        return 400, {"error": "Zerodha did not send a login token. Please try again."}
    try:
        r = requests.post("https://api.kite.trade/session/token", headers={"X-Kite-Version": "3"}, timeout=10,
                          data={"api_key": key, "request_token": rt, "checksum": hashlib.sha256(f"{key}{rt}{secret}".encode()).hexdigest()})
        body = r.json() if r.content else {}
    except Exception as e:
        print(f"[trading_bot] could not reach Zerodha: {type(e).__name__}")
        return 502, {"error": "Could not reach Zerodha. Please try again."}
    data = body.get("data") or {}
    if r.status_code != 200 or not data.get("access_token"):
        print(f"[trading_bot] login refused: {r.status_code} {str(body.get('message'))[:120]}")
        return 401, {"error": str(body.get("message") or "Zerodha did not accept the login.")[:160]}
    if (data.get("user_id") or "").strip().upper() != (USER_ID or "").strip().upper():
        print("[trading_bot] login from another Zerodha account refused")
        return 403, {"error": "This is a different Zerodha account from the one GreekNova uses."}
    _save_historical_token_to_supabase(data["access_token"])
    print("[trading_bot] logged in for today")
    threading.Thread(target=_catch_up, daemon=True).start()
    return 200, {"ok": True}


def _catch_up(days=10):
    """Bars missed while it was not logged in: indices, sector indices, VIX. Not during market hours, when today's bar is unfinished."""
    from datetime import timedelta
    from utils.db import get_supabase
    from utils.market_calendar import today_ist
    from services.kite_auth import get_historical_kite_client
    from services.sector_index_capture import SECTOR_INDEX_TOKENS
    from api.spot_volume_scanner import INDEX_TOKENS
    try:
        sb, kite, today = get_supabase(), get_historical_kite_client(), today_ist()
        last = today if _after_close() else today - timedelta(days=1)
        for table, col, tokens in (("spot_daily_bars", "symbol", INDEX_TOKENS), ("sector_index_daily_bars", "index_symbol", SECTOR_INDEX_TOKENS)):
            rows = []
            for sym, tok in tokens.items():
                try:
                    for c in kite.historical_data(instrument_token=tok, from_date=(today - timedelta(days=days)).isoformat(),
                                                  to_date=last.isoformat(), interval="day", continuous=False, oi=False):
                        row = {col: sym, "trade_date": str(c["date"])[:10], "open": float(c["open"]), "high": float(c["high"]),
                               "low": float(c["low"]), "close": float(c["close"])}
                        if table == "spot_daily_bars":
                            row["volume"] = int(c.get("volume", 0))
                        rows.append(row)
                    time.sleep(0.4)
                except Exception as e:
                    print(f"[trading_bot] {sym}: {e}")
            if rows:
                sb.table(table).upsert(rows, on_conflict=f"{col},trade_date").execute()
            print(f"[trading_bot] catch-up {table}: {len(rows)} bars up to {last}")
        if _after_close():
            from api.vix_backfill import append_vix_daily_close
            append_vix_daily_close()
    except Exception as e:
        print(f"[trading_bot] catch-up failed: {e}")
    for job in list(after_login):
        try:
            job()
        except Exception as e:
            print(f"[trading_bot] after login: {e}")


def _after_close():
    from datetime import datetime, timedelta, timezone
    n = datetime.now(timezone.utc) + timedelta(minutes=330)
    return n.hour * 60 + n.minute >= 945


def remind(sb):
    """15:20 on trading days: one message if today's login is still missing."""
    if status()["connected"]:
        return False
    from services.alert_engine import send_telegram
    send_telegram("GreekNova: the Trading Bot is not logged in today. Open https://app.greeknova.com and tap \"Log in\" in the yellow bar "
                  "before 3:40 pm, or today's index bars and VIX close will wait for your next login.", markdown=False)
    return True
