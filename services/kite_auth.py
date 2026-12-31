from typing import Optional
import os
import json
import time
import requests
import pyotp
from dotenv import load_dotenv

load_dotenv()  # Removed hardcoded local path — uses Railway env vars directly

# Oct 15 2026: every requests.Session() call below used to have no timeout
# at all -- when Kite/Railway networking misbehaved (the "Railway IP may be
# blocked by Kite" case already called out below), a call could hang
# indefinitely instead of failing. That's not just slow: get_oi_pulse()
# calls get_kite_client() -> auto_login() -> _do_login() synchronously
# during market hours, so a hung login here hung the whole /oi-pulse
# request forever -- confirmed live (showed as a perpetually "pending"
# request, no response, no error), and traced to the GreekNova homepage
# getting stuck on its loading skeleton indefinitely since that endpoint
# never settled either way. Every network call here now has a timeout so
# it fails fast and the caller's except/retry logic actually gets to run.
REQUEST_TIMEOUT = 15  # seconds

TOKEN_FILE = os.path.expanduser('~/.greeksnova_token')
API_KEY    = os.getenv('KITE_API_KEY', '90q9h621tubh2kkk')
API_SECRET = os.getenv('KITE_API_SECRET', '')
USER_ID    = os.getenv('ZERODHA_USER_ID', 'DQA100')
PASSWORD   = os.getenv('ZERODHA_PASSWORD', '')
TOTP_SECRET = os.getenv('ZERODHA_TOTP_SECRET', '')

# Cooldown gate: when auto_login() has failed recently (e.g. Zerodha CAPTCHA
# wall), don't let every incoming request re-trigger a fresh 3x30s retry loop
# -- that ties up a request worker per hit and keeps hammering the already-
# flagged login endpoint. While in cooldown, fail fast instead.
_LAST_LOGIN_FAILURE_TS = 0.0
# Oct 31 2026: 120s -> 1800s. Zerodha's scripted login has been answering
# "Invalid CAPTCHA values" since the Oct 24 credential resets, so every retry
# after a cooldown just failed again -- and every morning between the overnight
# token expiry and the first real (OAuth/Mac) login, pollers like the VIX box
# triggered a fresh scripted attempt every 2 minutes (~10-15 failed hits on
# Zerodha per morning). A token saved to Supabase by a real login is still
# picked up immediately (step 2 of get_kite_client runs BEFORE this gate), so a
# longer cooldown only reduces pointless scripted attempts.
_LOGIN_FAILURE_COOLDOWN_SECONDS = 1800


# ── Token health check tracking ───────────────────────────────────────────────
_last_token_check: float = 0
TOKEN_CHECK_INTERVAL = 30 * 60  # 30 minutes


def save_token_to_supabase(access_token: str):
    """Save today's token to Supabase so Railway + Claude Code routines can use it"""
    try:
        from utils.db import get_supabase
        supabase = get_supabase()
        today = time.strftime("%Y-%m-%d")
        now   = time.strftime("%Y-%m-%d %H:%M:%S+00")
        supabase.from_("user_kite_tokens").upsert({
            "email":             "hardhittrader@gmail.com",
            "kite_user_id":      USER_ID,
            "kite_user_name":    "Manish",
            "kite_access_token": access_token,
            "token_date":        today,
            "connected_at":      now,
        }, on_conflict="email").execute()
        print(f"  ✅ Token saved to Supabase for {today}")
    except Exception as e:
        print(f"  ⚠️ Could not save token to Supabase: {e}")


def get_token_from_supabase() -> Optional[str]:
    """Read today's token from Supabase — Railway's source of truth"""
    try:
        from utils.db import get_supabase
        supabase = get_supabase()
        today = time.strftime("%Y-%m-%d")
        result = supabase.from_("user_kite_tokens")\
            .select("kite_access_token, token_date")\
            .eq("email", "hardhittrader@gmail.com")\
            .eq("token_date", today)\
            .limit(1).execute()
        if result.data:
            token = result.data[0]["kite_access_token"]
            print(f"  ✅ Token loaded from Supabase for {today}")
            return token
    except Exception as e:
        print(f"  ⚠️ Could not read token from Supabase: {e}")
    return None


