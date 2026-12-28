"""Dec 28 2026: the first and last few 5-minute captures of a day.

Several pages read a whole day of futures or prices oldest-first with a row limit, then used the last row as "latest". The tables
grew (a day is ~34,600 futures rows and ~17,200 prices), so the limit cut the day off around 11 am-noon and "latest" stood still.
They only need the two ends of the day, so read those: complete, and a fraction of the rows."""


def day_edge_timestamps(sb, start_iso, end_iso=None, n=3):
    """First n and last n capture times (ascending) between start and end. A few at each end, so one bad capture does not matter."""
    q = sb.from_("oi_snapshots").select("timestamp").eq("symbol", "NIFTY").eq("option_type", "FUT").gte("timestamp", start_iso)
    if end_iso:
        q = q.lt("timestamp", end_iso)
    ts = sorted({r["timestamp"] for r in (q.order("timestamp", desc=True).limit(1000).execute().data or [])})
    return ts if len(ts) <= 2 * n else ts[:n] + ts[-n:]


def futures_at(sb, stamps, cols):
    """Futures rows of those captures, oldest first."""
    if not stamps:
        return []
    return sb.from_("oi_snapshots").select(cols).eq("option_type", "FUT").in_("timestamp", stamps)\
        .order("timestamp", desc=False).limit(10000).execute().data or []
