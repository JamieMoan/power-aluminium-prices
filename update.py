"""Price tracker: collects Nord Pool power and LME aluminium prices and redraws the page.

Runs once a day on GitHub (see .github/workflows/update.yml). It uses only what comes
with Python, needs no passwords or keys, and uses no AI.

What it does, in order:
  1. Nord Pool - the day-ahead auction price for Britain, from NESO (GBP per MWh)
  2. LME       - monthly average aluminium price (US$ per tonne), from the World Bank,
                turned into pounds with that month's average European Central Bank rate
  3. Saves the prices in prices.csv and lme.csv, then rewrites chart.svg, README.md and the web page (site/index.html)
"""
import csv, io, json, os, re, time, urllib.parse, urllib.request, zipfile
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

DAYS_KEPT = 400          # how much daily history to collect on the first run
TODAY = datetime.now(timezone.utc).date()
START = TODAY - timedelta(days=DAYS_KEPT)


def fetch(url, raw=False):
    """Download a web address, trying three times before giving up."""
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "personal-price-tracker/1.0"})
            with urllib.request.urlopen(req, timeout=45) as r:
                body = r.read()
                return body if raw else body.decode("utf-8-sig")
        except Exception:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


def column(record, *words):
    """Find a column whose name contains all these words, however it is written."""
    for name in record:
        if all(w in name.lower() for w in words):
            return name
    raise ValueError(f"no column matching {words}; the columns are {list(record)}")


def get_nordpool(first, last):
    """Nord Pool (N2EX) day-ahead auction: the plain average of each day's hourly prices.

    Tomorrow's prices come out late each morning, so this can show a day ahead.
    """
    hours_wanted = ((TODAY - first).days + 4) * 24
    query = urllib.parse.urlencode({"resource_id": "4f27eea5-7038-4f73-9740-e3e4ad47c26a",
                                    "sort": "Date desc", "limit": hours_wanted})
    reply = json.loads(fetch("https://api.neso.energy/api/3/action/datastore_search?" + query))
    days = {}
    records = reply["result"]["records"]
    date_col, hour_col, price_col = column(records[0], "date"), column(records[0], "period"), column(records[0], "price")
    for r in records:
        if r[price_col] in (None, ""):
            continue
        # the file is in GMT, so move each hour to UK clock time before deciding its day
        start = datetime.fromisoformat(f"{str(r[date_col])[:10]}T{r[hour_col].strip()[:5]}+00:00")
        uk = start.astimezone(ZoneInfo("Europe/London"))
        days.setdefault(uk.date().isoformat(), {})[start] = float(r[price_col])
    return {d: round(sum(h.values()) / len(h), 2) for d, h in days.items()
            if len(h) >= 23 and d >= first.isoformat()}


def get_lme():
    """Monthly average LME aluminium price, read from the World Bank's 'Pink Sheet' Excel file."""
    web = fetch("https://www.worldbank.org/en/research/commodity-markets")
    link = re.search(r'https://thedocs\.worldbank\.org/[^"\'<> ]*Historical-Data-Monthly\.xlsx', web)
    if not link:
        raise ValueError("the World Bank file link was not found")
    book = zipfile.ZipFile(io.BytesIO(fetch(link.group(0), raw=True)))
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    shared = []
    if "xl/sharedStrings.xml" in book.namelist():
        for item in ET.fromstring(book.read("xl/sharedStrings.xml")).findall("m:si", ns):
            shared.append("".join(t.text or "" for t in item.iter("{%s}t" % ns["m"])))
    for name in sorted(n for n in book.namelist() if n.startswith("xl/worksheets/sheet")):
        aluminium, out = None, []
        for row in ET.fromstring(book.read(name)).iter("{%s}row" % ns["m"]):
            cells = {}
            for c in row.findall("m:c", ns):
                v = c.find("m:v", ns)
                if c.get("t") == "inlineStr":
                    text = "".join(t.text or "" for t in c.iter("{%s}t" % ns["m"]))
                elif v is None or v.text is None:
                    continue
                else:
                    text = shared[int(v.text)] if c.get("t") == "s" else v.text
                cells[re.sub(r"\d", "", c.get("r"))] = text.strip()
            if aluminium is None:
                aluminium = next((k for k, t in cells.items() if t.lower().rstrip("* ") in ("aluminum", "aluminium")), None)
            elif re.fullmatch(r"\d{4}M\d{2}", cells.get("A", "")):
                try:
                    out.append((f'{cells["A"][:4]}-{cells["A"][5:]}-01', round(float(cells[aluminium]), 1)))
                except (KeyError, ValueError):
                    pass  # no price that month
        if out and out[-1][1] > 500:  # the prices sheet, not the index sheet
            return out
    raise ValueError("aluminium was not found in the World Bank file")


