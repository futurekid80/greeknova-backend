"""Dec 28 2026: splits and bonuses, spotted on the morning they happen and corrected only after Manish approves.

1. detect(): once the pre-open is over, Kite's previous close already carries the exchange's new share size while ours does not. A gap
   that matches a usual split/bonus ratio is saved as a candidate and sent on Telegram with a private link. Any other big gap is
   only reported ("needs a look"). No extra NSE download is involved.
2. The link opens a page; only its button (a POST) approves, so a link preview cannot.
3. Approval runs the database function apply_corporate_action: backup first, then the stock's stored history on the new share size.
   undo_corporate_action(symbol, day) puts everything back.
4. finalize_ex_day(): in the evening the day's own row gets NSE's final close and OI against the corrected previous day. The day
   stays tagged NEUTRAL: a split is not positioning."""
import html
import secrets
from datetime import date, datetime, timedelta, timezone

RATIOS = (1.1, 1.125, 1.2, 1.25, 4 / 3, 1.5, 5 / 3, 1.75, 2, 2.5, 3, 4, 5, 6, 7.5, 8, 10, 15, 20, 25, 50, 100)
MIN_GAP = 0.04      # smaller gaps are not splits
TOLERANCE = 0.005   # how closely a gap must match a ratio
LINK_HOURS = 60
API = "https://api.greeknova.com"


def match_ratio(stored, adjusted):
    """Shares per old share, or None when the gap fits no usual ratio."""
    r = stored / adjusted
    best = min(RATIOS, key=lambda x: abs(x - r) / x)
    return round(best, 6) if abs(best - r) / best <= TOLERANCE else None


def find_gaps(stored, kite_close, min_same=0.9):
    """stored / kite_close: {symbol: previous close}. -> (list of (symbol, stored, kite, ratio or None), reason it was skipped).
    Skipped unless nearly all stocks agree: before the pre-open Kite still shows the close of the day before."""
    both = [s for s in stored if stored[s] and kite_close.get(s)]
    if len(both) < 100:
        return [], f"only {len(both)} stocks to compare"
    same = sum(1 for s in both if abs(stored[s] / kite_close[s] - 1) <= 0.002)
    if same < min_same * len(both):
        return [], f"only {same} of {len(both)} previous closes agree; Kite is not on today's session yet"
    out = []
    for s in both:
        if abs(stored[s] / kite_close[s] - 1) > MIN_GAP:
            out.append((s, stored[s], kite_close[s], match_ratio(stored[s], kite_close[s]) if stored[s] > kite_close[s] else None))
    return out, None


def _flush():
    """Drop every copy of the old numbers."""
    from services.fut_oi_final import refresh_eod_caches
    from utils.db import get_supabase
    try:
        import api.cpr as c
        c._cpr_cache, c._cpr_cache_time = {}, 0
        import services.fut_oi_push as p
        p._S.update({"day": None, "base": None, "prev_px": None})
    except Exception as e:
        print(f"[corp_actions] cache: {e}")
    refresh_eod_caches(get_supabase())


