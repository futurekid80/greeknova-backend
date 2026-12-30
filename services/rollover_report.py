"""Dec 30 2026: the "Last expiry report" on the Rollover page, one Excel per finished monthly expiry.

The page moves on to the new series the morning after expiry, so members could no longer get the finished one. Everything comes
from daily_oi_summary (final closing futures OI). Rollover % = next-month OI / (near + next-month OI), as on the page. A new report
appears by itself once NSE's final OI for the expiry day is in. Plain values, no formulas: phones and previews show a formula as blank."""
import io
import threading
from datetime import date, datetime

INDICES = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"]
SKIP = {"SENSEX", "BANKEX"}  # BSE: expires on another day
_files: dict = {}
_lock = threading.Lock()


def _dates(sb):
    rows = sb.from_("daily_oi_summary").select("trade_date").eq("symbol", "NIFTY").gt("fut_oi_close", 0) \
        .order("trade_date", desc=True).limit(130).execute().data or []
    return [str(r["trade_date"])[:10] for r in rows]


def expiries(sb):
    """(trading days newest first, finished monthly expiries newest first). Finished = NSE's final OI for that day is stored."""
    from utils.expiry_week import _marker
    from utils.oi_math import is_real_expiry_day
    days, fin = _dates(sb), _marker(sb, "fut_oi_final")
    if not fin:
        return days, []
    return days, [d for d in days if d <= fin.isoformat() and is_real_expiry_day(date.fromisoformat(d))]


def last_report(sb):
    """{'expiry', 'label', 'filename'} of the newest finished expiry, or None. Never raises: it only decides whether a button shows."""
    try:
        ex = expiries(sb)[1]
        if len(ex) < 2:
            return None
        d = date.fromisoformat(ex[0])
        return {"expiry": ex[0], "label": f"{d:%B %Y}", "filename": f"GreekNova Rollover {d:%B %Y}.xlsx"}
    except Exception as e:
        print(f"[rollover_report] not offered: {e}")
        return None


def _day(sb, d):
    rows = sb.from_("daily_oi_summary").select("symbol,fut_oi_close,fut_oi_close_next,close_price").eq("trade_date", d) \
        .limit(1000).execute().data or []
    return {r["symbol"]: (float(r["fut_oi_close"] or 0), float(r["fut_oi_close_next"] or 0), float(r["close_price"] or 0)) for r in rows}


def _roll(t):
    return t[1] / (t[0] + t[1]) if t and t[0] > 0 and t[1] > 0 else None


def _mean(v):
    v = [x for x in v if x is not None]
    return sum(v) / len(v) if v else None


def _pts(a, b):
    return None if a is None or b is None else round((a - b) * 100, 1) + 0.0


def collect(sb):
    """All numbers of the newest finished expiry."""
    from services.sector_map import SECTOR_MAP
    days, ex = expiries(sb)
    if len(ex) < 2:
        return None
    exp, hist = ex[0], ex[1:4]
    window = [d for d in days if d <= exp][:6][::-1]
    D = {d: _day(sb, d) for d in {exp, *hist, *window}}
    sector = {s: k for k, v in SECTOR_MAP.items() for s in v}
    names = [s for s, t in D[exp].items() if _roll(t) is not None and s not in SKIP]
    if len(names) < 100:
        return None
    stocks = sorted((s for s in names if s not in INDICES), key=lambda s: -_roll(D[exp][s]))
    rows = []
    for s in [i for i in INDICES if i in names] + stocks:
        t, p, h = D[exp][s], D[hist[0]].get(s), [_roll(D[d].get(s)) for d in hist]
        now, avg = _roll(t), _mean(h)
        rows.append({"symbol": s, "sector": "Index" if s in INDICES else sector.get(s, "Other"), "near": t[0], "next": t[1], "roll": now,
                     "hist": h, "avg": avg, "diff": _pts(now, avg), "carried": t[1] / p[1] - 1 if p and p[1] > 0 else None,
                     "close": t[2], "price": t[2] / p[2] - 1 if p and p[2] > 0 and t[2] > 0 else None,
                     "daily": [_roll(D[d].get(s)) for d in window]})
    ca = sb.from_("corporate_action_days").select("symbol,trade_date").gt("trade_date", hist[-1]).lte("trade_date", exp).limit(200).execute().data or []
    return {"expiry": exp, "hist": hist, "window": window, "rows": rows, "adjusted": sorted({r["symbol"] for r in ca})}