def get_rates(first):
    """Average US dollars per pound for each month (European Central Bank daily rates, via Frankfurter)."""
    reply = json.loads(fetch(f"https://api.frankfurter.dev/v1/{first}..{TODAY}?base=GBP&symbols=USD"))
    months = {}
    for d, r in reply["rates"].items():
        if d >= first:
            months.setdefault(d[:7] + "-01", []).append(float(r["USD"]))
    return {m: sum(v) / len(v) for m, v in months.items()}


def load_lme():
    """The last good LME prices, used if a source is down today."""
    if not os.path.exists("lme.csv"):
        return []
    with open("lme.csv", newline="") as f:
        return [(r["month"], float(r["gbp"]), float(r["usd"])) for r in csv.DictReader(f)]


def save_lme(lme):
    with open("lme.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["month", "gbp", "usd"])
        w.writerows(lme)


def load():
    if not os.path.exists("prices.csv"):
        return {}
    with open("prices.csv", newline="") as f:
        return {r["date"]: float(r["nordpool"]) for r in csv.DictReader(f) if r.get("nordpool")}


def save(prices):
    with open("prices.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "nordpool"])
        for d in sorted(prices):
            w.writerow([d, prices[d]])


def nice(d, year=True):
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return f"{d.day} {d:%b %Y}" if year else f"{d.day} {d:%b}"


def draw(panels):
    """Write chart.svg: one strip per price, all sharing the same timeline."""
    W, H, L, R = 1000, 210, 70, 20
    every = [d for _, _, lines in panels for _, _, pts in lines for d, _ in pts]
    first = min(every)
    x0, x1 = date.fromisoformat(first).toordinal(), max(TODAY, date.fromisoformat(max(every))).toordinal()
    X = lambda d: L + (date.fromisoformat(d).toordinal() - x0) / (x1 - x0) * (W - L - R)
    total = H * len(panels) + 40
    s = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {total}" font-family="Segoe UI,Arial,sans-serif">',
         f'<rect width="{W}" height="{total}" fill="#0a2540"/>']
    m = date.fromisoformat(first).replace(day=1)
    while m <= TODAY:
        if m.toordinal() >= x0 and m.month % 2 == 1:
            x = X(m.isoformat())
            s.append(f'<path d="M{x:.1f} 10V{total - 32}" stroke="#2c5378"/>')
            if x < W - 30:
                s.append(f'<text x="{x:.1f}" y="{total - 12}" fill="#b9d3e8" font-size="15" text-anchor="middle">{m:%b %y}</text>')
        m = (m + timedelta(days=32)).replace(day=1)
    for i, (title, unit, lines) in enumerate(panels):
        top, bottom = i * H + 48, (i + 1) * H - 6
        vals = [v for _, _, pts in lines for _, v in pts]
        lo, hi = min(0, *vals), max(vals) * 1.05
        if title.startswith("LME"):
            lo = min(vals) * 0.95
        Y = lambda v: bottom - (v - lo) / ((hi - lo) or 1) * (bottom - top)
        step = next(q for q in (10, 20, 50, 100, 200, 500, 1000, 2000, 5000) if (hi - lo) / q <= 4.5)
        tick = -(-lo // step) * step
        while tick <= hi:
            s.append(f'<path d="M{L} {Y(tick):.1f}H{W - R}" stroke="#2c5378"/>'
                     f'<text x="{L - 8}" y="{Y(tick) + 5:.1f}" fill="#b9d3e8" font-size="14" text-anchor="end">{tick:,.0f}</text>')
            tick += step
        label = "".join(f'<tspan fill="{c}" dx="{0 if n == 0 else 22}">{escape(name)}</tspan>' for n, (name, c, _) in enumerate(lines))
        s.append(f'<text x="{L}" y="{i * H + 34}" font-size="18" font-weight="600">{label}'
                 f'<tspan fill="#b9d3e8" font-weight="400" font-size="15" dx="14">{escape(unit)}</tspan></text>')
        for name, colour, pts in reversed(lines):  # first line named is drawn on top
            s.append(f'<polyline points="{" ".join(f"{X(d):.1f},{Y(v):.1f}" for d, v in pts)}" fill="none" stroke="{colour}" stroke-width="2"/>')
            s.append(f'<circle cx="{X(pts[-1][0]):.1f}" cy="{Y(pts[-1][1]):.1f}" r="4.5" fill="{colour}"/>')
    with open("chart.svg", "w", encoding="utf-8") as f:
        f.write("\n".join(s) + "\n</svg>\n")


def page(nord, lme, problems):
    def avg30(pts):
        cut = (date.fromisoformat(pts[-1][0]) - timedelta(days=30)).isoformat()
        last = [v for d, v in pts if d > cut]
        return sum(last) / len(last)

    def move(pts, fmt):
        diff = pts[-1][1] - pts[-2][1] if len(pts) > 1 else 0
        return ("up " if diff > 0 else "down " if diff < 0 else "no change ") + (fmt(abs(diff)) if diff else "")

    gbp = lambda v: f"£{v:,.0f}" if v >= 0 else f"-£{-v:,.0f}"
    out = ["# Power and aluminium prices", "",
           f"Last updated {nice(TODAY)}. This page updates itself once a day.", "",
           "| Price | Latest | Date | Change | 30-day average |", "|---|---|---|---|---|"]
    if nord:
        out.append(f"| **Nord Pool day-ahead power** (£ per MWh) | **{gbp(nord[-1][1])}** | {nice(nord[-1][0])} | {move(nord, gbp)} on the day | {gbp(avg30(nord))} |")
    if lme:
        out.append(f"| **LME aluminium** (£ per tonne) | **{gbp(lme[-1][1])}** (${lme[-1][2]:,.0f}) | {date.fromisoformat(lme[-1][0]):%B %Y} average | {move(lme, gbp)} on the month | |")
    out += ["", "![Charts of the prices](chart.svg)", ""]
    if problems:
        out += ["## Problems on the last run", ""] + [f"- {p}" for p in problems] + ["", "Older prices are still shown for anything that failed.", ""]
    out += ["## About these prices", "",
            "- Nord Pool is the auction for the next day's power, and a common basis for export contracts.",
            "- It is a market price. A generator usually gets a price like this less a fee, or a fixed price if it has agreed one.",
            "- LME here is a monthly average. It trades in dollars, so it is turned into pounds at that month's average exchange rate. See today's LME, Rotterdam and Midwest prices on "
            "[AL Circle](https://www.alcircle.com/news/price-historical).",
            "- The prices are in [prices.csv](prices.csv) and [lme.csv](lme.csv), which open in Excel.", "",
            "Sources: Nord Pool N2EX day-ahead prices via the National Energy System Operator, NESO Open Data Licence; "
            "World Bank Commodity Price Data (The Pink Sheet), CC BY 4.0, converted with European Central Bank reference rates via Frankfurter.", ""]
    with open("README.md", "w", encoding="utf-8") as f:
        f.write("\n".join(out))


def website(nord, lme):
    """Fill the prices into page.html and save it as the web page that SharePoint shows."""
    with open("page.html", encoding="utf-8") as f:
        html = f.read()
    html = html.replace("__NORD__", json.dumps(dict(nord))).replace("__LME__", json.dumps({d: v for d, v, _ in lme}))
    html = html.replace("__USD__", f"${lme[-1][2]:,.0f}" if lme else "")
    os.makedirs("site", exist_ok=True)
    with open("site/index.html", "w", encoding="utf-8") as f:
        f.write(html.replace("__UPDATED__", nice(TODAY)))


def main():
    prices, problems = load(), []
    # first run: collect the full history. After that: just the last 10 days before the newest price
    first = max(START, date.fromisoformat(max(prices)) - timedelta(days=10)) if prices else START
    try:
        got = get_nordpool(first, TODAY)
        if not got:
            raise ValueError("no prices came back")
        prices.update(got)
        print(f"Nord Pool (NESO): {len(got)} days, latest {max(got)} = {got[max(got)]}")
    except Exception as e:
        problems.append(f"Nord Pool (NESO) could not be updated: {type(e).__name__}")
        print(f"Nord Pool FAILED: {e!r}")
    save(prices)
    lme = load_lme()
    try:
        begin_month = START.replace(day=1).isoformat()
        rates = get_rates(begin_month)
        lme = [(m, round(v / rates[m], 1), v) for m, v in get_lme() if m >= begin_month]
        save_lme(lme)
        print(f"LME (World Bank): latest month {lme[-1]}")
    except Exception as e:
        problems.append(f"LME (World Bank) could not be updated: {type(e).__name__}")
        print(f"LME FAILED: {e!r}")
    begin = START.isoformat()
    nord = [(d, prices[d]) for d in sorted(prices) if d >= begin]
    panels = [p for p in (("Power", "£ per MWh", [("Nord Pool day-ahead power", "#ffffff", nord)]),
                          ("LME", "£ per tonne", [("LME aluminium monthly average", "#8fd3ff", [p[:2] for p in lme])])) if p[2][0][2]]
    if panels:
        draw(panels)
    page(nord, lme, problems)
    website(nord, lme)
    # if Nord Pool failed, end with an error so GitHub marks the run red and can email you
    if any(p.startswith("Nord") for p in problems):
        with open("failed.flag", "w") as f:
            f.write("1")


if __name__ == "__main__":
    main()
