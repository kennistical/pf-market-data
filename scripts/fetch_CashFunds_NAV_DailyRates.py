# fetch_CashFunds_NAV_DailyRates.py
# Collects daily NAVs for 5 SGD cash & money market funds and maintains two outputs:
#   1. data/current/Cash_Funds_Historical_NAV.csv : Latest spot NAV snapshot (C:G order)
#   2. data/history/Cash_Funds_NAV.csv            : Continuous daily price history (newest first,
#                                                   weekends/holidays forward-filled from prior quote)

import re
import sys
import json
import asyncio
import subprocess
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

# Auto-install required third-party libraries at runtime
subprocess.run(
    [sys.executable, "-m", "pip", "install", "-q",
     "beautifulsoup4", "lxml", "playwright", "curl_cffi", "requests", "pandas"],
    check=True,
)

import requests
import pandas as pd
from bs4 import BeautifulSoup

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# >>>>>>>>>>>>>>>>>>>>>>>>  CONFIGURATION  <<<<<<<<<<<<<<<<<<<<<<<<
START_DATE   = "2026-10-29"   # Default earliest date if no prior history exists (YYYY-MM-DD)
END_DATE     = ""             # "" = latest available NAV date across funds
STRICT_CHECK = True           # True = reject column if anchor-date NAV mismatches sheet
CHECK_TOL    = 5e-4           # Tolerance for 4-dp vs 6-dp source rounding
TIMEOUT      = 30

# Sheet header : (Target Excel Col, ISIN, (anchor_date, anchor_nav))
FUNDS = {
    "Fullerton SGD Cash Fund A":     ("C", "SG9999005961", ("2026-10-30", 1.23488)),
    "Eastspring Cash A Fund":        ("D", "",             ("2026-10-29", 1.230319)),
    "United SGD Money Market A1":    ("E", "SGXZ56370984", ("2026-10-29", 1.1258)),
    "Philip Money Market SGD":       ("F", "SG9999005987", ("2026-10-30", 1.357)),
    "LionGlobal SGD Money Market A": ("G", "SG9999002760", ("2026-10-29", 1.5052)),
}
# >>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>