def _do_login(api_key: str = None, api_secret: str = None, label: str = "main") -> object:
    """
    Core login function — performs TOTP login and returns authenticated kite client.
    Does NOT retry — caller handles retries.

    api_key/api_secret default to the module-level main-app credentials
    (API_KEY/API_SECRET). Pass a different pair to authorize a DIFFERENT
    Kite Connect app against this same Zerodha account (same password+TOTP
    flow, just exchanged against a different app) -- used by
    get_historical_kite_client() below for the dedicated Historical-Data
    app, kept fully separate from the main login so nothing here can ever
    affect the live member-login/data-capture session.
    """
    from kiteconnect import KiteConnect

    key = api_key or API_KEY
    secret = api_secret or API_SECRET

    print(f"🔐 Starting auto-login ({label})...")
    session = requests.Session()

    # Step 1: Password login
    login_res = session.post(
        "https://kite.zerodha.com/api/login",
        data={"user_id": USER_ID, "password": PASSWORD},
        timeout=REQUEST_TIMEOUT,
    )
    login_data = login_res.json()

    if login_data.get("status") != "success":
        raise Exception(f"Login failed: {login_data.get('message', 'Unknown error')}")

    request_id = login_data["data"]["request_id"]
    print(f"  ✅ Password accepted, request_id: {request_id[:8]}...")

    # Step 2: TOTP 2FA
    totp = pyotp.TOTP(TOTP_SECRET)
    totp_value = totp.now()
    print(f"  🔢 Generated TOTP: {totp_value}")

    twofa_res = session.post(
        "https://kite.zerodha.com/api/twofa",
        data={
            "user_id":      USER_ID,
            "request_id":   request_id,
            "twofa_value":  totp_value,
            "twofa_type":   "totp",
            "skip_session": True,
        },
        timeout=REQUEST_TIMEOUT,
    )
    twofa_data = twofa_res.json()

    if twofa_data.get("status") != "success":
        raise Exception(f"2FA failed: {twofa_data.get('message', 'Unknown error')}")

    print("  ✅ 2FA accepted")

    # Step 3: Get request token
    login_url = f"https://kite.trade/connect/login?api_key={key}&v=3"
    res = session.get(login_url, allow_redirects=False, timeout=REQUEST_TIMEOUT)
    redirect_url = res.headers.get('Location', '')

    for _ in range(5):
        if 'request_token' in redirect_url:
            break
        if not redirect_url:
            # say what Zerodha's page said (its title only), so the cause can be seen
            import re as _re
            _t = _re.search(r"<title[^>]*>(.*?)</title>", res.text or "", _re.I | _re.S)
            _page = " ".join(_t.group(1).split())[:80] if _t else "no title"
            raise Exception(f"Zerodha accepted the login but gave no session (page {res.status_code}: {_page})")
        res = session.get(redirect_url, allow_redirects=False, timeout=REQUEST_TIMEOUT)
        redirect_url = res.headers.get('Location', '')

    if 'request_token' not in redirect_url:
        raise Exception(f"Could not get request_token from redirect. Railway IP may be blocked by Kite. Token will load from Supabase instead.")

    from urllib.parse import urlparse, parse_qs
    parsed = urlparse(redirect_url)
    request_token = parse_qs(parsed.query).get('request_token', [None])[0]

    if not request_token:
        raise Exception("request_token not found in URL")

    print(f"  ✅ Got request_token: {request_token[:8]}...")

    # Step 4: Exchange for access token
    kite = KiteConnect(api_key=key)
    session_data = kite.generate_session(request_token, api_secret=secret)
    access_token = session_data["access_token"]

    if label == "main":
        # Save locally + Supabase -- only the main app's token is cached to
        # the local file (Mac-only convenience); the historical app's token
        # is Railway-only, saved by get_historical_kite_client() itself.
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
    return kite


def scripted_login_enabled() -> bool:
    """Nov 21 2026: the scripted password+TOTP login is switched OFF unless KITE_SCRIPTED_LOGIN=1 on the server.
    Zerodha answers it with a CAPTCHA ("Invalid CAPTCHA values"), so every attempt failed and only added pointless,
    repeated hits on Zerodha's login. Logging in through app.greeknova.com (the real Zerodha login) is the way."""
    return os.getenv("KITE_SCRIPTED_LOGIN", "").strip() == "1"


