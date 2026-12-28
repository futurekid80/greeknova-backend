"""
services/option_stealth_buildup.py

"Option Strike Stealth Buildup" -- Oct 25 2026 feature idea, built Oct 27
2026 per Manish's go-ahead. Extends the existing FUT-level Stealth Buildup
concept (api/positional_intelligence.py: top-tier FUT OI growth + a small
price candle, i.e. quiet accumulation) DOWN to individual option strikes:
OI growing hard at a specific strike while that strike's OWN premium barely
moves -- the options-chain equivalent of "big size going on without moving
the tape."

Scope decisions locked with Manish on Oct 25 2026 (see memory notes):
  - Separate scanner from the FUT-level one, not merged -- this needs the
    ~5-min snapshot cadence to catch rapid intraday buildups; the FUT-level
    scanner runs on a slower (EOD-rolled) cadence that would miss them.
  - Scanner-first. No per-strike badge on /strike-history.
  - A "Confluence" flag (this symbol ALSO has a live FUT-level Stealth
    Buildup hit right now) is the actual noise-reducer -- restricted to
    ATM+-5 strikes only; beyond that Manish's call is "tail/hedging noise".
  - Built on top of the existing whole-universe 5-min snapshot machinery
    (services/oi_diff.py's fetch_latest_oi_diff, already used by
    services/custom_scanner.py) rather than new infra. The one missing
    piece custom_scanner.py didn't have was a "premium stayed quiet"
    condition type (it only ever filtered on OI change) -- that's the new
    logic here.
  - Manual-run only for now, same as Custom Scanner (no push alerting) --
    prove it live first.

Oct 27 2026 follow-up -- multiple time windows: Manish wants to use this
the same way he uses Positional Intelligence's Elite Setups -- an EOD/
since-open cumulative read at day end to plan next-day trades -- on top of
the original 5-min "instant pulse" window, plus an hourly window as a
middle ground for intraday monitoring. All three windows share the same
scan logic (services/oi_diff.py's new fetch_oi_diff_window, a generalized
sibling of fetch_latest_oi_diff with a configurable baseline) and the same
zone/Confluence machinery below -- only the baseline snapshot, the min-OI
floor, and the tier cutoffs change per window (see WINDOWS below).

IMPORTANT CALIBRATION CAVEAT: the hourly/EOD tier cutoffs were sanity-
checked against real Supabase data on Oct 27 2026 -- but Oct 27 2026 is
NIFTY's own monthly expiry day, which turned out to make that data useless
for calibration: next-month OI grows mechanically by several hundred to
several thousand percent all day as positions roll from the expiring
contract into the new month (confirmed via direct SQL -- e.g. a liquid
large-cap CE at 20k+ opening OI still closed the day up 600-1100%). That's
structural rollover volume, not a "stealth" signal, and it would swamp any
threshold picked from today's numbers. The cutoffs below are therefore a
genuine first-pass GUESS (same posture the original 5-min thresholds
started from), picked to be directionally sensible rather than fitted to
today's contaminated data -- flagged to Manish to tune once he's watched a
normal (non-expiry) session on each window, same as the 5-min tiers.
"""
from services.oi_diff import fetch_latest_oi_diff, fetch_oi_diff_window
from services.strike_zones import build_strike_index_map, strikes_away, in_zone, ZONE_OPTIONS

ADJ_MAX_RAW_RISE_PCT = 100.0  # adj view only: skip rows whose plain premium change is +100% or more
CONFLUENCE_MAX_STRIKES_AWAY = 5  # Manish's Oct 25 call: ATM+-5 only for Confluence

# (Oct 27 2026): a real-data sanity check (on NIFTY's own monthly expiry
# day -- so an unusually churny session) showed ~430 raw hits across the
# WHOLE F&O universe with no zone restriction at all, most of it deep-OTM
# strikes where OI is thin enough that small absolute changes register as
# huge %. Manish's own call: give this the SAME selectable ATM/+-1/+-2/
# +-5/+-10/All zone filter already used on Jungle/UOA/OI Profile/Alerts
# (services/strike_zones.py's ZONE_OPTIONS) instead of a hardcoded cap --
# default to "5" so it's quiet out of the box, same spirit as his "ATM+-5
# to avoid noise" ask.
DEFAULT_ZONE = "5"

DEFAULT_WINDOW = "5min"

# Per-window config: lookback_minutes (None = since today's market open,
# live-running), min_old_oi (floor before trusting a % change -- raised for
# the longer windows since the baseline has had more time to grow and
# illiquid-contract noise gets worse the further back the baseline goes),
# and tiers (min OI % growth over the window, max |premium % change| over
# the same window). See the module docstring's calibration caveat above --
# hourly/EOD numbers are an unvalidated first pass.
WINDOWS = {
    "5min": {
        "label": "5-min",
        "lookback_minutes": 5,
        "min_old_oi": 1000,
        "tiers": [
            ("ELITE",  25.0, 3.0),
            ("STRONG", 15.0, 5.0),
            ("WATCH",   8.0, 8.0),
        ],
    },
    "hourly": {
        "label": "Hourly",
        "lookback_minutes": 60,
        "min_old_oi": 3000,
        "tiers": [
            ("ELITE",  40.0, 6.0),
            ("STRONG", 25.0, 10.0),
            ("WATCH",  15.0, 15.0),
        ],
    },
    "eod": {
        "label": "EOD / vs prev close",
        "lookback_minutes": None,
        "min_old_oi": 10000,
        "tiers": [
            ("ELITE",  60.0, 10.0),
            ("STRONG", 40.0, 18.0),
            ("WATCH",  25.0, 28.0),
        ],
    },
}
TIER_LABELS = {"ELITE": "Elite", "STRONG": "Strong", "WATCH": "Watch"}


