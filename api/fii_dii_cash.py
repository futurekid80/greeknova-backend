"""
api/fii_dii_cash.py
FII / DII cash-market buy, sell and net (Rs crore), NSE provisional figures.
Source: https://www.nseindia.com/api/fiidiiTradeReact  (returns the latest published day only)

Dec 2 2026: until now these were saved only as a side effect of someone opening the EOD
report or pre-market brief, so the Participant Flow page had nothing to show and days could
be missing. This module fetches on a schedule and files each day under the DATE NSE reports
(not "today"), so an early run can never store yesterday's numbers under today's date.
"""
import time as time_module
from datetime import datetime

import pytz
import requests

from utils.db import get_supabase

IST = pytz.timezone("Asia/Kolkata")
_NSE_HOME = "https://www.nseindia.com"
_NSE_API = "https://www.nseindia.com/api/fiidiiTradeReact"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
    "Referer": "https://www.nseindia.com/",
}

_cache: dict = {}
_cache_time: float = 0
_CACHE_TTL = 300


def _num(v):
    try:
        return float(str(v).replace(",", ""))
    except Exception:
        return None


def _fetch_nse():
    """Returns (trade_date_iso, {"FII": {...}, "DII": {...}}) or (None, {}) on failure."""
    s = requests.Session()
    s.headers.update(_HEADERS)
    try:
        s.get(_NSE_HOME, timeout=8)  # NSE hands out the cookie it wants on the home page
    except Exception:
        pass
    r = s.get(_NSE_API, timeout=12)
    if r.status_code != 200:
        print(f"[FiiDiiCash] NSE status {r.status_code}")
        return None, {}
    out, date_iso = {}, None
    for row in r.json():
        cat = str(row.get("category") or "").strip().upper()
        key = "FII" if ("FII" in cat or "FPI" in cat) else "DII" if "DII" in cat else None
        if not key:
            continue
        try:
            d = datetime.strptime(str(row.get("date")).strip(), "%d-%b-%Y").date().isoformat()
        except Exception:
            continue
        date_iso = date_iso or d
        out[key] = {
            "buy": _num(row.get("buyValue")),
            "sell": _num(row.get("sellValue")),
            "net": _num(row.get("netValue")),
        }
    return date_iso, out


def fetch_and_store_fii_dii_cash():
    """Idempotent: safe to run several times an evening and on non-trading days."""
    global _cache, _cache_time
    try:
        date_iso, vals = _fetch_nse()
    except Exception as e:
        print(f"[FiiDiiCash] fetch failed: {e}")
        return {"stored": 0, "error": str(e)}
    if not date_iso or not vals.get("FII") or not vals.get("DII"):
        print("[FiiDiiCash] NSE returned no usable FII/DII rows")
        return {"stored": 0, "error": "no data"}

    sb = get_supabase()
    # Stale guard: if NSE has not rolled over yet it re-serves the previous day's figures under the
    # old date, which is harmless (same date, same numbers). But if the numbers are identical to a
    # DIFFERENT stored day's, treat it as a stale copy and do not file it as a new day.
    try:
        prev = sb.from_("fii_dii_cash").select("trade_date,fii_net,dii_net").neq("trade_date", date_iso) \
            .order("trade_date", desc=True).limit(1).execute().data
        if prev and prev[0]["trade_date"] > date_iso:
            print(f"[FiiDiiCash] NSE date {date_iso} is older than stored {prev[0]['trade_date']}; skipping")
            return {"stored": 0, "date": date_iso, "skipped": "older than stored"}
        if prev and _num(prev[0]["fii_net"]) == vals["FII"]["net"] and _num(prev[0]["dii_net"]) == vals["DII"]["net"]:
            print(f"[FiiDiiCash] {date_iso} figures identical to {prev[0]['trade_date']}; treating as stale, skipping")
            return {"stored": 0, "date": date_iso, "skipped": "identical to previous day"}
    except Exception as e:
        print(f"[FiiDiiCash] stale check failed (continuing): {e}")

    sb.from_("fii_dii_cash").upsert({
        "trade_date": date_iso,
        "fii_buy": vals["FII"]["buy"], "fii_sell": vals["FII"]["sell"], "fii_net": vals["FII"]["net"],
        "dii_buy": vals["DII"]["buy"], "dii_sell": vals["DII"]["sell"], "dii_net": vals["DII"]["net"],
    }).execute()
    _cache = {}
    _cache_time = 0
    print(f"[FiiDiiCash] stored {date_iso}: FII net {vals['FII']['net']} DII net {vals['DII']['net']}")
    return {"stored": 1, "date": date_iso}


def get_fii_dii_cash(days: int = 20):
    """Last N trading days of cash-market FII/DII figures, newest first, with 5-day and N-day sums."""
    global _cache, _cache_time
    days = max(1, min(int(days), 60))
    if _cache.get(days) and (time_module.time() - _cache_time) < _CACHE_TTL:
        return _cache[days]

    rows = get_supabase().from_("fii_dii_cash").select("*").order("trade_date", desc=True).limit(days).execute().data or []
    out = []
    for r in rows:
        out.append({
            "date": r["trade_date"],
            "fii_buy": _num(r.get("fii_buy")), "fii_sell": _num(r.get("fii_sell")), "fii_net": _num(r.get("fii_net")),
            "dii_buy": _num(r.get("dii_buy")), "dii_sell": _num(r.get("dii_sell")), "dii_net": _num(r.get("dii_net")),
        })

    def total(key, n):
        vals = [x[key] for x in out[:n] if x[key] is not None]
        return round(sum(vals), 2) if vals else None

    result = {
        "rows": out,
        "latest_date": out[0]["date"] if out else None,
        "fii_net_5d": total("fii_net", 5), "dii_net_5d": total("dii_net", 5),
        "fii_net_window": total("fii_net", days), "dii_net_window": total("dii_net", days),
        "days": len(out),
    }
    if not out:
        result["error"] = "No cash data yet"
    _cache = {days: result}
    _cache_time = time_module.time()
    return result