def detect(sb, kite, today, notify=True):
    from utils.corp_action import flagged_days
    day = today.isoformat()
    last = sb.from_("daily_oi_summary").select("trade_date").eq("symbol", "NIFTY").lt("trade_date", day).order("trade_date", desc=True).limit(1).execute().data
    if not last:
        return "no stored day"
    stored = {r["symbol"]: float(r["close_price"]) for r in (sb.from_("daily_oi_summary").select("symbol,close_price")
              .eq("trade_date", last[0]["trade_date"]).limit(1000).execute().data or []) if r.get("close_price")}
    from services.fno_universe import INDICES
    syms = [s for s in stored if s not in INDICES]
    q = kite.quote([f"NSE:{s}" for s in syms])
    gaps, skipped = find_gaps({s: stored[s] for s in syms}, {s: float(((q.get(f"NSE:{s}") or {}).get("ohlc") or {}).get("close") or 0) for s in syms})
    if skipped:
        print(f"[corp_actions] {skipped}")
        return skipped
    known = {r["symbol"] for r in (sb.from_("corp_action_candidates").select("symbol").eq("trade_date", day).limit(500).execute().data or [])}
    known |= {s for s, d in flagged_days(sb) if d == day}
    new = [g for g in gaps if g[0].upper() not in known]
    for sym, old, adj, ratio in new:
        token = secrets.token_urlsafe(24)
        sb.from_("corp_action_candidates").insert({"token": token, "symbol": sym, "trade_date": day, "factor": ratio, "stored_close": old,
                                                   "adjusted_close": adj, "status": "pending" if ratio else "look"}).execute()
        if not notify:
            continue
        from services.alert_engine import send_telegram
        if ratio:
            send_telegram(f"GreekNova: {sym} looks like a split or bonus today.\nPrevious close {old:g} became {adj:g} (1 old share = {ratio:g} new).\n"
                          f"Nothing is changed yet. Review and approve: {API}/public/corp-action/{token}", markdown=False)
        else:
            send_telegram(f"GreekNova: {sym} needs a look. Its previous close is {old:g} with us and {adj:g} at Zerodha, which is not a usual "
                          f"split or bonus ratio (maybe a demerger or special dividend). Nothing is changed.", markdown=False)
    msg = f"{len(gaps)} gap(s), {len(new)} new: {', '.join(g[0] for g in new)}" if gaps else f"no split or bonus among {len(syms)} stocks"
    print(f"[corp_actions] {msg}")
    return msg


def _get(sb, token):
    if not token or len(token) > 80:
        return None
    r = sb.from_("corp_action_candidates").select("*").eq("token", token).limit(1).execute().data or []
    if not r:
        return None
    born = datetime.fromisoformat(r[0]["created_at"].replace("Z", "+00:00"))
    return None if datetime.now(timezone.utc) - born > timedelta(hours=LINK_HOURS) else r[0]


def _html(body):
    return ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><meta name=robots content=noindex>"
            "<title>GreekNova split check</title><body style='font:17px system-ui;max-width:480px;margin:32px auto;padding:0 18px;line-height:1.5'>" + body)


def page(sb, token):
    c = _get(sb, token)
    if not c:
        return 404, _html("<h2>Link not valid</h2><p>It may have expired. Nothing was changed.</p>")
    e = lambda v: html.escape(str(v))
    head = (f"<h2>{e(c['symbol'])}</h2><p>Date: {e(c['trade_date'])}<br>Our previous close: {e(c['stored_close'])}<br>"
            f"Zerodha's previous close: {e(c['adjusted_close'])}</p>")
    if c["status"] != "pending" or not c.get("factor"):
        return 200, _html(head + f"<p>Status: <b>{e(c['status'])}</b>. Nothing to approve.</p>")
    f = f"{float(c['factor']):g}"
    btn = "font:inherit;padding:12px 18px;border-radius:8px;border:1px solid #888;margin:6px 8px 6px 0;"
    return 200, _html(head + f"<p>This looks like 1 old share = <b>{f} new shares</b>.</p><p>Approving divides the stored older prices by {f} and "
                      f"multiplies older volume and futures OI by {f}, for this stock only. A backup is taken first and it can be undone.</p>"
                      f"<form method=post action='/public/corp-action/{e(token)}?do=approve'><button style='{btn}background:#0a7d4f;color:#fff'>Approve</button></form>"
                      f"<form method=post action='/public/corp-action/{e(token)}?do=reject'><button style='{btn}background:#fff'>Not a split</button></form>")