SGT    = ZoneInfo("Asia/Singapore")
UA_STR = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
XHDR   = {"Accept-Language": "en-SG,en;q=0.9",
          "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
UA     = {"User-Agent": UA_STR, **XHDR}

DIAG = []

def now_sgt():
    return datetime.now(SGT)

def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()

def around(txt, pat, n=180):
    m = re.search(pat, txt, re.I)
    return clean(txt[max(0, m.start() - 25): m.start() + n]) if m else clean(txt)[:n]

def num(v):
    if v is None:
        return None
    t = re.sub(r"[^\d.-]", "", str(v).replace(",", "").strip())
    try:
        val = float(t)
        return val if 0.5 <= val <= 10.0 else None
    except Exception:
        return None

def parse_day(s):
    if not s:
        return None
    d = pd.to_datetime(str(s).strip(), dayfirst=True, errors="coerce")
    return d.normalize() if pd.notna(d) else None

def find_header_date(txt):
    """Find a page-level 'As at / As of / Valuation Date' date."""
    m = re.search(
        r"(?:as\s+(?:at|of)|valuation\s+date|pricing\s+date|nav\s+date)\s*:?\s*"
        r"(\d{1,2}[-/\s](?:[A-Za-z]{3,9}|\d{1,2})[-/\s]\d{2,4}|\d{4}-\d{2}-\d{2})",
        txt, re.I
    )
    return parse_day(m.group(1)) if m else None

def http_get(url, note=""):
    """Fetch HTML via Chrome TLS fingerprint with standard requests fallback."""
    try:
        from curl_cffi import requests as creq
        for imp in ("chrome", "chrome124"):
            try:
                r = creq.get(url, impersonate=imp, timeout=TIMEOUT, headers=XHDR)
                DIAG.append(dict(src=note, how=f"curl_cffi/{imp}", code=r.status_code,
                                 bytes=len(r.text), sample=clean(BeautifulSoup(r.text, "lxml").get_text(" "))[:80]))
                if r.status_code == 200 and len(r.text) > 500:
                    return r.text
            except Exception as e:
                DIAG.append(dict(src=note, how=f"curl_cffi/{imp}", code="EXC",
                                 bytes=0, sample=type(e).__name__))
    except ImportError:
        pass

    r = requests.get(url, headers=UA, timeout=TIMEOUT)
    DIAG.append(dict(src=note, how="requests", code=r.status_code,
                     bytes=len(r.text), sample=clean(BeautifulSoup(r.text, "lxml").get_text(" "))[:80]))
    r.raise_for_status()
    return r.text

async def browser_fetch(url, note="", wait_for=None, sniff_json=False, actions=None):
    """Render dynamic fund pages in headless Chromium, run optional UI actions, and capture XHR JSON."""
    from playwright.async_api import async_playwright
    captured = []

    async with async_playwright() as pw:
        br = await pw.chromium.launch(headless=True, args=[
            "--no-sandbox", "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled"
        ])
        ctx = await br.new_context(
            user_agent=UA_STR, locale="en-SG", timezone_id="Asia/Singapore",
            extra_http_headers=XHDR, viewport={"width": 1366, "height": 900}
        )
        page = await ctx.new_page()
        if sniff_json:
            async def _on_resp(r):
                try:
                    if r.request.resource_type in ("xhr", "fetch") and r.status == 200:
                        txt = await r.text()
                        if txt.lstrip().startswith(("{", "[")):
                            captured.append((r.url, txt))
                except Exception:
                    pass
            page.on("response", _on_resp)

        resp = await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        code = resp.status if resp else "NO_RESP"
        if wait_for:
            try:
                await page.wait_for_function(
                    "t => document.body && document.body.innerText.toLowerCase().includes(t.toLowerCase())",
                    arg=wait_for, timeout=25_000
                )
            except Exception:
                pass
        await page.wait_for_timeout(3000)
        for _ in range(4):
            await page.mouse.wheel(0, 1200)
            await page.wait_for_timeout(350)
        if actions:
            await actions(page)
        html = await page.content()
        txt = clean(await page.inner_text("body"))
        await br.close()

    DIAG.append(dict(src=note, how="browser", code=code, bytes=len(html), sample=txt[:80]))
    return html, txt, captured

def walk_json_series(obj):
    """Extract (date, nav) pairs from nested JSON API responses."""
    out = {}
    def _walk(x):
        if isinstance(x, list):
            if len(x) == 2 and isinstance(x[0], (int, float)) and x[0] > 1e11 and num(x[1]) is not None:
                day = pd.to_datetime(int(x[0]), unit="ms", utc=True).tz_convert("Asia/Singapore").tz_localize(None).normalize()
                out[day] = num(x[1])
                return
            for i in x:
                _walk(i)
        elif isinstance(x, dict):
            dt = None
            for k in ("date", "navDate", "priceDate", "valuationDate", "asOfDate", "showDate", "x", "timestamp"):
                if k in x and x[k] is not None:
                    v = x[k]
                    if isinstance(v, (int, float)) and v > 1e11:
                        dt = pd.to_datetime(int(v), unit="ms", utc=True).tz_convert("Asia/Singapore").tz_localize(None).normalize()
                    else:
                        dt = parse_day(v)
                    if dt is not None:
                        break
            pr = None
            for k in ("nav", "navPrice", "bidPrice", "bid", "price", "unitPrice", "value", "y", "close"):
                if k in x and num(x[k]) is not None:
                    pr = num(x[k])
                    break
            if dt is not None and pr is not None:
                out[dt] = pr
            for v in x.values():
                _walk(v)
    _walk(obj)
    return pd.Series(out, dtype=float).sort_index()

def parse_html_date_nav_tables(html, row_filter=None, default_day=None):
    """Extract (date, nav) pairs from HTML pricing tables, using default_day if date is in page header."""
    sp = BeautifulSoup(html, "lxml")
    out = {}
    for tr in sp.find_all("tr"):
        cells = [clean(c.get_text(" ")) for c in tr.find_all(["td", "th"])]
        if len(cells) < 2:
            continue
        row_str = " | ".join(cells)
        if row_filter and not re.search(row_filter, row_str, re.I):
            continue
        day, val = None, None
        for c in cells:
            m_dt = re.search(r"\d{1,2}[-/\s](?:[A-Za-z]{3,9}|\d{1,2})[-/\s]\d{2,4}|\d{4}-\d{2}-\d{2}", c)
            if day is None and m_dt:
                day = parse_day(m_dt.group(0))
            if val is None and "%" not in c:
                for tok in c.split():
                    v = num(tok)
                    if v is not None:
                        val = v
                        break
        use_day = day if day is not None else default_day
        if use_day is not None and val is not None:
            out[use_day] = val
    return pd.Series(out, dtype=float).sort_index()

def extract_date_price_pairs(txt):
    """Scan rendered text for both (date -> price) and (price -> date) patterns."""
    out = {}
    dt_pat = r"(\d{1,2}[-/\s](?:[A-Za-z]{3,9}|\d{1,2})[-/\s]\d{2,4}|\d{4}-\d{2}-\d{2})"
    pr_pat = r"(?:S\$|SGD|\$)?\s*(1\.\d{3,6})"

    for m in re.finditer(rf"{dt_pat}.{{0,80}}?{pr_pat}", txt, re.I):
        d, v = parse_day(m.group(1)), num(m.group(2))
        if d is not None and v is not None:
            out[d] = v

    for m in re.finditer(rf"{pr_pat}.{{0,80}}?(?:as\s+(?:of|at)|date)\s*:?\s*{dt_pat}", txt, re.I):
        v, d = num(m.group(1)), parse_day(m.group(2))
        if d is not None and v is not None:
            out[d] = v

    return pd.Series(out, dtype=float).sort_index()

# ============================================= INDIVIDUAL PROVIDER ADAPTERS ===
def fetch_fullerton():
    url = "https://www.fullertonfund.com/fund/fullerton-sgd-cash-fund-a/"
    try:
        html = http_get(url, "Fullerton SG")
        s = parse_html_date_nav_tables(html)
        if not s.empty:
            return s, "Fullerton SG (http)"
    except Exception:
        pass
    html, _, captured = asyncio.run(browser_fetch(url, "Fullerton SG", wait_for="NAV", sniff_json=True))
    s = parse_html_date_nav_tables(html)
    for _, body in captured:
        try:
            js = walk_json_series(json.loads(body))
            if len(js) > len(s):
                s = js
        except Exception:
            pass
    return s, "Fullerton SG (browser)"

def fetch_eastspring():
    url = "https://www.eastspring.com/sg/funds"
    html, txt, captured = asyncio.run(browser_fetch(url, "Eastspring SG", wait_for="Cash Fund", sniff_json=True))
    s = parse_html_date_nav_tables(
        html,
        row_filter=r"eastspring\s+sgd\s+cash\s+fund\s*[-–]?\s*(?:class\s*)?a\b"
    )
    if s.empty:
        m = re.search(
            r"Eastspring\s+SGD\s+Cash\s+Fund\s*[-–]?\s*(?:Class\s*)?A\b.{0,180}?"
            r"(\d+\.\d{4,6})\s+(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})",
            txt, re.I
        )
        if m:
            val, day = num(m.group(1)), parse_day(m.group(2))
            if val and day:
                s = pd.Series({day: val}, dtype=float)
    for _, body in captured:
        try:
            if "cash fund" in body.lower():
                js = walk_json_series(json.loads(body))
                if len(js) > len(s):
                    return js, "Eastspring SG (api)"
        except Exception:
            pass
    return s, "Eastspring SG"

def fetch_uobam():
    urls = [
        "https://www.uobam.com.sg/our-funds/highlights/united-money-market-fund/index.page",
        "https://www.uobam.com.sg/our-funds/highlights/united-sgd-money-market-fund/index.page",
    ]
    for u in urls:
        try:
            html, txt, captured = asyncio.run(browser_fetch(u, "UOBAM SG", wait_for="Class A1", sniff_json=True))
            if "404" in txt[:200] or "page not found" in txt.lower():
                continue

            DIAG.append(dict(src="UOBAM snippet", how="text", code="-", bytes=len(txt),
                             sample=around(txt, r"Class\s*A1|NAV|As\s+at", 180)))

            hdr_day = find_header_date(txt)
            # 1. Check HTML table rows matching Class A1 (with header date fallback)
            s = parse_html_date_nav_tables(
                html,
                row_filter=r"\bclass\s*a1\b|\ba1\s*\(?sgd\)?",
                default_day=hdr_day
            )

            # 2. Check captured XHR JSON payloads
            for _, body in captured:
                try:
                    if "a1" in body.lower() or "money market" in body.lower():
                        js = walk_json_series(json.loads(body))
                        if len(js) > len(s):
                            s = js
                except Exception:
                    pass

            # 3. Text scan around Class A1 paired with header or inline date
            if s.empty:
                seg = around(txt, r"Class\s*A1", 350)
                s = extract_date_price_pairs(seg)
                if s.empty and hdr_day is not None:
                    m_p = re.search(r"Class\s*A1.{0,120}?(1\.\d{4,6})", seg, re.I)
                    if m_p and num(m_p.group(1)):
                        s = pd.Series({hdr_day: num(m_p.group(1))}, dtype=float)

            if not s.empty:
                return s, "UOBAM SG"
        except Exception:
            pass
    return pd.Series(dtype=float), "UOBAM SG"

def fetch_phillip():
    combined = pd.Series(dtype=float)

    # 1. Check Phillip Funds dedicated daily fund prices page first
    prices_url = "https://phillipfunds.com/fund-prices/"
    try:
        html_p, txt_p, cap_p = asyncio.run(browser_fetch(prices_url, "Phillip Prices", wait_for="Money Market", sniff_json=True))
        DIAG.append(dict(src="Phillip Prices snippet", how="text", code="-", bytes=len(txt_p),
                         sample=around(txt_p, r"Phillip\s+SGD\s+Money\s+Market", 180)))
        hdr_day = find_header_date(txt_p)
        s_tbl = parse_html_date_nav_tables(
            html_p,
            row_filter=r"phillip\s+sgd\s+money\s+market",
            default_day=hdr_day
        )
        if not s_tbl.empty:
            combined = s_tbl.combine_first(combined)
        for _, body in cap_p:
            try:
                if "money market" in body.lower():
                    js = walk_json_series(json.loads(body))
                    if not js.empty:
                        combined = js.combine_first(combined)
            except Exception:
                pass
    except Exception:
        pass

    # 2. Check individual fund page (clicking any chart/performance tabs)
    fund_url = "https://phillipfunds.com/phillip-sgd-money-market-fund/"
    async def _phillip_tabs(page):
        for label in ("Performance", "Price", "NAV", "1M", "3M"):
            try:
                loc = page.get_by_text(re.compile(rf"^\s*{label}\s*$", re.I)).first
                if await loc.is_visible(timeout=1000):
                    await loc.click(timeout=1500)
                    await page.wait_for_timeout(1200)
            except Exception:
                pass

    html_f, txt_f, cap_f = asyncio.run(
        browser_fetch(fund_url, "Phillip Fund Page", wait_for="NAV", sniff_json=True, actions=_phillip_tabs)
    )
    for _, body in cap_f:
        try:
            js = walk_json_series(json.loads(body))
            if not js.empty:
                combined = js.combine_first(combined)
        except Exception:
            pass

    s_f_tbl = parse_html_date_nav_tables(html_f)
    if not s_f_tbl.empty:
        combined = s_f_tbl.combine_first(combined)

    txt_series = extract_date_price_pairs(txt_f)
    if not txt_series.empty:
        combined = txt_series.combine_first(combined)

    return combined.sort_index(), "Phillip Capital"

def fetch_lionglobal():
    dir_url = "https://www.lionglobalinvestors.com/en/fund-centre.html"
    async def _discover_and_fetch():
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            br = await pw.chromium.launch(headless=True, args=[
                "--no-sandbox", "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled"
            ])
            ctx = await br.new_context(
                user_agent=UA_STR, locale="en-SG", timezone_id="Asia/Singapore",
                extra_http_headers=XHDR, viewport={"width": 1366, "height": 900}
            )
            page = await ctx.new_page()
            await page.goto(dir_url, wait_until="domcontentloaded", timeout=60_000)
            await page.wait_for_timeout(4000)

            # Filter the paginated 15-item Fund Centre list via its search box
            search_inputs = page.locator("input[type='search'], input[type='text'], input[placeholder*='Search' i], input[placeholder*='Fund' i]")
            count = await search_inputs.count()
            for i in range(count):
                inp = search_inputs.nth(i)
                try:
                    if await inp.is_visible(timeout=1000):
                        await inp.fill("Money Market")
                        await page.keyboard.press("Enter")
                        await page.wait_for_timeout(3000)
                        break
                except Exception:
                    pass

            cards = await page.evaluate("""() => {
                return [...document.querySelectorAll('a[href*="officialNav="]')].map(a => {
                    const box = a.closest('tr, li, article, section, [class*="card"], [class*="fund"], [class*="row"], div');
                    return {
                        href: a.href,
                        cardText: box ? (box.innerText || '').replace(/\\s+/g, ' ').trim() : ''
                    };
                });
            }""")

            target = None
            for item in cards:
                ct = item["cardText"].lower()
                if "money market" in ct:
                    target = item["href"]
                    if "class a" in ct or "a sgd" in ct:
                        break

            DIAG.append(dict(
                src="LionGlobal search", how="filter-scan", code=200, bytes=len(cards),
                sample=str(target or [c["cardText"][:55] for c in cards[:4]])[:100]
            ))

            if not target:
                await br.close()
                return pd.Series(dtype=float)

            await page.goto(target, wait_until="domcontentloaded", timeout=60_000)
            await page.wait_for_timeout(4500)
            html = await page.content()
            txt = clean(await page.inner_text("body"))
            await br.close()

            DIAG.append(dict(src="LionGlobal page", how="browser", code=200, bytes=len(html),
                             sample=around(txt, r"Class\s*A|LATEST NAV|NAV", 180)))

            hdr_day = find_header_date(txt)
            s = parse_html_date_nav_tables(html, row_filter=r"class\s*a\b|sgd", default_day=hdr_day)
            if s.empty:
                s = parse_html_date_nav_tables(html, default_day=hdr_day)
            if s.empty:
                seg = around(txt, r"Class\s*A|LATEST NAV", 400)
                s = extract_date_price_pairs(seg)
            return s

    s = asyncio.run(_discover_and_fetch())
    return s, "LionGlobal SG"

def fetch_ft_markets(isin):
    """Fetch multi-day historical NAV table from Financial Times Markets if available."""
    if not isin:
        return pd.Series(dtype=float), ""
    url = f"https://markets.ft.com/data/funds/tearsheet/historical?s={isin}:SGD"
    try:
        html = http_get(url, f"FT {isin}")
        if "historical prices" in html.lower():
            s = parse_html_date_nav_tables(html)
            if not s.empty:
                return s, f"FT Markets ({isin})"
    except Exception:
        pass
    return pd.Series(dtype=float), ""

PROVIDER_FETCHERS = {
    "Fullerton SGD Cash Fund A":     fetch_fullerton,
    "Eastspring Cash A Fund":        fetch_eastspring,
    "United SGD Money Market A1":    fetch_uobam,
    "Philip Money Market SGD":       fetch_phillip,
    "LionGlobal SGD Money Market A": fetch_lionglobal,
}

# ================================================================= RUN ALL ===
current_dir = Path("data") / "current"
history_dir = Path("data") / "history"
current_dir.mkdir(parents=True, exist_ok=True)
history_dir.mkdir(parents=True, exist_ok=True)

current_path = current_dir / "Cash_Funds_Historical_NAV.csv"
history_path = history_dir / "Cash_Funds_NAV.csv"

# Load existing historical series (works whether stored ascending or descending)
existing_hist = pd.DataFrame()
if history_path.exists():
    existing_hist = pd.read_csv(history_path, index_col="NAV date")
    existing_hist.index = pd.to_datetime(existing_hist.index).normalize()
    existing_hist = existing_hist.sort_index()

series = {}
latest_meta = {}
run_ts = now_sgt().strftime("%Y-%m-%d %H:%M:%S SGT")
print(f"Cash Funds NAV Extractor - Run at {run_ts}\n")

for header, (excel_col, isin, (chk_dt_str, chk_val)) in FUNDS.items():
    print(f"--- {header} (Col {excel_col}) ---")
    cd = pd.Timestamp(chk_dt_str)
    combined = pd.Series(dtype=float)
    sources_used = []
    fresh_series = pd.Series(dtype=float)
    primary_source = ""
    err_notes = []

    # 1. Seed with existing historical data if available
    if header in existing_hist.columns:
        prev_s = existing_hist[header].dropna()
        if not prev_s.empty:
            combined = prev_s

    # 2. Fetch FT Markets historical series if valid
    if isin:
        try:
            s_ft, src_ft = fetch_ft_markets(isin)
            if not s_ft.empty:
                combined = s_ft.combine_first(combined)
                fresh_series = s_ft.combine_first(fresh_series)
                primary_source = src_ft
                sources_used.append(f"{src_ft}[{len(s_ft)}]")
        except Exception as e:
            err_notes.append(f"FT: {type(e).__name__}: {clean(str(e))[:80]}")

    # 3. Fetch official fund-house NAV (preferred precision & latest daily update)
    try:
        s_prov, src_prov = PROVIDER_FETCHERS[header]()
        if not s_prov.empty:
            combined = s_prov.combine_first(combined)
            fresh_series = s_prov.combine_first(fresh_series)
            primary_source = src_prov
            sources_used.append(f"{src_prov}[{len(s_prov)}]")
    except Exception as e:
        err_notes.append(f"Provider: {type(e).__name__}: {clean(str(e))[:80]}")

    combined = combined.sort_index()
    fresh_series = fresh_series.sort_index()

    if combined.empty:
        reason = " ; ".join(err_notes) or "no data returned"
        print(f"   !! FAILED ({reason})")
        latest_meta[header] = dict(
            nav=None, nav_date="", source="", captured_at_sgt=run_ts, status=f"FAILED: {reason}"
        )
        continue

    # Anchor-date verification
    filled_check = combined.reindex(combined.index.union([cd])).ffill()
    v = filled_check.get(cd)
    ok = None if pd.isna(v) else abs(float(v) - chk_val) <= CHECK_TOL
    tag = "MATCH" if ok else ("MISMATCH" if ok is False else "n/a (anchor date not in range)")
    print(f"   Sources: {', '.join(sources_used) or 'existing history'}")
    print(f"   Range  : {combined.index.min().date()} .. {combined.index.max().date()} ({len(combined)} pts)")
    print(f"   Check  : {cd.date()} sheet={chk_val} scraped={v} -> {tag}")

    if ok is False and STRICT_CHECK:
        reason = f"anchor mismatch on {cd.date()} (expected {chk_val}, got {v})"
        print(f"   !! REJECTED ({reason})")
        latest_meta[header] = dict(
            nav=None, nav_date="", source="", captured_at_sgt=run_ts, status=f"FAILED: {reason}"
        )
        continue

    series[header] = combined
    if not fresh_series.empty:
        last_dt = fresh_series.index.max()
        latest_meta[header] = dict(
            nav=round(float(fresh_series.loc[last_dt]), 6),
            nav_date=last_dt.strftime("%Y-%m-%d"),
            source=primary_source,
            captured_at_sgt=run_ts,
            status="OK",
        )
    else:
        reason = " ; ".join(err_notes) or "no fresh data today"
        latest_meta[header] = dict(
            nav=None, nav_date="", source="", captured_at_sgt=run_ts, status=f"FAILED: {reason}"
        )

# =============================================== 1. SAVE CURRENT SNAPSHOT ===
current_rows = []
for header, (excel_col, isin, _) in FUNDS.items():
    m = latest_meta[header]
    current_rows.append(dict(
        excel_col=excel_col,
        fund_name=header,
        isin=isin,
        nav=m["nav"],
        nav_date=m["nav_date"],
        source=m["source"],
        captured_at_sgt=m["captured_at_sgt"],
        status=m["status"],
    ))

current_df = pd.DataFrame(current_rows)

# Preserve prior valid spot NAVs if any individual fund failed today
if current_path.exists():
    prev_curr = pd.read_csv(current_path).set_index("fund_name")
    for idx, r_data in current_df.iterrows():
        fname = r_data["fund_name"]
        if not str(r_data["status"]).startswith("OK") and fname in prev_curr.index:
            prev_row = prev_curr.loc[fname]
            if pd.notna(prev_row["nav"]):
                current_df.at[idx, "nav"]             = prev_row["nav"]
                current_df.at[idx, "nav_date"]        = prev_row["nav_date"]
                current_df.at[idx, "source"]          = prev_row["source"]
                current_df.at[idx, "captured_at_sgt"] = prev_row["captured_at_sgt"]
                current_df.at[idx, "status"]          = f"STALE (kept prior) | {r_data['status']}"

current_df.to_csv(current_path, index=False)

ok_count = current_df.status.str.startswith("OK").sum()
print(f"\nSaved {current_path} ({ok_count}/{len(FUNDS)} funds fresh)")
pd.set_option("display.max_colwidth", 90)
print(current_df[["excel_col", "fund_name", "nav", "nav_date", "source", "status"]].to_string(index=False))

# =============================================== 2. SAVE HISTORICAL SERIES ===
if not series:
    print("\n===== DIAGNOSTICS =====")
    print(pd.DataFrame(DIAG).to_string(index=False, max_colwidth=90))
    raise RuntimeError("No valid fund series available to build historical CSV.")

# Preserve full multi-year range if existing_hist has dates earlier than START_DATE
start = pd.Timestamp(START_DATE)
if not existing_hist.empty:
    start = min(start, existing_hist.index.min())
end = pd.Timestamp(END_DATE) if END_DATE else max(s.index.max() for s in series.values())

# Build continuous daily grid, forward-fill weekends/public holidays for all 5 funds,
# and sort in reverse chronological order (newest first, oldest last)
days_asc = pd.date_range(start, end, freq="D")
hist_out = pd.DataFrame(index=days_asc)
for h in FUNDS:
    if h in series:
        s = series[h]
        if s.index.min() > start:
            print(f"WARNING: {h} history starts {s.index.min().date()}, earlier dates will be blank")
        hist_out[h] = s.reindex(s.index.union(days_asc)).ffill().reindex(days_asc)
    else:
        hist_out[h] = float("nan")

hist_out = hist_out.sort_index(ascending=False)
hist_out.index.name = "NAV date"
hist_out.to_csv(history_path, float_format="%.6f")

print(f"\nSaved {history_path}: {len(hist_out)} calendar days ({hist_out.index.max().date()} newest -> {hist_out.index.min().date()} oldest)")
print("\nHead preview (newest 5 days at top):")
print(hist_out.head(5).to_string())

if DIAG:
    print("\n===== DIAGNOSTICS =====")
    print(pd.DataFrame(DIAG).to_string(index=False, max_colwidth=90))
