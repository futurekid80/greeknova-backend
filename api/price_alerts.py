"""Personal price alerts (Dec 11 2026, TRIAL).
A member sets "symbol crosses above/below a price" with an optional note of their own; when the latest
price (cmp_prices, refreshed every ~5 min) is on that side, a push goes to the device that set it, once.
A reminder tool for the member's own level -- no suggestions from GreekNova."""
import json
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from utils.db import get_supabase

router = APIRouter()
MAX_ACTIVE = 10
MAX_MSG = 100


def _latest_prices(sb, symbols):
    """Latest cmp per symbol from the most recent rows (cheap: only asked symbols)."""
    out = {}
    if not symbols:
        return out
    rows = (sb.from_("cmp_prices").select("symbol,cmp,timestamp").in_("symbol", list(symbols))
            .order("timestamp", desc=True).limit(max(50, len(symbols) * 3)).execute().data or [])
    for r in rows:
        s = r["symbol"]
        if s not in out:
            try:
                out[s] = (float(r["cmp"]), r["timestamp"])
            except Exception:
                pass
    return out


async def _who(request: Request):
    from services.kite_byot import _who as who
    return await who(request)


_SYM_CACHE: dict = {"t": 0, "v": []}


@router.get("/price-alerts/symbols")
async def alert_symbols(request: Request):
    """Every symbol a member can set an alert on (F&O stocks + the main indices), for the type-ahead list."""
    email, bad = await _who(request)
    if bad:
        return bad
    import time
    if time.time() - _SYM_CACHE["t"] < 3600 and _SYM_CACHE["v"]:
        return {"symbols": _SYM_CACHE["v"]}
    sb = get_supabase()
    rows = sb.from_("fno_universe_state").select("symbol").limit(1000).execute().data or []
    syms = sorted({r["symbol"] for r in rows if r.get("symbol")} | {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"})
    _SYM_CACHE.update({"t": time.time(), "v": syms})
    return {"symbols": syms}


@router.get("/price-alerts")
async def list_alerts(request: Request, endpoint: str = ""):
    email, bad = await _who(request)
    if bad:
        return bad
    sb = get_supabase()
    rows = (sb.from_("price_alerts").select("id,symbol,direction,price,message,active,created_at,triggered_at,trigger_price")
            .eq("user_email", email).order("created_at", desc=True).limit(60).execute().data or [])
    prices = _latest_prices(sb, {r["symbol"] for r in rows if r["active"]})
    for r in rows:
        p = prices.get(r["symbol"])
        r["current"] = p[0] if p else None
    return {"alerts": rows, "max_active": MAX_ACTIVE}


@router.post("/price-alerts")
async def create_alert(request: Request):
    email, bad = await _who(request)
    if bad:
        return bad
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid request"}, status_code=400)
    symbol = str(body.get("symbol", "")).upper().strip()
    direction = str(body.get("direction", "")).lower().strip()
    endpoint = str(body.get("endpoint", "")).strip()
    msg = str(body.get("message", "") or "").strip()[:MAX_MSG]
    try:
        price = float(body.get("price"))
    except Exception:
        return JSONResponse({"error": "Enter a valid price"}, status_code=400)
    if direction not in ("above", "below") or price <= 0 or not symbol:
        return JSONResponse({"error": "Pick a symbol, a direction and a price"}, status_code=400)
    if not endpoint:
        return JSONResponse({"error": "Turn on notifications on this device first", "code": "no_push"}, status_code=400)
    sb = get_supabase()
    sub = sb.from_("push_subscriptions").select("id").eq("endpoint", endpoint).limit(1).execute().data
    if not sub:
        return JSONResponse({"error": "Turn on notifications on this device first", "code": "no_push"}, status_code=400)
    cur = _latest_prices(sb, {symbol}).get(symbol)
    if not cur:
        return JSONResponse({"error": f"We do not have a price for {symbol}"}, status_code=400)
    c = cur[0]
    if (direction == "above" and c >= price) or (direction == "below" and c <= price):
        return JSONResponse({"error": f"{symbol} is already {direction} {price:g} (last price {c:g}). Pick a level on the other side."}, status_code=400)
    n = (sb.from_("price_alerts").select("id", count="exact").eq("user_email", email).eq("active", True).execute().count or 0)
    if n >= MAX_ACTIVE:
        return JSONResponse({"error": f"You can keep up to {MAX_ACTIVE} active alerts. Delete one first."}, status_code=400)
    row = {"user_email": email, "endpoint": endpoint, "symbol": symbol, "direction": direction,
           "price": price, "message": msg or None, "created_price": c}
    res = sb.from_("price_alerts").insert(row).execute()
    return {"status": "created", "alert": (res.data or [row])[0]}


_LAST_TEST = {}


@router.post("/price-alerts/test")
async def test_notification(request: Request):
    """Sends one harmless test notification to the member's own device, so they can see alerts will reach it."""
    import time as _t
    email, bad = await _who(request)
    if bad:
        return bad
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid request"}, status_code=400)
    endpoint = str(body.get("endpoint", "")).strip()
    if not endpoint:
        return JSONResponse({"error": "Notifications are not switched on for this device. Turn them on in Alerts first."}, status_code=400)
    if _t.time() - _LAST_TEST.get(email, 0) < 20:
        return JSONResponse({"error": "Please wait a few seconds before testing again."}, status_code=429)
    _LAST_TEST[email] = _t.time()
    try:
        sb = get_supabase()
        sub = sb.from_("push_subscriptions").select("*").eq("endpoint", endpoint).limit(1).execute().data
        if not sub:
            return JSONResponse({"error": "This device is not registered for notifications. Turn them on in Alerts first."}, status_code=400)
        from api.push_notifications import _send_one
        ok = _send_one(sb, sub[0], {"title": "GreekNova test notification", "body": "Price alerts will reach this device.", "url": "/price-alerts",
                                    "alert": {"symbol": "TEST", "signal": "PRICE_ALERT_TEST", "message": ""}})
        if not ok:
            return JSONResponse({"error": "Could not reach this device. Turn notifications off and on again in Alerts."}, status_code=502)
        return {"ok": True}
    except Exception:
        return JSONResponse({"error": "Could not send the test right now."}, status_code=500)


@router.delete("/price-alerts/{alert_id}")
async def delete_alert(alert_id: int, request: Request):
    email, bad = await _who(request)
    if bad:
        return bad
    sb = get_supabase()
    sb.from_("price_alerts").delete().eq("id", alert_id).eq("user_email", email).execute()
    return {"status": "deleted"}


def run_price_alert_check():
    """Called by its own scheduler job (separate from the capture/alert jobs). Never raises."""
    try:
        sb = get_supabase()
        rows = sb.from_("price_alerts").select("*").eq("active", True).limit(2000).execute().data or []
        if not rows:
            return
        prices = _latest_prices(sb, {r["symbol"] for r in rows})
        from api.push_notifications import _send_one
        fired = 0
        for r in rows:
            p = prices.get(r["symbol"])
            if not p:
                continue
            cur = p[0]
            hit = (r["direction"] == "above" and cur >= float(r["price"])) or (r["direction"] == "below" and cur <= float(r["price"]))
            if not hit:
                continue
            # mark first so a slow/failed send can never cause repeats
            sb.from_("price_alerts").update({"active": False, "triggered_at": datetime.now(timezone.utc).isoformat(), "trigger_price": cur}).eq("id", r["id"]).eq("active", True).execute()
            sub = sb.from_("push_subscriptions").select("*").eq("endpoint", r["endpoint"]).limit(1).execute().data
            if not sub:
                continue
            word = "above" if r["direction"] == "above" else "below"
            payload = {
                "title": f"Price alert: {r['symbol']} {word} {float(r['price']):g}",
                "body": (r.get("message") or "") + (" | " if r.get("message") else "") + f"Last price {cur:g}",
                "url": "/price-alerts",
                "alert": {"symbol": r["symbol"], "signal": "PRICE_ALERT", "message": r.get("message") or ""},
            }
            _send_one(sb, sub[0], payload)
            fired += 1
        if fired:
            print(f"[PriceAlerts] fired {fired}")
    except Exception as e:
        print(f"[PriceAlerts] check failed: {e}")