def build(c):
    """Excel bytes from collect()."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    exp = date.fromisoformat(c["expiry"])
    nxt = date(exp.year + exp.month // 12, exp.month % 12 + 1, 1)
    A, B = f"{exp:%B}", f"{nxt:%B}"

    def dm(d, short=False):
        d = date.fromisoformat(d)
        return f"{d.day} {d:%b}" if short else f"{d.day} {d:%b %Y}"
    head_fill, band, line = PatternFill("solid", fgColor="14342B"), PatternFill("solid", fgColor="F2F7F5"), Border(bottom=Side(style="thin", color="D5DEDA"))
    PCT, SPCT, PTS = "0.0%", "+0.0%;-0.0%;0.0%", "+0.0;-0.0;0.0"

    def font(**k):
        return Font(name="Arial", size=k.pop("size", 10), **k)
    wb = Workbook()

    def sheet(ws, title, sub):
        ws["A1"], ws["A2"] = title, sub
        ws["A1"].font, ws["A2"].font = font(bold=True, size=14), font(size=9, color="5B6B66")
        ws.sheet_view.showGridLines = False
        ws.page_setup.fitToWidth, ws.sheet_properties.pageSetUpPr.fitToPage = 1, True

    def header(ws, r, cols, height, left=2):
        for i, t in enumerate(cols, 1):
            x = ws.cell(r, i, t)
            x.font, x.fill = font(bold=True, color="FFFFFF"), head_fill
            x.alignment = Alignment(horizontal="left" if i <= left else "center", vertical="center", wrap_text=True)
        ws.row_dimensions[r].height = height

    def put(ws, r, vals, fmts, bold, left=2, shade=False, signed=()):
        for i, (v, f) in enumerate(zip(vals, fmts), 1):
            x = ws.cell(r, i, v)
            color = {} if i not in signed or not v else {"color": "0B7A4B" if v > 0 else "B3261E"}
            x.font = font(bold=i in bold, **color)
            x.number_format, x.border = f, line
            if i > left:
                x.alignment = Alignment(horizontal="right")
            if shade:
                x.fill = band

    rows = c["rows"]
    stocks = [r for r in rows if r["sector"] != "Index"]
    src = f"Closing futures OI from NSE. Rollover % = {B} OI ÷ ({A} OI + {B} OI)"
    # ---- summary
    w = wb.active
    w.title = "Summary"
    sheet(w, f"GreekNova Rollover Report: {A} {exp.year} expiry",
          f"Positions moved from the {A} to the {B} series, at the close of expiry day, {dm(c['expiry'])}.")
    w.page_setup.fitToHeight = 1
    n = len(c["hist"])
    cols, fm = ["This expiry", "Last expiry", f"Average of last {n}", "Difference from average (points)"], ["@", PCT, PCT, PCT, PTS]

    def line_of(name, group):
        now, last, avg = _mean([r["roll"] for r in group]), _mean([r["hist"][0] for r in group]), _mean([r["avg"] for r in group])
        return [name, now, last, avg, _pts(now, avg)]
    w["A4"] = "Overall and indices"
    header(w, 5, [""] + cols, 34, left=1)
    r = 6
    for v in [line_of("Average F&O stock", stocks)] + [line_of(x["symbol"], [x]) for x in rows if x["sector"] == "Index"]:
        put(w, r, v, fm, (1, 2), left=1)
        r += 1
    r += 1
    w.cell(r, 1, "By sector (average of its stocks)").font = font(bold=True, size=12)
    header(w, r + 1, ["Sector"] + cols + ["Stocks"], 34, left=1)
    r += 2
    groups = {}
    for x in stocks:
        groups.setdefault(x["sector"], []).append(x)
    for k in sorted(groups, key=lambda k: -_mean([x["roll"] for x in groups[k]])):
        put(w, r, line_of(k, groups[k]) + [len(groups[k])], fm + ["0"], (1, 2), left=1)
        r += 1
    r += 1
    w["A4"].font = w.cell(r, 1, "How to read this").font = font(bold=True, size=12)
    adj = c["adjusted"]
    notes = ["Rollover % shows how much of the open futures position was moved to the new series instead of being closed.",
             "A figure above the average means more positions than usual were carried forward. It does not say whether they are long or short.",
             f"OI carried forward compares {B} OI on {dm(c['expiry'], True)} with the then next-month OI on {dm(c['hist'][0], True)}, the last expiry day.",
             "Only the near and next-month contracts are counted; the third month is left out. Other sites may use a different method.",
             "Blank cells mean the stock was not in F&O, or had no next-month OI, at that earlier expiry. The average then uses the expiries available."]
    if adj:
        notes.append(f"Earlier figures of {', '.join(adj)} are adjusted for a split, bonus or similar in this period.")
    notes += ["Sensex is not included because its contract expires on a different day, on BSE.",
              "Source: closing futures OI from NSE, compiled by GreekNova. For education only. Not investment advice. GreekNova is not SEBI registered."]
    for t in notes:
        r += 1
        w.merge_cells(start_row=r, start_column=1, end_row=r, end_column=6)
        x = w.cell(r, 1, t)
        x.font, x.alignment = font(color="3C4A45"), Alignment(wrap_text=True, vertical="top")
        w.row_dimensions[r].height = 28
    for k, v in zip("ABCDEF", (26, 13, 13, 13, 17, 9)):
        w.column_dimensions[k].width = v
    # ---- by stock
    ws = wb.create_sheet("Rollover by stock")
    sheet(ws, f"Rollover by stock: {A} to {B} series", f"{src} at the close of {dm(c['expiry'])}. Educational data only, not investment advice.")
    hc = [f"Last expiry ({dm(c['hist'][0], True)})"] + [f"{dm(d, True)} expiry" for d in c["hist"][1:]]
    header(ws, 4, ["Symbol", "Sector", f"{A} OI left", f"{B} OI", "Rollover %", *hc, f"Average of last {n}", "Difference from average (points)",
                   "OI carried forward vs last expiry %", f"Close {dm(c['expiry'], True)} (₹)", "Price change since last expiry %"], 48)
    k = 6 + n  # column of the average
    for i, x in enumerate(rows, 5):
        put(ws, i, [x["symbol"], x["sector"], x["near"], x["next"], x["roll"], *x["hist"], x["avg"], x["diff"], x["carried"], x["close"], x["price"]],
            ["@", "@", "#,##0", "#,##0", PCT, *[PCT] * n, PCT, PTS, SPCT, "#,##0.00", SPCT], (1, 5), shade=x["sector"] == "Index", signed=(k + 1, k + 2, k + 4))
    for i, v in enumerate([15, 23, 16, 16, 11, *[12] * n, 12, 14, 16, 13, 15], 1):
        ws.column_dimensions[get_column_letter(i)].width = v
    # ---- day by day
    wd = wb.create_sheet("Day by day")
    sheet(wd, "How the rollover built up, day by day", f"{src} at each day's close. Same notes as the first sheet.")
    m = len(c["window"])
    header(wd, 4, ["Symbol", "Sector"] + [dm(d, True) for d in c["window"]], 22)
    for i, x in enumerate(rows, 5):
        put(wd, i, [x["symbol"], x["sector"], *x["daily"]], ["@", "@", *[PCT] * m], (1, 2 + m), shade=x["sector"] == "Index")
    for i, v in enumerate([15, 23, *[11] * m], 1):
        wd.column_dimensions[get_column_letter(i)].width = v
    for q in (ws, wd):
        q.freeze_panes, q.auto_filter.ref, q.print_title_rows = "B5", f"A4:{get_column_letter(q.max_column)}{q.max_row}", "4:4"
        q.page_setup.orientation, q.page_setup.fitToHeight = "landscape", 0
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def get_report(sb):
    """(info, bytes) of the newest finished expiry, built once and kept until midnight UTC; (None, None) when there is none."""
    info = last_report(sb)
    if not info:
        return None, None
    key = (info["expiry"], datetime.utcnow().date().isoformat())  # rebuilt daily, so a later NSE correction gets in
    with _lock:
        if key not in _files:
            c = collect(sb)
            if not c or c["expiry"] != info["expiry"]:
                return None, None
            data = build(c)
            _files.clear()
            _files[key] = data
        return info, _files[key]