def _activity(opt_type: str, premium_pct: float):
    """Oct 31 2026: Writing vs Buying. OI up + premium down = sellers adding
    (WRITING); OI up + premium up = buyers adding (BUYING); within +-1% is
    NEUTRAL (genuinely quiet). A CE writing is bearish-leaning, a PE writing
    bullish-leaning -- the label says WHO is adding, the user reads direction."""
    side = "Call" if opt_type == "CE" else "Put"
    if premium_pct <= -1.0:   # Nov 2 2026: band widened from 0.5 -- a sub-1% move is noise, not a side
        return "WRITING", f"{side} Writing"
    if premium_pct >= 1.0:
        return "BUYING", f"{side} Buying"
    return "NEUTRAL", f"{side} Quiet"


def _classify(oi_pct: float, premium_pct: float, tiers):
    for tier, min_oi, max_prem in tiers:
        if oi_pct >= min_oi and abs(premium_pct) <= max_prem:
            return tier, TIER_LABELS[tier]
    return None, None


def _fut_stealth_symbols():
    """Symbols with a live FUT-level Stealth Buildup hit right now, for the
    Confluence flag. Best-effort -- if positional_intelligence is slow/down
    this scanner should still return strike-level results on their own."""
    try:
        from api.positional_intelligence import get_positional_intelligence
        pi = get_positional_intelligence(min_consec=0)
        return {row["symbol"] for row in (pi.get("stealth_buildup") or [])}
    except Exception as e:
        print(f"[OptionStealth] FUT-level confluence lookup failed: {e}")
        return set()


