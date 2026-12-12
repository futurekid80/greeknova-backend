"""Strike Stealth ELITE push alerts (Dec 12 2026, preview: only devices that opted in on /alerts?v=new receive them).
Reads the hits the 5-minute Stealth job already saves (option_stealth_events); never touches that job or the 5-minute
capture. Each saved hit is announced at most once (stealth_push_sent). Only ELITE tier, 5-min window, Buying/Writing."""
from datetime import datetime, timezone, timedelta


def run_stealth_push_check(supabase=None):
    try:
        if supabase is None:
            from utils.db import get_supabase
            supabase = get_supabase()
        # nobody opted in -> nothing to do
        subs = supabase.from_("push_subscriptions").select("endpoint").eq("enabled", True).eq("stealth_enabled", True).limit(1).execute().data
        if not subs:
            return 0
        since = (datetime.now(timezone.utc) - timedelta(minutes=12)).isoformat()
        rows = (supabase.from_("option_stealth_events").select("*")
                .eq("window", "5min").eq("tier", "ELITE").in_("activity", ["BUYING", "WRITING"])
                .gte("first_seen", since).order("first_seen").limit(300).execute().data or [])
        if not rows:
            return 0
        keys = [r["event_key"] for r in rows if r.get("event_key")]
        done = {x["event_key"] for x in (supabase.from_("stealth_push_sent").select("event_key").in_("event_key", keys).execute().data or [])}
        from api.push_notifications import broadcast_alert
        sent = 0
        for r in rows:
            k = r.get("event_key")
            if not k or k in done:
                continue
            # mark first, so a slow or failed send can never cause a repeat
            try:
                supabase.from_("stealth_push_sent").insert({"event_key": k}).execute()
            except Exception:
                continue
            old_oi, new_oi = float(r.get("old_oi") or 0), float(r.get("new_oi") or 0)
            prem = float(r.get("new_premium") or 0)
            money = max(new_oi - old_oi, 0) * prem
            oi_pct = r.get("oi_pct")
            broadcast_alert(supabase, {
                "symbol": r.get("symbol"), "signal": "STEALTH_ELITE", "strike": float(r["strike"]) if r.get("strike") is not None else None,
                "optionType": r.get("option_type"), "oiPct": float(oi_pct) if oi_pct is not None else None,
                "ltp": prem or None, "activity": r.get("activity"), "moneyAdded": round(money),
                "message": f"Strike Stealth ELITE {str(r.get('activity') or '').lower()}", "url": "/strike-stealth",
            })
            sent += 1
        if sent:
            print(f"[StealthPush] announced {sent}")
        return sent
    except Exception as e:
        print(f"[StealthPush] check failed: {e}")
        return 0