def decide(sb, token, do, background=None):
    c = _get(sb, token)
    if not c or do not in ("approve", "reject"):
        return 404, _html("<h2>Link not valid</h2><p>Nothing was changed.</p>")
    if not c.get("factor"):
        return 409, _html("<p>Nothing to approve.</p>")
    now = datetime.now(timezone.utc).isoformat()
    # claimed by one request only: a double tap finds nothing pending
    got = sb.from_("corp_action_candidates").update({"status": "working" if do == "approve" else "rejected", "decided_at": now})\
        .eq("token", token).eq("status", "pending").execute().data or []
    if not got:
        return 200, _html("<h2>Already decided</h2><p>Nothing more was changed.</p>")
    if do == "reject":
        return 200, _html("<h2>Marked as not a split</h2><p>Nothing was changed.</p>")
    try:
        res = sb.rpc("apply_corporate_action", {"p_symbol": c["symbol"], "p_day": c["trade_date"], "p_factor": c["factor"],
                                                "p_adj_close": c["adjusted_close"], "p_note": f"split/bonus {float(c['factor']):g}, approved by link"}).execute().data
    except Exception as ex:
        sb.from_("corp_action_candidates").update({"status": "pending", "result": {"error": str(ex)[:300]}}).eq("token", token).execute()
        print(f"[corp_actions] apply failed for {c['symbol']}: {ex}")
        return 500, _html("<h2>Could not be applied</h2><p>Nothing was changed. You can try again.</p>")
    sb.from_("corp_action_candidates").update({"status": "applied", "result": res}).eq("token", token).execute()
    print(f"[corp_actions] applied {c['symbol']} {c['trade_date']} x{c['factor']}: {res}")
    (background or (lambda fn: fn()))(_flush)
    n = sum(int(v) for v in (res or {}).values()) if isinstance(res, dict) else 0
    return 200, _html(f"<h2>Done</h2><p>{html.escape(c['symbol'])}: {n} stored rows corrected, with a backup. Screens refresh within a minute.</p>")


def day_factors(sb, day):
    """{SYMBOL: factor} for corrected splits ON that day: OI read before it must be multiplied by the factor. Never raises."""
    try:
        rows = sb.from_("corporate_action_days").select("symbol,price_factor,history_scaled").eq("trade_date", day).limit(500).execute().data or []
        return {r["symbol"].upper(): float(r["price_factor"]) for r in rows if r.get("history_scaled") and r.get("price_factor")}
    except Exception as e:
        print(f"[corp_actions] factors unavailable: {e}")
        return {}


def ex_day_row(prev, cash, futs):
    """The split day's own numbers: NSE's final close and OI against the previous stored day (already on the new share size)."""
    def num(v):
        try:
            return float(v)
        except Exception:
            return None
    pct = lambda a, b: round((a - b) / b * 100, 2) if a is not None and b else None
    up = {"fut_signal": "NEUTRAL"}
    if cash and prev.get("close_price"):
        base, nse = float(prev["close_price"]), cash.get("PREV_CLOSE") or 0  # NSE's own adjusted close when it is on the new scale
        up.update(close_price=cash["CLOSE_PRICE"], price_chg_pct=pct(cash["CLOSE_PRICE"], nse if abs(nse / base - 1) < 0.02 else base))
    for i, (c, p) in enumerate((("fut_oi_close", "fut_oi_chg_pct"), ("fut_oi_close_next", "fut_oi_chg_pct_next"))):
        oi = num(futs[i].get("OpnIntrst")) if futs and len(futs) > i else None
        if oi is not None:
            up[c] = oi
            if prev.get(c):
                up[p] = pct(oi, float(prev[c]))
    return up


def finalize_ex_day(sb, day):
    """Before the evening / next-morning check. Does nothing on a day without a corrected split."""
    todo = day_factors(sb, day)
    if not todo:
        return {}
    from services.bars_check import _nse_cash
    from services.fut_history_backfill import _fo_rows
    from utils.market_calendar import get_prev_trading_day
    d = date.fromisoformat(day)
    cash, fo, done = _nse_cash(d) or {}, _fo_rows(d) or {}, {}
    if not cash or not fo:
        return {"skipped": "NSE files not out yet"}
    before = get_prev_trading_day(d).isoformat()
    for s in todo:
        p = sb.from_("daily_oi_summary").select("close_price,fut_oi_close,fut_oi_close_next").eq("symbol", s).eq("trade_date", before).limit(1).execute().data
        if p:
            done[s] = ex_day_row(p[0], cash.get(s), fo.get(s))
            sb.from_("daily_oi_summary").update(done[s]).eq("symbol", s).eq("trade_date", day).execute()
    return done