def run_option_stealth_scan(supabase, date: str = None, zone: str = DEFAULT_ZONE, window: str = DEFAULT_WINDOW, adj: bool = False, refresh_keys=None) -> dict:
    # Nov 11 2026: refresh_keys = set of tradingsymbols to RE-READ at the close even though they no longer meet a tier
    # (see refresh_frozen_at_close). Normal callers leave it None and nothing changes.
    cfg = WINDOWS.get(window) or WINDOWS[DEFAULT_WINDOW]

    if cfg["lookback_minutes"] == 5:
        # Keep using the original, already-live fetch for the default 5-min
        # window -- zero behavior change for existing callers/results.
        new_data, old_map, cmp_map, ts_new, ts_old, timestamps = fetch_latest_oi_diff(supabase, date)
    else:
        new_data, old_map, cmp_map, ts_new, ts_old, timestamps = fetch_oi_diff_window(
            supabase, date, lookback_minutes=cfg["lookback_minutes"]
        )

    if not new_data or ts_new is None:
        return {"error": "Need at least 2 snapshots", "hits": [], "total": 0}

    index_map = build_strike_index_map(new_data, cmp_map)
    fut_stealth_symbols = _fut_stealth_symbols()

    min_old_oi = cfg["min_old_oi"]
    tiers = cfg["tiers"]

    # Nov 2 2026: when the baseline snapshot is from a PREVIOUS session (EOD window, and the
    # first ticks of the day for the shorter windows) an OI jump with an unchanged premium is
    # not a buildup -- OI cannot change without trades, so it is the exchange's overnight OI
    # update against a stale baseline (seen on illiquid MCX strikes). Skip those.
    baseline_prior_session = False
    try:
        day_start_utc, _ = _ist_day_start_utc(ts_new)
        old_dt = datetime.fromisoformat(str(ts_old).replace("Z", "+00:00")) if ts_old else None
        baseline_prior_session = bool(old_dt and old_dt < day_start_utc)
    except Exception:
        baseline_prior_session = False

    # Nov 3 2026: EOD window -- use the exchange's OFFICIAL previous close as the premium baseline and
    # the underlying's previous close for an IV-based Writing/Buying read (see services/stealth_baseline.py).
    # Any failure silently falls back to the old snapshot baseline + premium-% rule.
    official_close: dict = {}
    prev_spot: dict = {}
    use_official = window == "eod" and baseline_prior_session
    if use_official:
        try:
            from services.stealth_baseline import get_prev_option_closes, get_prev_spots
            cand = []
            for row in new_data:
                if row.get("option_type") not in ("CE", "PE") or row.get("strike") is None or row["symbol"] not in index_map:
                    continue
                orow = old_map.get(f"{row['symbol']}_{row['tradingsymbol']}")
                if not orow or (orow.get("oi") or 0) < min_old_oi or (row.get("oi") or 0) <= (orow.get("oi") or 0):
                    continue
                if not in_zone(strikes_away(row["symbol"], row["strike"], index_map), zone):
                    continue
                cand.append((row["symbol"], row["tradingsymbol"]))
            day_key = (ts_new or "")[:10]
            official_close = get_prev_option_closes(day_key, cand)
            prev_spot = get_prev_spots(day_key, {c[0] for c in cand})
            print(f"[OptionStealth] eod baseline: {len(official_close)}/{len(cand)} official closes, {len(prev_spot)} prev spots")
        except Exception as e:
            print(f"[OptionStealth] official baseline unavailable, using snapshots: {e}")

    # Nov 7 2026: chain totals (all strikes of the same stock / expiry / side at the baseline snapshot), so each
    # hit can say how much of the WHOLE chain's open interest it added -- a % on a tiny base is not positioning.
    chain_old_oi: dict = {}
    for _r in old_map.values():
        if _r.get("option_type") in ("CE", "PE"):
            _k = (_r.get("symbol"), str(_r.get("expiry"))[:10], _r.get("option_type"))
            chain_old_oi[_k] = chain_old_oi.get(_k, 0) + (_r.get("oi") or 0)

    # Nov 9 2026: SHADOW v2 label (stored next to the live label, not shown to members). EOD window only.
    fwd_new: dict = {}
    fwd_old: dict = {}
    if window == "eod":
        try:
            from services.stealth_baseline import forward_map
            fwd_new = forward_map(new_data, cmp_map, ts_new)
            fwd_old = forward_map(list(old_map.values()), (prev_spot or cmp_map), ts_old) if ts_old else {}
        except Exception as e:
            print(f"[OptionStealth] v2 forwards failed: {e}")

    try:
        from utils.new_listing import young_symbols
        _young = young_symbols(supabase)  # Nov 30 2026: newly listed F&O stocks are still ramping up, so left out
    except Exception:
        _young = frozenset()

    hits = []
    for row in new_data:
        opt_type = row.get("option_type")
        if opt_type not in ("CE", "PE"):
            continue
        symbol = row["symbol"]
        strike = row.get("strike")
        if strike is None or symbol not in index_map or symbol in _young:
            continue
        if refresh_keys is not None and row.get("tradingsymbol") not in refresh_keys:
            continue

        sa = strikes_away(symbol, strike, index_map)
        if not in_zone(sa, zone):
            continue
        key = f"{symbol}_{row['tradingsymbol']}"
        old_row = old_map.get(key)
        if not old_row:
            continue

        old_oi = old_row.get("oi") or 0
        new_oi = row.get("oi") or 0
        if old_oi < min_old_oi:
            continue
        oi_pct = (new_oi - old_oi) / old_oi * 100
        if oi_pct <= 0:
            continue  # BUILD only -- an unwind isn't a "buildup" by definition

        old_premium = old_row.get("last_price") or 0
        snap_old_premium = old_premium
        oc = official_close.get(row.get("tradingsymbol"))
        if oc and oc > 0:
            old_premium = oc
        new_premium = row.get("last_price") or 0
        if old_premium <= 0:
            continue
        premium_pct = (new_premium - old_premium) / old_premium * 100
        if baseline_prior_session and new_premium == snap_old_premium:
            continue  # no trade since the previous session -> stale-baseline artifact

        # Nov 5 2026 (preview, adj=True only): judge 'quiet premium' after removing the market's own move.
        premium_pct_raw = premium_pct
        # Nov 7 2026 (adj=True only): a premium that more than doubled is never 'quiet', however much of it
        # the market's own move explains (ICICIBANK 1590 CE: Rs 3.25 -> 19.75 read as quiet). Plain view is unaffected.
        if adj and premium_pct_raw >= ADJ_MAX_RAW_RISE_PCT:
            continue
        if adj and use_official and prev_spot.get(symbol) and cmp_map.get(symbol) and oc and oc > 0:
            try:
                from services.stealth_baseline import adj_premium_pct
                a = adj_premium_pct(opt_type, strike, row.get("expiry"), prev_spot[symbol], old_premium, ts_old,
                                    float(cmp_map[symbol]), new_premium, ts_new)
                if a is not None:
                    premium_pct = a
            except Exception as e:
                print(f"[OptionStealth] adj premium failed for {row.get('tradingsymbol')}: {e}")

        tier, tier_label = _classify(oi_pct, premium_pct, tiers)
        if not tier and refresh_keys is None:
            continue

        activity, activity_label = _activity(opt_type, premium_pct)
        activity_basis = "premium"
        if use_official and prev_spot.get(symbol) and cmp_map.get(symbol):
            try:
                from services.stealth_baseline import iv_change, activity_from_iv
                ivs = iv_change(opt_type, strike, row.get("expiry"), prev_spot[symbol], old_premium, ts_old,
                                float(cmp_map[symbol]), new_premium, ts_new)
                if ivs:
                    activity, activity_label = activity_from_iv(opt_type, ivs[0], ivs[1])
                    activity_basis = "iv"
            except Exception as e:
                print(f"[OptionStealth] IV label failed for {row.get('tradingsymbol')}: {e}")
        activity_v2_key = None
        iv_rel_v2 = None
        if window == "eod" and fwd_new and fwd_old:
            try:
                from services.stealth_baseline import iv_change_fwd, activity_v2 as _act_v2
                _exp = str(row.get("expiry"))[:10]
                _fn, _fo = fwd_new.get((symbol, _exp)), fwd_old.get((symbol, _exp))
                if _fn and _fo and snap_old_premium and snap_old_premium > 0 and new_premium > 0:
                    _ivs = iv_change_fwd(opt_type, strike, _exp, _fo, snap_old_premium, ts_old, _fn, new_premium, ts_new)
                    if _ivs:
                        activity_v2_key, iv_rel_v2 = _act_v2(_ivs[0], _ivs[1], premium_pct)
                        iv_rel_v2 = round(iv_rel_v2 * 100, 2)
            except Exception as e:
                print(f"[OptionStealth] v2 label failed for {row.get('tradingsymbol')}: {e}")
        hits.append({
            "activity_v2": activity_v2_key,
            "iv_rel_v2": iv_rel_v2,
            "activity_basis": activity_basis,
            "baseline_src": "official" if (oc and oc > 0) else "snapshot",
            "symbol": symbol,
            "tradingsymbol": row.get("tradingsymbol"),
            "activity": activity,
            "activity_label": activity_label,
            "is_confluence": (
                symbol in fut_stealth_symbols
                and sa is not None
                and abs(sa) <= CONFLUENCE_MAX_STRIKES_AWAY
            ),
            "strike": strike,
            "expiry": row.get("expiry"),  # YYYY-MM-DD -- lets Manish tell weekly vs monthly apart at a glance
            "option_type": opt_type,
            "strikes_away": sa,
            "cmp": cmp_map.get(symbol),
            "atm_strike": index_map[symbol]["atm_strike"],
            "tier": tier,
            "tier_label": tier_label,
            "oi_pct": round(oi_pct, 2),
            "old_oi": old_oi,
            "new_oi": new_oi,
            "premium_pct": round(premium_pct, 2),
            "premium_pct_raw": round(premium_pct_raw, 2),
            "old_premium": old_premium,
            "new_premium": new_premium,
            "money_added": round(max(new_oi - old_oi, 0) * new_premium),   # Rs of premium put in (OI added x premium)
            "chain_share_added": (round((new_oi - old_oi) / chain_old_oi[(symbol, str(row.get("expiry"))[:10], opt_type)] * 100, 2)
                                  if chain_old_oi.get((symbol, str(row.get("expiry"))[:10], opt_type)) else None),
        })

    # Nov 2 2026 (2nd pass): premium can move later in the day even when the OI jump was
    # already there at the open (MCX 3350 PE: OI 10,800 -> 56,025 between Friday's last reading
    # and today's first, then flat). Against a prior-session baseline, keep a hit only if at
    # least 40% of the claimed OI addition happened TODAY (new_oi - today's first-snapshot OI).
    dropped_stale_open = 0
    if baseline_prior_session and hits and refresh_keys is None:
        try:
            open_oi = _first_snapshot_oi(supabase, sorted({h["tradingsymbol"] for h in hits}), day_start_utc.isoformat(), ts_new)
            kept = []
            for h in hits:
                o = open_oi.get(h["tradingsymbol"])
                total_add = h["new_oi"] - h["old_oi"]
                if o is not None and total_add > 0 and (h["new_oi"] - o) < 0.4 * total_add:
                    dropped_stale_open += 1
                    continue
                kept.append(h)
            hits = kept
        except Exception as e:
            print(f"[OptionStealth] open-OI check failed (hits kept): {e}")

    # Nov 2 2026: size floor for the EOD window. A big % on a tiny base (LICHSGFIN 475 CE:
    # +7,000 OI, about Rs 2 lakh of premium) is noise. Money put in = OI added x premium.
    dropped_small = 0
    if window == "eod" and refresh_keys is None:
        big = [h for h in hits if (h["new_oi"] - h["old_oi"]) * h["new_premium"] >= MIN_PREMIUM_VALUE_EOD]
        dropped_small = len(hits) - len(big)
        hits = big

    tier_rank = {"ELITE": 0, "STRONG": 1, "WATCH": 2}
    hits.sort(key=lambda h: (not h["is_confluence"], tier_rank.get(h["tier"], 3), -h["oi_pct"]))

    return {
        "dropped_small": dropped_small,
        "dropped_stale_open": dropped_stale_open,
        "date": (date or (ts_new[:10] if ts_new else None)),
        "ts_new": ts_new,
        "ts_old": ts_old,
        "zone": zone,
        "window": window,
        "window_label": cfg["label"],
        "tiers": tiers,  # so the frontend can render the correct legend numbers per window without hardcoding them
        "total": len(hits),
        "confluence_count": sum(1 for h in hits if h["is_confluence"]),
        "hits": hits,
    }



