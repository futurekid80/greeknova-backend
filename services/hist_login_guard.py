"""Dec 29 2026: the Trading Bot (daily history) login, stopped after 3 failures in a day.

On 28 Dec Zerodha accepted the password and 2FA but gave no session, and five jobs kept logging in again every 5 minutes all day. Now
the third failure pauses it for the day with one Telegram message. A fresh login in the app, or the next day, allows 3 more tries."""
import threading
import time

MAX_FAILS = 3
_lock = threading.Lock()
_state = {"day": None, "fails": 0, "told": False, "why": ""}


def _today():
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 19800))


def _roll():
    if _state["day"] != _today():
        _state.update(day=_today(), fails=0, told=False, why="")


def reset():
    with _lock:
        _state.update(fails=0, why="")


def _tell(why):
    """One message a day, also across restarts."""
    try:
        from utils.db import get_supabase
        sb, day = get_supabase(), _today()
        old = sb.from_("job_status").select("detail").eq("job_name", "trading_bot_login").limit(1).execute().data or []
        if old and str(old[0].get("detail") or "")[:10] == day:
            return
        from main import _record_job_status
        _record_job_status(sb, "trading_bot_login", "fail", detail=f"{day} {why}"[:200])
        from services.alert_engine import send_telegram
        send_telegram("GreekNova: the Trading Bot login at Zerodha failed 3 times today, so it is paused.\n"
                      f"Reason: {why[:150]}\nDaily price bars will come from NSE's evening file. Please check the app at developers.kite.trade, "
                      "then log in to GreekNova again to allow new tries.", markdown=False)
    except Exception as e:
        print(f"[hist_login] could not send the message: {e}")


def guarded_login(login):
    """Runs login() one at a time. Raises without contacting Zerodha while paused."""
    with _lock:
        _roll()
        if _state["fails"] >= MAX_FAILS:
            raise Exception(f"Trading Bot login paused for today after {MAX_FAILS} failures ({_state['why'][:80]})")
        try:
            r = login()
            _state.update(fails=0, why="")
            return r
        except Exception as e:
            _state["fails"] += 1
            _state["why"] = str(e)
            tell = _state["fails"] >= MAX_FAILS and not _state["told"]
            _state["told"] = _state["told"] or tell
            print(f"[hist_login] failure {_state['fails']} of {MAX_FAILS}: {e}")
            if tell:
                threading.Thread(target=_tell, args=(str(e),), daemon=True).start()
            raise