def auto_login(max_retries: int = 3, retry_delay: int = 30) -> object:
    """
    Fully automated login with retry logic.
    Retries up to max_retries times with retry_delay seconds between attempts.
    This makes startup login bulletproof against transient network issues.
    """
    if not scripted_login_enabled():
        raise Exception("Scripted Zerodha login is switched off; log in through app.greeknova.com")

    last_error = None

    for attempt in range(1, max_retries + 1):
        try:
            kite = _do_login()
            if attempt > 1:
                print(f"✅ Login successful on attempt {attempt}")
            return kite
        except Exception as e:
            last_error = e
            print(f"⚠️ Login attempt {attempt}/{max_retries} failed: {e}")
            if attempt < max_retries:
                print(f"   Retrying in {retry_delay}s...")
                time.sleep(retry_delay)

    raise Exception(f"All {max_retries} login attempts failed. Last error: {last_error}")


def check_and_refresh_token():
    """
    Token health check — validates current token every 30 mins.
    If token is invalid, auto-logins to get a fresh one.
    Called from the keepalive ping or capture cycle.
    """
    global _last_token_check
    now = time.time()

    # Only check every 30 minutes
    if now - _last_token_check < TOKEN_CHECK_INTERVAL:
        return

    _last_token_check = now

    try:
        from kiteconnect import KiteConnect
        kite = KiteConnect(api_key=API_KEY)

        # Try Supabase token first
        supabase_token = get_token_from_supabase()
        if supabase_token:
            kite.set_access_token(supabase_token)
            try:
                kite.profile()
                print("💚 Token health check: OK")
                return
            except Exception:
                print("⚠️ Token health check: Token invalid — refreshing...")

        # Token invalid — auto-login
        auto_login()
        print("✅ Token refreshed via health check")

    except Exception as e:
        print(f"❌ Token health check failed: {e}")


HISTORICAL_API_KEY    = os.getenv('TRADING_BOT_API_KEY', '')
HISTORICAL_API_SECRET = os.getenv('TRADING_BOT_API_SECRET', '')
HISTORICAL_TOKEN_EMAIL = "trading-bot-historical@internal"


def _save_historical_token_to_supabase(access_token: str):
    try:
        from utils.db import get_supabase
        supabase = get_supabase()
        today = time.strftime("%Y-%m-%d")
        now   = time.strftime("%Y-%m-%d %H:%M:%S+00")
        supabase.from_("user_kite_tokens").upsert({
            "email":             HISTORICAL_TOKEN_EMAIL,
            "kite_user_id":      USER_ID,
            "kite_user_name":    "Trading Bot (historical-only)",
            "kite_access_token": access_token,
            "token_date":        today,
            "connected_at":      now,
        }, on_conflict="email").execute()
        print(f"  ✅ Historical token saved to Supabase for {today}")
    except Exception as e:
        print(f"  ⚠️ Could not save historical token to Supabase: {e}")


def _get_historical_token_from_supabase():
    try:
        from utils.db import get_supabase
        supabase = get_supabase()
        today = time.strftime("%Y-%m-%d")
        result = supabase.from_("user_kite_tokens")\
            .select("kite_access_token, token_date")\
            .eq("email", HISTORICAL_TOKEN_EMAIL)\
            .eq("token_date", today)\
            .limit(1).execute()
        if result.data:
            return result.data[0]["kite_access_token"]
    except Exception as e:
        print(f"  ⚠️ Could not read historical token from Supabase: {e}")
    return None


_main_history = {"day": None, "ok": False}


def main_app_has_history(check=False):
    """Dec 31 2026: can the main login read price history as well? Zerodha refused it in October ("Insufficient permission"), but now says
    history is part of the paid plan. Asked once after each data login; if it ever works, the second daily login is no longer needed."""
    today = time.strftime("%Y-%m-%d")
    if _main_history["day"] == today or not check:
        return _main_history["day"] == today and _main_history["ok"]
    ok = False
    try:
        from datetime import date, timedelta
        d = date.today()
        ok = bool(get_kite_client().historical_data(256265, (d - timedelta(days=7)).isoformat(), d.isoformat(), "day"))
        print(f"[history_check] main login can read price history: {ok}")
    except Exception as e:
        print(f"[history_check] main login cannot read price history: {str(e)[:160]}")
    _main_history.update(day=today, ok=ok)
    return ok