# ---------------------------------------------------------------------------
# Oct 31 2026: persistence (mirrors the Wolves fresh-events pattern)
# ---------------------------------------------------------------------------
# A background job calls run_persist_tick() every 5 min in market hours. It
# runs all three windows and upserts every hit into option_stealth_events
# (one row per day+window+contract) tracking first_seen / last_seen /
# times_seen, so a strike that qualifies briefly is no longer lost when
# nobody has the page open. Freshness (Fresh Now / Still Active / Seen
# Earlier Today) is computed at READ time from last_seen, because a hit that
# stops qualifying simply stops being updated.
from datetime import datetime, timezone, timedelta

MIN_PREMIUM_VALUE_EOD = 500000   # Rs 5 lakh: OI added x premium, EOD window only
# Nov 7 2026: chain_share_added for SAVED rows without a database column -- the persist tick remembers each
# hit's value in memory and get_saved_events attaches it. Lost on a restart until the next 5-min tick.
_CHAIN_SHARE: dict = {}
PERSIST_ZONE = "5"          # same default the page shows; keeps volume sane
FRESH_WINDOW_MIN = 7        # last_seen within this => still on the current tick
TIER_RANK = {"ELITE": 0, "STRONG": 1, "WATCH": 2}


def _parse_ts(ts: str):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None


