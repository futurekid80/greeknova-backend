"""5-minute capture: which contracts to read, and reading them in bundles.

Dec 26 2026: the capture used to send one quote call per symbol (~225 a run, ~3 a second). Kite's documented limit for quote is
1 call a second with up to 500 contracts per call, so all contracts are now worked out first and read ~400 at a time, one call a second.
"""
import time

from utils.oi_wrap import true_oi

BUNDLE = 400          # same size pcr_daily / pcr_intraday already use; 500 long option names would make a very long request address
MIN_GAP = 1.05        # seconds between two calls
TIME_BUDGET = 200     # seconds; a run must end well before the next one (every 5 minutes)


def select_contracts(instruments, symbol, is_index, current_price):
    """Contracts of one symbol to capture: strikes around the price for the nearest expiries, plus futures. [] if it has none."""
    limit = 50 if is_index else 20
    half = limit // 2

    found = [i for i in instruments if i["instrument_type"] in ["CE", "PE", "FUT"]]
    if not found:
        return []

    # Separate FUT instruments -- always include them, no ATM filtering needed
    fut_instruments = [i for i in found if i["instrument_type"] == "FUT"]
    found = [i for i in found if i["instrument_type"] != "FUT"]

    expiries = sorted(set(i["expiry"] for i in found))
    fut_expiries = sorted(set(i["expiry"] for i in fut_instruments))
    num_expiries = 3 if is_index else 2

    # BUG FIX (Aug 31 2026): a plain nearest-N slice pushed an index's monthly expiry out of the captured set whenever several
    # weeklies came before it. fut_expiries[0] is always the nearest monthly (futures have no weeklies), so it is added explicitly.
    selected_expiries = list(expiries[:num_expiries])
    if is_index and fut_expiries:
        nearest_monthly = fut_expiries[0]
        if nearest_monthly in expiries and nearest_monthly not in selected_expiries:
            selected_expiries.append(nearest_monthly)

    nearest = []
    for exp in selected_expiries:
        exp_instruments = [i for i in found if i["expiry"] == exp]
        if not exp_instruments:
            continue
        exp_instruments.sort(key=lambda i: i["strike"])
        if current_price > 0:
            strikes_sorted = sorted(set(i["strike"] for i in exp_instruments))
            atm_strike = min(strikes_sorted, key=lambda s: abs(s - current_price))
            atm_idx = strikes_sorted.index(atm_strike)
            lower_idx = max(0, atm_idx - half)
            upper_idx = min(len(strikes_sorted) - 1, atm_idx + half)
            selected_strikes = set(strikes_sorted[lower_idx:upper_idx + 1])
            selected = [i for i in exp_instruments if i["strike"] in selected_strikes]
        else:
            mid = len(exp_instruments) // 2
            selected = exp_instruments[max(0, mid - half): mid + half]
        nearest.extend(selected)

    for exp in fut_expiries[:num_expiries]:
        nearest.extend([i for i in fut_instruments if i["expiry"] == exp])
    return nearest


def quote_key(inst):
    # each instrument carries its own exchange: NFO, or BFO for SENSEX
    return f"{inst['exchange']}:{inst['tradingsymbol']}"


def quote_in_bundles(kite, keys, sleep=time.sleep, clock=time.monotonic):
    """Read all keys, at most one call a second. A bundle that fails is tried again later in smaller pieces; one bad bundle never
    stops the rest. Returns (quotes, keys never answered, number of calls)."""
    quotes, calls, start = {}, 0, clock()
    todo = list(dict.fromkeys(keys))
    for size in (BUNDLE, BUNDLE // 2, BUNDLE // 4):
        failed = []
        for i in range(0, len(todo), size):
            part = todo[i:i + size]
            if clock() - start > TIME_BUDGET:
                failed.extend(todo[i:])
                print(f"  ⚠️ Quote time budget used up, {len(failed)} contracts not read")
                return quotes, set(failed), calls
            sleep(MIN_GAP)
            calls += 1
            try:
                quotes.update(kite.quote(part) or {})
            except Exception as e:
                print(f"  ⚠️ Quote bundle of {len(part)} failed: {e}")
                failed.extend(part)
        todo = failed
        if not todo:
            break
    return quotes, set(todo), calls


def build_records(plan, quotes, unread, timestamp):
    """Rows for oi_snapshots. A symbol with any contract in a failed bundle is left out whole, as before: half a chain would
    give wrong OI totals and PCR. Returns (records, symbols left out)."""
    records, left_out = [], []
    for symbol, is_index, contracts in plan:
        try:
            if any(quote_key(i) in unread for i in contracts):
                left_out.append(symbol)
                continue
            rows = []
            for inst in contracts:
                q = quotes.get(quote_key(inst))
                if q is None:
                    continue
                rows.append({
                    "timestamp":     timestamp,
                    "symbol":        symbol,
                    "tradingsymbol": inst["tradingsymbol"],
                    "strike":        float(inst["strike"]) if inst["instrument_type"] != "FUT" else 0.0,
                    "option_type":   inst["instrument_type"],
                    "expiry":        inst["expiry"].isoformat(),
                    "oi":            true_oi(q.get("oi", 0), inst.get("lot_size")),
                    "oi_day_high":   true_oi(q.get("oi_day_high", 0), inst.get("lot_size")),
                    "volume":        int(q.get("volume", 0)),
                    "last_price":    float(q.get("last_price", 0)),
                    "is_index":      is_index,
                })
            records.extend(rows)
        except Exception as e:
            print(f"  ❌ {symbol}: {e}")
            left_out.append(symbol)
    return records, left_out
