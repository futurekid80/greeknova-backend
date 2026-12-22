"""Study a Method (Dec 22 2026, TRIAL, unlinked page /method-study).

How did a few well-known price rules behave in the past on F&O stocks? The member
picks the rule; nothing here uses GreekNova's own signals, ranks methods, or names
a stock to act on. Read-only on spot_daily_bars. No scheduled job, no writes.

Definitions (kept deliberately simple, shown on the page):
- Level break (previous day high/low): starts at the level itself, or at the open
  if the stock opened beyond it, plus a 0.05% slip because nobody gets the exact
  level (without it, pure random prices wrongly look "better" on this rule).
  Session 1 = that same day's close.
  Previous week / month levels count once: the first day that week / month it crosses.
- RSI(14) / ADX(14), Wilder: known only at the close, so it starts at the NEXT
  day's open. Session 1 = that next day's close.
- Every move is signed in the rule's direction (+ = went the rule's way).
- Compared with "any ordinary day" in the same stocks: that day's open to the close
  N sessions later, same direction, weighted by each stock's signal count.
- A gap over 20% between close and next open is treated as a corporate action
  (split/bonus/demerger): the history is cut there so it can't create fake moves.
"""
import statistics
import threading
import time
from datetime import date, datetime, timedelta, timezone

INDICES = {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX", "NIFTYNXT50"}
HORIZONS = (1, 3, 5, 10)
P = 14
WARMUP = 60          # bars skipped so RSI/ADX have settled; same window for all rules
CORP_GAP = 0.20
SLIP = 0.0005        # level breaks only
BLOCK = 10           # sessions per block; signals in one block move together
MIN_N, MIN_BLOCKS, T_CLEAR = 30, 8, 3.0
MIN_DIFF = 0.10      # % -- smaller gaps vanish in brokerage, so never called different

RULES = [
    {"id": "pdh", "name": "Breaks previous day high", "dir": 1, "group": "level"},
    {"id": "pdl", "name": "Breaks previous day low", "dir": -1, "group": "level"},
    {"id": "pwh", "name": "Breaks previous week high", "dir": 1, "group": "level"},
    {"id": "pwl", "name": "Breaks previous week low", "dir": -1, "group": "level"},
    {"id": "pmh", "name": "Breaks previous month high", "dir": 1, "group": "level"},
    {"id": "pml", "name": "Breaks previous month low", "dir": -1, "group": "level"},
    {"id": "rsi60", "name": "RSI crosses above 60", "dir": 1, "group": "rsi"},
    {"id": "rsi40", "name": "RSI crosses below 40", "dir": -1, "group": "rsi"},
    {"id": "adx_up", "name": "ADX rises above 25, buyers stronger", "dir": 1, "group": "adx"},
    {"id": "adx_dn", "name": "ADX rises above 25, sellers stronger", "dir": -1, "group": "adx"},
]


def rsi_series(c):
    n = len(c)
    out = [None] * n
    if n <= P:
        return out
    ch = [c[i] - c[i - 1] for i in range(1, n)]
    g = sum(max(x, 0.0) for x in ch[:P]) / P
    l = sum(max(-x, 0.0) for x in ch[:P]) / P
    out[P] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    for i in range(P + 1, n):
        x = ch[i - 1]
        g = (g * (P - 1) + max(x, 0.0)) / P
        l = (l * (P - 1) + max(-x, 0.0)) / P
        out[i] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    return out


def adx_series(h, l, c):
    """(adx, +DI, -DI), Wilder smoothing."""
    n = len(c)
    adx, pdi, mdi = [None] * n, [None] * n, [None] * n
    if n <= 2 * P:
        return adx, pdi, mdi
    tr, pdm, mdm = [0.0] * n, [0.0] * n, [0.0] * n
    for i in range(1, n):
        tr[i] = max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm[i] = up if up > dn and up > 0 else 0.0
        mdm[i] = dn if dn > up and dn > 0 else 0.0
    st, sp, sm = sum(tr[1:P + 1]), sum(pdm[1:P + 1]), sum(mdm[1:P + 1])
    dx = []
    for i in range(P, n):
        if i > P:
            st, sp, sm = st - st / P + tr[i], sp - sp / P + pdm[i], sm - sm / P + mdm[i]
        pdi[i] = 100 * sp / st if st else 0.0
        mdi[i] = 100 * sm / st if st else 0.0
        tot = pdi[i] + mdi[i]
        d = 100 * abs(pdi[i] - mdi[i]) / tot if tot else 0.0
        if len(dx) < P:
            dx.append(d)
            if len(dx) == P:
                adx[i] = sum(dx) / P
        else:
            adx[i] = (adx[i - 1] * (P - 1) + d) / P
    return adx, pdi, mdi


def split_segments(bars):
    segs, cur = [], []
    for b in bars:
        if cur and abs(b["o"] / cur[-1]["c"] - 1) > CORP_GAP:
            segs.append(cur)
            cur = []
        cur.append(b)
    if cur:
        segs.append(cur)
    return segs


def _week(d):
    return date.fromisoformat(d).isocalendar()[:2]


def _month(d):
    return d[:7]


def signals_for_segment(bars):
    """rule id -> [(entry_index, entry_price)]"""
    o, h, l, c = ([b[k] for b in bars] for k in "ohlc")
    n = len(bars)
    rs = rsi_series(c)
    adx, pdi, mdi = adx_series(h, l, c)
    out = {r["id"]: [] for r in RULES}
    for hi, lo, key in (("pwh", "pwl", _week), ("pmh", "pml", _month)):
        prev = cur = None          # [high, low] of the last finished / running period
        k0, up, dn = None, False, False
        for i in range(n):
            k = key(bars[i]["d"])
            if k != k0:
                prev, cur, k0, up, dn = cur, [h[i], l[i]], k, False, False
            else:
                cur = [max(cur[0], h[i]), min(cur[1], l[i])]
            if not prev:
                continue
            if not up and h[i] > prev[0]:
                up = True
                if i >= WARMUP:
                    out[hi].append((i, max(o[i], prev[0]) * (1 + SLIP)))
            if not dn and l[i] < prev[1]:
                dn = True
                if i >= WARMUP:
                    out[lo].append((i, min(o[i], prev[1]) * (1 - SLIP)))
    for i in range(WARMUP, n):
        if h[i] > h[i - 1]:
            out["pdh"].append((i, max(o[i], h[i - 1]) * (1 + SLIP)))
        if l[i] < l[i - 1]:
            out["pdl"].append((i, min(o[i], l[i - 1]) * (1 - SLIP)))
        # close-confirmed rules: seen at bar i-1's close, start at bar i's open
        a, b = i - 2, i - 1
        if rs[a] is not None:
            if rs[a] <= 60 < rs[b]:
                out["rsi60"].append((i, o[i]))
            if rs[a] >= 40 > rs[b]:
                out["rsi40"].append((i, o[i]))
        if adx[a] is not None and adx[a] <= 25 < adx[b]:
            if pdi[b] > mdi[b]:
                out["adx_up"].append((i, o[i]))
            elif mdi[b] > pdi[b]:
                out["adx_dn"].append((i, o[i]))
    return out


def study_symbol(bars, day_idx):
    """rows[rule][h] = [(date, block, move%, worst%)], base[h] = [move%], eligible days"""
    rows = {r["id"]: {k: [] for k in HORIZONS} for r in RULES}
    base = {k: [] for k in HORIZONS}
    elig = 0
    for seg in split_segments(bars):
        n = len(seg)
        if n <= WARMUP:
            continue
        elig += n - WARMUP
        for i in range(WARMUP, n):
            for k in HORIZONS:
                if i + k - 1 < n:
                    base[k].append((seg[i + k - 1]["c"] / seg[i]["o"] - 1) * 100)
        sig = signals_for_segment(seg)
        for r in RULES:
            s, level = r["dir"], r["group"] == "level"
            for i, px in sig[r["id"]]:
                for k in HORIZONS:
                    j = i + k - 1
                    if j >= n:
                        continue
                    mv = s * (seg[j]["c"] / px - 1) * 100
                    # On a level-break day we can't know whether the day's extreme came
                    # before or after the break, so only its close counts for that day.
                    pts = [seg[i]["c"]] if level else [seg[i]["l"] if s > 0 else seg[i]["h"]]
                    pts += [b["l"] if s > 0 else b["h"] for b in seg[i + 1:j + 1]]
                    worst = min(0.0, min(s * (p / px - 1) * 100 for p in pts))
                    rows[r["id"]][k].append((seg[i]["d"], day_idx[seg[i]["d"]] // BLOCK, mv, worst, px, seg[j]["c"], seg[j]["d"]))
    return rows, base, elig


def _run(moves):
    best = cur = 0
    for m in moves:
        cur = cur + 1 if m <= 0 else 0
        best = max(best, cur)
    return best


def summarise(rule, k, per_symbol):
    """per_symbol: [(rows, base, elig)]"""
    s = rule["dir"]
    mv, worst, runs, blocks = [], [], [], {}
    b_pos = b_mean = 0.0
    elig = 0
    for rows, base, el in per_symbol:
        ev = rows[rule["id"]][k]
        elig += el
        if not ev or not base[k]:
            continue
        m = s * sum(base[k]) / len(base[k])
        p = sum(1 for x in base[k] if s * x > 0) / len(base[k])
        b_mean += m * len(ev)
        b_pos += p * len(ev)
        runs.append(_run([e[2] for e in ev]))
        for _, blk, x, w, *_r in ev:
            mv.append(x)
            worst.append(w)
            q = blocks.setdefault(blk, [0.0, 0])
            q[0] += x - m
            q[1] += 1
    n = len(mv)
    if not n:
        return {"n": 0, "verdict": "few"}
    diff = sum(q[0] for q in blocks.values()) / n
    B = len(blocks)
    verdict = "few"
    if n >= MIN_N and B >= MIN_BLOCKS:
        se = (sum((q[0] - diff * q[1]) ** 2 for q in blocks.values()) * B / (B - 1)) ** 0.5 / n
        t = diff / se if se else 0.0
        verdict = "same" if abs(diff) < MIN_DIFF or abs(t) < T_CLEAR else "better" if diff > 0 else "worse"
    return {
        "n": n, "per_month": round(n / elig * 21, 2) if elig else None,
        "pos": round(100 * sum(1 for x in mv if x > 0) / n, 1), "base_pos": round(100 * b_pos / n, 1),
        "avg": round(sum(mv) / n, 2), "base_avg": round(b_mean / n, 2),
        "median": round(statistics.median(mv), 2), "worst_typ": None if (k == 1 and rule["group"] == "level") else round(statistics.median(worst), 2),
        "bad_run": int(statistics.median_high(runs)), "verdict": verdict,
    }


_LOCK = threading.Lock()
_STATE: dict = {"key": None}


def _cutoff():
    """Latest day whose bar is final (NSE file lands 19:30 IST, retry 21:30)."""
    ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    return (ist.date() if ist.hour >= 22 else ist.date() - timedelta(days=1)).isoformat()


def _load(sb, cutoff):
    by, last = {}, 0
    while True:
        rows = (sb.from_("spot_daily_bars").select("id,symbol,trade_date,open,high,low,close")
                .gt("id", last).order("id").limit(1000).execute().data or [])
        for r in rows:
            d = str(r["trade_date"])[:10]
            if d <= cutoff and r["symbol"] not in INDICES:
                by.setdefault(r["symbol"], []).append({"d": d, "o": float(r["open"]), "h": float(r["high"]),
                                                       "l": float(r["low"]), "c": float(r["close"])})
        if len(rows) < 1000:
            break
        last = rows[-1]["id"]
    for v in by.values():
        v.sort(key=lambda b: b["d"])
    return by


def build(by):
    days = sorted({b["d"] for v in by.values() for b in v})
    if not days:
        raise RuntimeError("no daily bars")
    idx = {d: i for i, d in enumerate(days)}
    recent = days[-5] if len(days) >= 5 else days[0]
    per = {}
    for sym, bars in sorted(by.items()):
        if bars[-1]["d"] < recent:
            continue  # no longer in F&O
        res = study_symbol(bars, idx)
        if res[2] > 0:
            per[sym] = (res, bars[0]["d"], len(bars))
        time.sleep(0.004)  # stay out of the way of other requests
    allp = [v[0] for v in per.values()]
    summary = {r["id"]: {str(k): summarise(r, k, allp) for k in HORIZONS} for r in RULES}
    return {"per": per, "all": summary, "from": days[0], "to": days[-1], "sessions": len(days),
            "full": sum(1 for v in per.values() if v[1] == days[0])}


def _get():
    key = _cutoff()
    if _STATE.get("key") == key:
        return _STATE["data"]
    with _LOCK:
        if _STATE.get("key") != key:
            from utils.db import get_supabase
            t = time.time()
            data = build(_load(get_supabase(), key))
            _STATE["data"], _STATE["key"] = data, key
            print(f"[method_study] built {len(data['per'])} stocks to {data['to']} in {time.time() - t:.1f}s")
    return _STATE["data"]


def get_method_study(symbol: str = "ALL"):
    d = _get()
    sym = (symbol or "ALL").strip().upper()
    out = {"symbol": sym, "rules": RULES, "horizons": list(HORIZONS), "symbols": list(d["per"]),
           "from": d["from"], "to": d["to"], "sessions": d["sessions"], "stocks": len(d["per"]), "full_history": d["full"]}
    if sym == "ALL":
        out["results"] = d["all"]
        return out
    hit = d["per"].get(sym)
    if not hit:
        return {"error": f"No study available for {sym}"}
    res, first, nb = hit
    out.update({"from": first, "sessions": nb,
                "results": {r["id"]: {str(k): summarise(r, k, [res]) for k in HORIZONS} for r in RULES},
                "events": {r["id"]: {str(k): [{"d": e[0], "m": round(e[2], 2), "from": round(e[4], 2), "to": round(e[5], 2), "end": e[6]} for e in res[0][r["id"]][k][-12:]][::-1]
                                     for k in HORIZONS} for r in RULES}})
    return out