def persist_scan_result(supabase, window: str, result: dict) -> int:
    """Upsert one window's scan hits. Returns number of rows written."""
    hits = result.get("hits") or []
    ts_new = result.get("ts_new")
    if not hits or not ts_new:
        return 0
    scan_date = ts_new[:10]
    seen_dt = _parse_ts(ts_new)
    # Nov 4 2026: never persist a snapshot from an earlier day (the first tick
    # of a new session can still see yesterday's last snapshot and would
    # re-scan it with today's baseline, polluting yesterday's history).
    try:
        if seen_dt is not None:
            snap_ist = (seen_dt + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
            today_ist_s = (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
            if snap_ist != today_ist_s:
                return 0
    except Exception:
        pass

    existing_rows = supabase.from_("option_stealth_events").select(
        "event_key, first_seen, last_seen, times_seen, best_tier, peak_oi_pct, activity, activity_since"
    ).eq("scan_date", scan_date).eq("window", window).execute().data or []
    existing = {r["event_key"]: r for r in existing_rows}

    rows = []
    for h in hits:
        if not h.get("tradingsymbol"):
            continue
        key = f"{scan_date}|{window}|{h['tradingsymbol']}"
        if h.get("chain_share_added") is not None:
            _CHAIN_SHARE[key] = h["chain_share_added"]
        prev = existing.get(key)
        if prev:
            prev_last = _parse_ts(prev["last_seen"])
            if prev_last and seen_dt <= prev_last:
                continue  # same snapshot already counted (manual re-run etc.)
            first_seen = prev["first_seen"]
            times_seen = int(prev.get("times_seen") or 1) + 1
            best_tier = h["tier"] if TIER_RANK[h["tier"]] < TIER_RANK.get(prev.get("best_tier") or "WATCH", 2) else prev.get("best_tier")
            peak_oi = max(float(prev.get("peak_oi_pct") or 0), h["oi_pct"])
            # Dec 8 2026: when the Activity label (Writing / Buying / Quiet) last changed. Unchanged label keeps its
            # time; rows saved before this column existed fall back to first_seen (best available).
            if prev.get("activity") == h.get("activity"):
                activity_since = prev.get("activity_since") or first_seen
            else:
                activity_since = ts_new
        else:
            first_seen = ts_new
            times_seen = 1
            best_tier = h["tier"]
            peak_oi = h["oi_pct"]
            activity_since = ts_new
        rows.append({
            "event_key": key, "scan_date": scan_date, "window": window,
            "symbol": h["symbol"], "tradingsymbol": h["tradingsymbol"],
            "strike": h["strike"], "expiry": h.get("expiry"), "option_type": h["option_type"],
            "strikes_away": h.get("strikes_away"), "atm_strike": h.get("atm_strike"), "cmp": h.get("cmp"),
            "tier": h["tier"], "best_tier": best_tier,
            "activity": h.get("activity"), "activity_label": h.get("activity_label"),
            "oi_pct": h["oi_pct"], "peak_oi_pct": peak_oi,
            "old_oi": h["old_oi"], "new_oi": h["new_oi"],
            "premium_pct": h["premium_pct"], "old_premium": h["old_premium"], "new_premium": h["new_premium"],
            "is_confluence": bool(h.get("is_confluence")),
            "activity_v2": h.get("activity_v2"), "iv_rel_v2": h.get("iv_rel_v2"),
            "first_seen": first_seen, "last_seen": ts_new, "times_seen": times_seen,
            "activity_since": activity_since,
        })
        # Nov 9 2026: keep each strike's share of its chain in the database too, so a server restart does not
        # change the Buyer's shortlist (it used to live only in memory). Left out when unknown so it never wipes a saved value.
        if h.get("chain_share_added") is not None:
            rows[-1]["chain_share_added"] = h["chain_share_added"]
    if rows:
        supabase.from_("option_stealth_events").upsert(rows, on_conflict="event_key").execute()
    return len(rows)


def attach_since(supabase, window: str, result: dict) -> dict:
    """Dec 9 2026: give the LIVE view the same "Since" time the saved view has. Each live hit that already has a
    saved row gets first_seen / activity_since from it (read-only, one small query per window per scan). Hits with no
    saved row are left alone, so the page shows no time line for them rather than a wrong one. Never raises."""
    try:
        hits = (result or {}).get("hits") or []
        ts_new = (result or {}).get("ts_new")
        if not hits or not ts_new:
            return result
        scan_date = ts_new[:10]
        rows = supabase.from_("option_stealth_events").select("event_key, first_seen, activity, activity_since") \
            .eq("scan_date", scan_date).eq("window", window).limit(5000).execute().data or []
        by_key = {r["event_key"]: r for r in rows}
        for h in hits:
            prev = by_key.get(f"{scan_date}|{window}|{h.get('tradingsymbol')}")
            if not prev:
                continue
            h["first_seen"] = prev.get("first_seen")
            if prev.get("activity") == h.get("activity"):
                h["activity_since"] = prev.get("activity_since") or prev.get("first_seen")
            else:
                h["activity_since"] = ts_new
    except Exception as e:
        print(f"[OptionStealth] attach_since skipped: {e}")
    return result


def filter_result_zone(result: dict, zone) -> dict:
    """Nov 19 2026: cut a zone="all" scan result down to one strike zone. The zone is only a filter on each
    hit's strikes_away (the scan applies the very same in_zone test per hit), so a zone="all" result filtered
    here is identical to scanning that zone directly -- without paying for another full scan."""
    if not isinstance(result, dict) or result.get("error") or not zone or zone == "all":
        return result
    hits = [h for h in (result.get("hits") or []) if in_zone(h.get("strikes_away"), zone)]
    out = dict(result)
    out["hits"] = hits
    out["total"] = len(hits)
    out["confluence_count"] = sum(1 for h in hits if h.get("is_confluence"))
    out["zone"] = zone
    return out


def run_persist_tick(supabase, on_full=None) -> dict:
    """Run all three windows once and persist hits. Safe to call repeatedly.

    Nov 19 2026: each window is scanned ONCE for the whole market (zone "all"); the saved rows are that result
    cut to PERSIST_ZONE (same rows as before) and the full result is handed to on_full(window, result) so the
    page can answer any zone from it instantly instead of starting its own 1-2 minute scan. If anything in the
    new path fails, the window falls back to the old single-zone scan."""
    import time as _time
    out = {}
    for window in WINDOWS:
        t0 = _time.time()
        try:
            try:
                full = run_option_stealth_scan(supabase, None, "all", window)
                res = filter_result_zone(full, PERSIST_ZONE)
                if on_full and not full.get("error"):
                    try:
                        on_full(window, full)
                    except Exception as e:
                        print(f"[OptionStealth] on_full hook failed for {window}: {e}")
            except Exception as e:
                print(f"[OptionStealth] full-market scan failed for {window}, using saved zone only: {e}")
                res = run_option_stealth_scan(supabase, None, PERSIST_ZONE, window)
            out[window] = persist_scan_result(supabase, window, res) if not res.get("error") else res["error"]
        except Exception as e:
            print(f"[OptionStealth] persist tick failed for {window}: {e}")
            out[window] = f"error: {e}"
        print(f"[OptionStealth] {window} scan+persist took {_time.time() - t0:.1f}s")
    return out


def refresh_frozen_at_close(supabase) -> dict:
    """Nov 11 2026: a saved EOD row freezes at the last scan where its strike still met a tier, so by the close its
    premium move and Buying/Writing label can be hours old (ICICIBANK 1650 PE: 'Put Writing' as of 11:25). After the
    final snapshot, re-read every such row against the closing data -- same prev-close comparison the page promises --
    and update its premium, OI and labels. Tier, first_seen and last_seen are left alone; close_refreshed_at marks it."""
    now_ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    today = now_ist.strftime("%Y-%m-%d")
    try:
        from utils.market_calendar import is_trading_day
        if not is_trading_day(now_ist.date()):
            return {"skipped": "not a trading day"}
    except Exception:
        pass
    rows = supabase.from_("option_stealth_events").select("event_key,tradingsymbol,last_seen,close_refreshed_at") \
        .eq("scan_date", today).eq("window", "eod").limit(5000).execute().data or []
    if not rows:
        return {"rows": 0}
    res = run_option_stealth_scan(supabase, None, PERSIST_ZONE, "eod", refresh_keys={r["tradingsymbol"] for r in rows if r.get("tradingsymbol")})
    ts_new = res.get("ts_new")
    if res.get("error") or not ts_new:
        return {"error": res.get("error") or "no snapshot"}
    snap_ist = _parse_ts(ts_new) + timedelta(hours=5, minutes=30)
    if snap_ist.strftime("%Y-%m-%d") != today or (snap_ist.hour, snap_ist.minute) < (15, 25):
        return {"skipped": f"latest snapshot {snap_ist.strftime('%H:%M')} is not the close"}
    by_sym = {h["tradingsymbol"]: h for h in (res.get("hits") or [])}
    done = unchanged = missing = 0
    for r in rows:
        h = by_sym.get(r["tradingsymbol"])
        if not h:
            missing += 1   # OI no longer above yesterday's, or no trade: left exactly as it was
            continue
        last = _parse_ts(r["last_seen"])
        if last and (_parse_ts(ts_new) - last) <= timedelta(minutes=FRESH_WINDOW_MIN):
            unchanged += 1   # already read at the close
            continue
        upd = {
            "cmp": h.get("cmp"), "activity": h.get("activity"), "activity_label": h.get("activity_label"),
            "activity_v2": h.get("activity_v2"), "iv_rel_v2": h.get("iv_rel_v2"),
            "oi_pct": h["oi_pct"], "new_oi": h["new_oi"],
            "premium_pct": h["premium_pct"], "old_premium": h["old_premium"], "new_premium": h["new_premium"],
            "close_refreshed_at": ts_new,
        }
        supabase.from_("option_stealth_events").update(upd).eq("event_key", r["event_key"]).execute()
        done += 1
    out = {"rows": len(rows), "refreshed": done, "already_at_close": unchanged, "left_as_is": missing, "snapshot": ts_new}
    print(f"[OptionStealth] close refresh: {out}")
    return out


def get_saved_events(supabase, date: str = None, window: str = DEFAULT_WINDOW, zone: str = DEFAULT_ZONE) -> dict:
    """Read saved hits for a day (falls back to the latest day that has any),
    with freshness computed from last_seen."""
    window = window if window in WINDOWS else DEFAULT_WINDOW
    q_date = date
    if not q_date:
        latest = supabase.from_("option_stealth_events").select("scan_date").order("scan_date", desc=True).limit(1).execute().data
        q_date = latest[0]["scan_date"] if latest else None
    if not q_date:
        return {"date": None, "window": window, "total": 0, "events": []}

    rows = supabase.from_("option_stealth_events").select("*").eq("scan_date", q_date).eq("window", window)\
        .order("last_seen", desc=True).limit(10000).execute().data or []

    all_rows = supabase.from_("option_stealth_events").select("last_seen").eq("scan_date", q_date)\
        .order("last_seen", desc=True).limit(1).execute().data
    ref = _parse_ts(all_rows[0]["last_seen"]) if all_rows else None
    now = datetime.now(timezone.utc)
    if ref and q_date == now.strftime("%Y-%m-%d") and (now - ref) < timedelta(minutes=FRESH_WINDOW_MIN * 2):
        ref = max(ref, now - timedelta(minutes=1))  # live: measure against the current tick

    try:
        from utils.new_listing import young_symbols
        _young = young_symbols(supabase)
    except Exception:
        _young = frozenset()
    events = []
    for r in rows:
        if r.get("symbol") in _young:
            continue
        sa = r.get("strikes_away")
        if sa is not None and not in_zone(sa, zone):
            continue
        last = _parse_ts(r["last_seen"])
        age_min = (ref - last).total_seconds() / 60 if ref and last else 9999
        if age_min <= FRESH_WINDOW_MIN:
            r["freshness"] = "Fresh Now" if (r.get("times_seen") or 1) <= 1 else "Still Active"
        else:
            r["freshness"] = "Seen Earlier Today"
        r["chain_share_added"] = _CHAIN_SHARE.get(r.get("event_key"), r.get("chain_share_added"))
        events.append(r)
    events.sort(key=lambda e: ({"Fresh Now": 0, "Still Active": 1, "Seen Earlier Today": 2}[e["freshness"]],
                               TIER_RANK.get(e["best_tier"], 3), -float(e["oi_pct"] or 0)))
    return {"date": q_date, "window": window, "window_label": WINDOWS[window]["label"],
            "zone": zone, "total": len(events), "events": events}


def restamp_confluence(supabase, scan_date: str = None) -> dict:
    """Nov 28 2026: the Confluence flag on a saved hit is stamped from the LIVE futures list while the market is
    open. The nightly job then replaces the live futures OI with NSE's final figures, and a stock can drop off
    (or join) the futures Stealth list -- LODHA on 27 Nov: stamped all day, final data showed Long Unwinding.
    Run after the final-OI job (with the positional cache already cleared): re-read the futures list from the
    final data and make every saved hit of that day agree with it. Only the is_confluence flag changes."""
    day = scan_date
    if not day:
        latest = supabase.from_("option_stealth_events").select("scan_date").order("scan_date", desc=True).limit(1).execute().data
        day = latest[0]["scan_date"] if latest else None
    if not day:
        return {"date": None, "changed": 0}
    # Read the list directly (not via _fut_stealth_symbols, which turns a failure into an empty set): an unreadable
    # list must never be mistaken for "no stock qualifies", or every flag would be switched off.
    try:
        from api.positional_intelligence import get_positional_intelligence
        pi = get_positional_intelligence(min_consec=0)
    except Exception as e:
        return {"date": day, "changed": 0, "skipped": f"futures list unavailable: {e}"}
    if not isinstance(pi, dict) or pi.get("error") or not isinstance(pi.get("stealth_buildup"), list):
        return {"date": day, "changed": 0, "skipped": "futures list unavailable"}
    syms = {row["symbol"] for row in pi["stealth_buildup"]}
    rows, start = [], 0
    while True:
        chunk = supabase.from_("option_stealth_events").select("id,symbol,strikes_away,is_confluence")\
            .eq("scan_date", day).range(start, start + 999).execute().data or []
        rows.extend(chunk)
        if len(chunk) < 1000:
            break
        start += 1000
    to_true, to_false = [], []
    for r in rows:
        sa = r.get("strikes_away")
        want = bool(r["symbol"] in syms and sa is not None and abs(sa) <= CONFLUENCE_MAX_STRIKES_AWAY)
        if want != bool(r.get("is_confluence")):
            (to_true if want else to_false).append(r["id"])
    for ids, val in ((to_true, True), (to_false, False)):
        for i in range(0, len(ids), 100):
            supabase.from_("option_stealth_events").update({"is_confluence": val}).in_("id", ids[i:i + 100]).execute()
    res = {"date": day, "rows": len(rows), "set_true": len(to_true), "set_false": len(to_false), "futures_list": len(syms)}
    print(f"[OptionStealth] confluence re-stamped: {res}")
    return res


# ---------------------------------------------------------------------------
# Oct 31 2026: intraday context for EOD-window hits (INDHOTEL 860 CE case)
# ---------------------------------------------------------------------------
# The EOD label compares only prev-close vs now, so a premium that swings and
# returns (INDHOTEL 860 CE: 5.50 -> 8.20 -> 5.45 -> 5.50) reads "Quiet" even
# though most of the OI was added in the last hour while premium fell (writing).
# This adds, per hit: the day's premium range, how much of the build came in
# the last hour, and what the LAST HOUR on its own looks like -- plus a
# conflict flag when the two readings disagree. EOD window only (the extra
# per-contract history query is heavier), cached per capture cycle.
_INTRADAY_CACHE: dict = {}   # ts_new -> {tradingsymbol: stats}
LAST_HOUR_MIN = 60
CONFLICT_MIN_SHARE = 30.0    # last hour must hold >=30% of the day's OI build to matter


def _ist_day_start_utc(ts_new: str):
    dt = datetime.fromisoformat(ts_new.replace("Z", "+00:00"))
    ist = dt + timedelta(hours=5, minutes=30)
    start_ist = ist.replace(hour=0, minute=0, second=0, microsecond=0)
    return (start_ist - timedelta(hours=5, minutes=30)).astimezone(timezone.utc), dt



def _first_snapshot_oi(supabase, symbols: list, day_start_iso: str, end_iso: str) -> dict:
    """OI of each symbol at the first snapshot of today's session (empty dict if none)."""
    first = supabase.from_("oi_snapshots").select("timestamp").gte("timestamp", day_start_iso) \
        .lte("timestamp", end_iso).order("timestamp").limit(1).execute().data or []
    if not first:
        return {}
    t0 = _parse_ts(first[0]["timestamp"])
    t1 = (t0 + timedelta(minutes=3)).isoformat()
    out: dict = {}
    for i in range(0, len(symbols), 60):
        rows = supabase.from_("oi_snapshots").select("tradingsymbol,timestamp,oi") \
            .in_("tradingsymbol", symbols[i:i + 60]).gte("timestamp", t0.isoformat()).lte("timestamp", t1) \
            .order("timestamp").execute().data or []
        for r in rows:
            out.setdefault(r["tradingsymbol"], r.get("oi"))
    return out

def _fetch_history(supabase, symbols: list, start_iso: str, end_iso: str) -> dict:
    from concurrent.futures import ThreadPoolExecutor
    out: dict = {}

    def _one(chunk):
        rows, offset = [], 0
        while offset < 20000:
            batch = supabase.from_("oi_snapshots").select("tradingsymbol,timestamp,oi,last_price") \
                .in_("tradingsymbol", chunk).gte("timestamp", start_iso).lte("timestamp", end_iso) \
                .order("timestamp").range(offset, offset + 999).execute().data or []
            rows.extend(batch)
            if len(batch) < 1000:
                break
            offset += 1000
        return rows

    chunks = [symbols[i:i + 40] for i in range(0, len(symbols), 40)]
    with ThreadPoolExecutor(max_workers=6) as ex:
        for rows in ex.map(lambda c: _safe(_one, c), chunks):
            for r in rows or []:
                out.setdefault(r["tradingsymbol"], []).append(r)
    return out


def _safe(fn, arg):
    try:
        return fn(arg)
    except Exception as e:
        print(f"[OptionStealth] intraday chunk failed: {e}")
        return []


def enrich_intraday(supabase, result: dict) -> dict:
    """Adds prem_low/prem_high/prem_range_pct, hr_* fields and activity_conflict
    to each hit in an EOD scan result. Best-effort: on any failure the plain
    result is returned unchanged."""
    try:
        hits = result.get("hits") or []
        ts_new = result.get("ts_new")
        if not hits or not ts_new:
            return result
        cached = _INTRADAY_CACHE.get(ts_new)
        if cached is None:
            day_start, dt_new = _ist_day_start_utc(ts_new)
            syms = sorted({h["tradingsymbol"] for h in hits if h.get("tradingsymbol")})
            cached = {"hist": _fetch_history(supabase, syms, day_start.isoformat(), ts_new)}
            _INTRADAY_CACHE.clear()          # keep only the latest cycle
            _INTRADAY_CACHE[ts_new] = cached
        hist = cached["hist"]
        dt_new = datetime.fromisoformat(ts_new.replace("Z", "+00:00"))
        hr_cut = dt_new - timedelta(minutes=LAST_HOUR_MIN)

        for h in hits:
            series = hist.get(h.get("tradingsymbol")) or []
            if len(series) < 3:
                continue
            prices = [float(r["last_price"]) for r in series if r.get("last_price")]
            if prices:
                h["prem_low"], h["prem_high"] = min(prices), max(prices)
                if h["prem_low"] == h["prem_high"]:
                    h["_no_trades"] = True      # premium never moved all day
                base = h.get("old_premium") or 0
                if base > 0:
                    h["prem_range_pct"] = round((h["prem_high"] - h["prem_low"]) / base * 100, 1)
            h.update(_build_window(series, h["option_type"], h["new_oi"] - h["old_oi"]))
            ref = None
            for r in series:
                ts = datetime.fromisoformat(r["timestamp"].replace("Z", "+00:00"))
                if ts <= hr_cut:
                    ref = r
                else:
                    break
            if ref is None or not ref.get("oi") or not ref.get("last_price"):
                continue
            hr_old_oi, hr_old_prem = ref["oi"], float(ref["last_price"])
            hr_added = h["new_oi"] - hr_old_oi
            day_added = h["new_oi"] - h["old_oi"]
            h["hr_oi_added"] = hr_added
            h["hr_oi_pct"] = round(hr_added / hr_old_oi * 100, 1) if hr_old_oi else None
            if hr_old_prem > 0:
                h["hr_prem_pct"] = round((h["new_premium"] - hr_old_prem) / hr_old_prem * 100, 2)
            if day_added > 0:
                h["hr_share_pct"] = round(max(hr_added, 0) / day_added * 100)
            if hr_added > 0 and h.get("hr_prem_pct") is not None:
                act, label = _activity(h["option_type"], h["hr_prem_pct"])
                h["hr_activity"], h["hr_activity_label"] = act, label
                h["activity_conflict"] = bool(
                    act != h.get("activity") and (h.get("hr_share_pct") or 0) >= CONFLICT_MIN_SHARE
                )
        kept = [h for h in hits if not h.pop("_no_trades", False)]
        if len(kept) != len(hits):
            result["hits"] = kept
            result["total"] = len(kept)
            result["confluence_count"] = sum(1 for h in kept if h.get("is_confluence"))
            result["dropped_no_trades"] = len(hits) - len(kept)
        return result
    except Exception as e:
        print(f"[OptionStealth] enrich_intraday failed: {e}")
        return result


def _build_window(series: list, option_type: str, day_added: float) -> dict:
    """Nov 7 2026: "while it was being built" -- the tightest stretch (up to 45 min) holding the biggest OI gain,
    and what the premium did DURING it (not versus yesterday's close). Words are chosen in the dashboard."""
    out: dict = {}
    try:
        pts = [(_parse_ts(r["timestamp"]), r.get("oi"), r.get("last_price")) for r in series if r.get("oi") and r.get("last_price")]
        if len(pts) < 3 or day_added <= 0:
            return out
        best = None
        j = 0
        for i in range(len(pts)):
            j = max(j, i)
            while j + 1 < len(pts) and (pts[j + 1][0] - pts[i][0]).total_seconds() <= 45 * 60:
                j += 1
            gain = pts[j][1] - pts[i][1]
            if best is None or gain > best[0]:
                best = (gain, i, j)
        if best and best[0] > 0:
            gain, i, j = best
            share = min(100, round(gain / day_added * 100))
            p0, p1 = float(pts[i][2]), float(pts[j][2])
            out["bw_share_pct"] = share
            out["bw_start"], out["bw_end"] = pts[i][0].isoformat(), pts[j][0].isoformat()
            if p0 > 0:
                out["bw_prem_pct"] = round((p1 - p0) / p0 * 100, 2)
                act, label = _activity(option_type, out["bw_prem_pct"])
                out["bw_activity"], out["bw_activity_label"] = act, label
            out["bw_spread"] = share < 35   # no single stretch carried the build
    except Exception as ex:
        print(f"[OptionStealth] build-window failed: {ex}")
    return out


def intraday_for_events(supabase, date: str, tradingsymbols: list) -> dict:
    """Nov 7 2026: day range + last-hour read for a SMALL set of saved EOD hits (the Buyer's shortlist),
    computed at read time from the day's snapshots -- no database column needed. Returns
    {tradingsymbol: {prem_low, prem_high, prem_range_pct, hr_oi_added, hr_oi_pct, hr_prem_pct, hr_share_pct,
    hr_activity, hr_activity_label, activity_conflict}}. Best-effort: anything it cannot work out is omitted."""
    try:
        syms = sorted({t for t in (tradingsymbols or []) if t})[:60]
        if not syms or not date:
            return {}
        ev = supabase.from_("option_stealth_events").select(
            "tradingsymbol,option_type,old_oi,new_oi,old_premium,new_premium,activity,last_seen"
        ).eq("scan_date", date).eq("window", "eod").in_("tradingsymbol", syms).execute().data or []
        if not ev:
            return {}
        last = supabase.from_("option_stealth_events").select("last_seen").eq("scan_date", date) \
            .order("last_seen", desc=True).limit(1).execute().data
        if not last:
            return {}
        ts_end = last[0]["last_seen"]
        day_start, dt_end = _ist_day_start_utc(ts_end)
        hist = _fetch_history(supabase, [e["tradingsymbol"] for e in ev], day_start.isoformat(), ts_end)
        out = {}
        for e in ev:
            row_end = _parse_ts(e["last_seen"]) if e.get("last_seen") else dt_end
            series = [r for r in (hist.get(e["tradingsymbol"]) or []) if _parse_ts(r["timestamp"]) <= row_end]
            if len(series) < 3:
                continue
            hr_cut = row_end - timedelta(minutes=LAST_HOUR_MIN)   # measured to when THIS row was last seen
            res = {}
            prices = [float(r["last_price"]) for r in series if r.get("last_price")]
            if prices:
                res["prem_low"], res["prem_high"] = min(prices), max(prices)
                base = float(e.get("old_premium") or 0)
                if base > 0:
                    res["prem_range_pct"] = round((res["prem_high"] - res["prem_low"]) / base * 100, 1)
            ref = None
            for r in series:
                if _parse_ts(r["timestamp"]) <= hr_cut:
                    ref = r
                else:
                    break
            if ref and ref.get("oi") and ref.get("last_price"):
                new_oi = e.get("new_oi") or 0
                hr_old_oi, hr_old_prem = ref["oi"], float(ref["last_price"])
                hr_added = new_oi - hr_old_oi
                day_added = new_oi - (e.get("old_oi") or 0)
                res["hr_oi_added"] = hr_added
                if hr_old_oi:
                    res["hr_oi_pct"] = round(hr_added / hr_old_oi * 100, 1)
                if day_added > 0:
                    res["hr_share_pct"] = round(max(hr_added, 0) / day_added * 100)
                if hr_old_prem > 0 and e.get("new_premium"):
                    res["hr_prem_pct"] = round((float(e["new_premium"]) - hr_old_prem) / hr_old_prem * 100, 2)
                    if hr_added > 0:
                        act, label = _activity(e["option_type"], res["hr_prem_pct"])
                        res["hr_activity"], res["hr_activity_label"] = act, label
                        res["activity_conflict"] = bool(act != e.get("activity") and (res.get("hr_share_pct") or 0) >= CONFLICT_MIN_SHARE)
            res.update(_build_window(series, e["option_type"], (e.get("new_oi") or 0) - (e.get("old_oi") or 0)))
            if res:
                out[e["tradingsymbol"]] = res
        return out
    except Exception as ex:
        print(f"[OptionStealth] intraday_for_events failed: {ex}")
        return {}