def get_historical_kite_client():
    """
    Dedicated client for kite.historical_data() calls ONLY (Oct 23 2026) --
    the main app's Kite Connect key is personal/multiuser and structurally
    cannot hold the Historical Data add-on (confirmed via "Insufficient
    permission for that call" on every symbol from 2026-10-22). This uses
    a SEPARATE, properly-typed Kite Connect app ("Trading Bot",
    TRADING_BOT_API_KEY/SECRET) that does carry the add-on. Since Dec 29 2026 the
    owner logs in to it once a day with a button (services/trading_bot_login.py).

    Deliberately isolated from get_kite_client()/the main session: its own
    env vars, its own Supabase-cached token row (a different email key), no
    shared state. A failure or expired subscription here can only affect
    code that explicitly calls this function (currently just the Wolves
    Scanner's weekly/monthly cache) -- it can never break member login,
    live quotes/OI capture, or anything else running on the main client.
    Raises if TRADING_BOT_API_KEY/SECRET aren't set, so callers should
    wrap this in a try/except and fall back (e.g. to a shorter-lookback
    reconstruction) rather than let it take down the whole job.
    """
    from kiteconnect import KiteConnect

    if not HISTORICAL_API_KEY or not HISTORICAL_API_SECRET:
        raise Exception("TRADING_BOT_API_KEY/TRADING_BOT_API_SECRET not set")

    token = _get_historical_token_from_supabase()
    if token:
        kite = KiteConnect(api_key=HISTORICAL_API_KEY)
        kite.set_access_token(token)
        try:
            kite.profile()
            return kite
        except Exception:
            print("  ⚠️ Trading Bot session no longer valid")

    # Dec 29 2026: no scripted login any more; the owner logs in once a day (services/trading_bot_login.py).
    if main_app_has_history():
        return get_kite_client()
    raise Exception("Trading Bot is not logged in today")


def get_kite_client():
    """
    Get authenticated Kite client.
    Priority: 1) Local file (Mac), 2) Supabase (Railway), 3) Auto-login with retry
    """
    from kiteconnect import KiteConnect
    today = time.strftime("%Y-%m-%d")

    # ── 1. Try local token file ───────────────────────────────────────────────
    if os.path.exists(TOKEN_FILE):
        try:
            with open(TOKEN_FILE) as f:
                token_data = json.load(f)
            if token_data.get("date") == today:
                kite = KiteConnect(api_key=API_KEY)
                kite.set_access_token(token_data["access_token"])
                kite.profile()  # Validate
                print("  ✅ Using cached local token")
                return kite
        except Exception:
            print("  ⚠️ Local token invalid, trying Supabase...")

    # ── 2. Try Supabase token ─────────────────────────────────────────────────
    supabase_token = get_token_from_supabase()
    if supabase_token:
        kite = KiteConnect(api_key=API_KEY)
        kite.set_access_token(supabase_token)
        try:
            kite.profile()  # Validate
            print("  ✅ Using Supabase token")
            return kite
        except Exception:
            print("  ⚠️ Supabase token invalid, attempting auto-login...")

    # ── 3. Auto-login with retry ──────────────────────────────────────────────
    global _LAST_LOGIN_FAILURE_TS
    now = time.time()
    if now - _LAST_LOGIN_FAILURE_TS < _LOGIN_FAILURE_COOLDOWN_SECONDS:
        remaining = int(_LOGIN_FAILURE_COOLDOWN_SECONDS - (now - _LAST_LOGIN_FAILURE_TS))
        raise Exception(
            f"Kite login is in cooldown after a recent failure, retrying in ~{remaining}s "
            f"(this avoids hammering Zerodha's login on every request)"
        )
    if TOTP_SECRET and PASSWORD:
        try:
            # Fail fast on the lazy per-request path: one attempt, no
            # in-request backoff -- the cooldown above keeps us from retrying
            # every few seconds, so there's no benefit to a slow 3x30s loop
            # blocking this particular request too.
            return auto_login(max_retries=1, retry_delay=0)
        except Exception:
            _LAST_LOGIN_FAILURE_TS = time.time()
            raise
    else:
        raise Exception("No valid token found and TOTP_SECRET/PASSWORD not set")
