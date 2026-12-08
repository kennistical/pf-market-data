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
CHECK_TOL    = 1e-3           # Tolerance to accommodate 3-dp / 4-dp vs 6-dp source rounding
TIMEOUT      = 30

# Sheet header : (Target Excel Col, ISIN, (anchor_date, anchor_nav))
FUNDS = {
    "Fullerton SGD Cash Fund A":     ("C", "SG9999005961", ("2026-10-30", 1.23488)),
    "Eastspring Cash A Fund":        ("D", "SG9999003511", ("2026-10-29", 1.230319)),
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

def around(txt, pat, n=200):
    m = re.search(pat, txt, re.I)
    return clean(txt[max(0, m.start() - 30): m.start() + n]) if m else clean(txt)[:n]

def num(v):
    """Parse decimal SGD cash/money-market NAVs strictly within [0.90, 2.50]."""
    if v is None or isinstance(v, bool):
        return None
    t = re.sub(r"[^\d.-]", "", str(v).replace(",", "").strip())
    if "." not in t:
        return None
    try:
        val = float(t)
        return val if 0.90 <= val <= 2.50 else None
    except Exception:
        return None

def epoch_to_day(ts):
    ts = float(ts)
    if ts > 1e14:
        unit = "us"
    elif ts > 1e11:
        unit = "ms"
    elif ts > 1e9:
        unit = "s"
    else:
        return None
    return pd.to_datetime(int(ts), unit=unit, utc=True).tz_convert("Asia/Singapore").tz_localize(None).normalize()

def parse_day(s):
    if s is None or isinstance(s, bool):
        return None
    if isinstance(s, (int, float)):
        if s > 1e9:
            return epoch_to_day(s)
        s_str = str(int(s))
        if len(s_str) == 8 and s_str.startswith(("19", "20")):
            d = pd.to_datetime(s_str, format="%Y%m%d", errors="coerce")
            return d.normalize() if pd.notna(d) else None
        return None
    txt = str(s).strip()
    if not txt:
        return None
    m_asp = re.search(r"/Date\((\d{10,13})", txt)
    if m_asp:
        return epoch_to_day(int(m_asp.group(1)))
    if re.fullmatch(r"20\d{6}", txt):
        d = pd.to_datetime(txt, format="%Y%m%d", errors="coerce")
        return d.normalize() if pd.notna(d) else None
    if re.match(r"^\d{4}-\d{2}-\d{2}", txt):
        d = pd.to_datetime(txt, errors="coerce")
    else:
        d = pd.to_datetime(txt, dayfirst=True, errors="coerce")
    if pd.isna(d):
        return None
    if getattr(d, "tzinfo", None) is not None:
        d = d.tz_convert("Asia/Singapore").tz_localize(None)
    return d.normalize()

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
        for _ in range(4):
            await page.mouse.wheel(0, 1000)
            await page.wait_for_timeout(350)
        if wait_for:
            try:
                await page.wait_for_function(
                    "t => document.body && document.body.innerText.toLowerCase().includes(t.toLowerCase())",
                    arg=wait_for, timeout=25_000
                )
            except Exception:
                pass
        await page.wait_for_timeout(4000)
        if actions:
            await actions(page)
        html = await page.content()
        txt = clean(await page.inner_text("body"))
        await br.close()

    DIAG.append(dict(src=note, how="browser", code=code, bytes=len(html), sample=txt[:80]))
    return html, txt, captured

DATE_KEYS = {
    "date", "navdate", "pricedate", "valuationdate", "asofdate", "showdate",
    "x", "timestamp", "time", "datetime", "tradedate", "tradingdate", "t",
    "nav_date", "price_date", "asof", "ason"
}
PRICE_KEYS = {
    "nav", "navprice", "bidprice", "bid", "price", "unitprice", "value",
    "y", "close", "closeprice", "last", "lastprice", "c", "nav_price",
    "latestnav", "adjclose"
}

def walk_json_series(obj):
    """Extract (date, nav) pairs from nested JSON APIs, OHLCV arrays, and TradingView UDF payloads."""
    out = {}
    def _walk(x):
        if isinstance(x, list):
            if len(x) >= 2 and isinstance(x[0], (int, float)) and x[0] > 1e9:
                day = epoch_to_day(x[0])
                if day is not None:
                    candidates = [x[4], x[1]] if len(x) >= 5 else [x[1]]
                    for cand in candidates:
                        val = num(cand)
                        if val is not None:
                            out[day] = val
                            return
            for i in x:
                _walk(i)
        elif isinstance(x, dict):
            lk = {str(k).lower(): v for k, v in x.items()}
            t_arr = next((lk[k] for k in ("t", "time", "timestamp", "date", "dates") if isinstance(lk.get(k), list)), None)
            c_arr = next((lk[k] for k in ("c", "close", "nav", "price", "value", "y") if isinstance(lk.get(k), list)), None)
            if t_arr is not None and c_arr is not None and len(t_arr) == len(c_arr):
                for ts, cl in zip(t_arr, c_arr):
                    d = parse_day(ts)
                    v = num(cl)
                    if d is not None and v is not None:
                        out[d] = v

            dt = None
            for k in DATE_KEYS:
                if k in lk and lk[k] is not None and not isinstance(lk[k], (list, dict)):
                    dt = parse_day(lk[k])
                    if dt is not None:
                        break
            pr = None
            for k in PRICE_KEYS:
                if k in lk and not isinstance(lk[k], (list, dict)):
                    pr = num(lk[k])
                    if pr is not None:
                        break
            if dt is not None and pr is not None:
                out[dt] = pr
            for v in x.values():
                _walk(v)
    _walk(obj)
    return pd.Series(out, dtype=float).sort_index()

def parse_html_date_nav_tables(html, row_filter=None):
    """Extract (date, nav) pairs from HTML pricing tables, optionally filtering by row text."""
    sp = BeautifulSoup(html, "lxml")
    out = {}
    for tr in sp.find_all("tr"):
        cells = [clean(c.get_text(" ")) for c in tr.find_all(["td", "th"])]
        if len(cells) < 2:
            continue
        row_str = " | ".join(cells)
        if row_filter and not re.search(row_filter, row_str, re.I):
            continue
        scan_cells = cells[1:] if row_filter else cells
        day, val = None, None
        for c in scan_cells:
            m_dt = re.search(r"\d{1,2}[-/\s](?:[A-Za-z]{3,9}|\d{1,2})[-/\s]\d{2,4}|\d{4}-\d{2}-\d{2}", c)
            if day is None and m_dt:
                day = parse_day(m_dt.group(0))
            if val is None and "%" not in c:
                for tok in c.split():
                    v = num(tok)
                    if v is not None:
                        val = v
                        break
        if day is not None and val is not None:
            out[day] = val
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
    if not s.empty:
        return s, "Eastspring SG"

    detail_url = "https://www.eastspring.com/sg/funddetails/eastspring-sgd-cash-fund-a/sg9999003511"
    _, txt_d, _ = asyncio.run(browser_fetch(detail_url, "Eastspring Detail", wait_for="NAV as of"))
    m_d = re.search(
        r"SGD\s*(1\.\d{3,6})\s+NAV\s+as\s+of\s+(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})",
        txt_d, re.I
    )
    if m_d:
        val, day = num(m_d.group(1)), parse_day(m_d.group(2))
        if val and day:
            return pd.Series({day: val}, dtype=float), "Eastspring SG (detail)"

    return pd.Series(dtype=float), "Eastspring SG"

def fetch_uobam():
    url = "https://www.uobam.com.sg/our-funds/allfunds.page"
    html, txt, _ = asyncio.run(browser_fetch(url, "UOBAM SG", wait_for="United SGD Money Market"))
    DIAG.append(dict(src="UOBAM snippet", how="text", code="-", bytes=len(txt),
                     sample=around(txt, r"United\s+SGD\s+Money\s+Market", 160)))

    s = parse_html_date_nav_tables(
        html,
        row_filter=r"united\s+sgd\s+money\s+market.*a1"
    )
    if s.empty:
        m = re.search(
            r"United\s+SGD\s+Money\s+Market\s+Fund\s*[-–]?\s*A1\s+SGD\s+Acc.{0,80}?"
            r"(1\.\d{3,6})\s*\((\d{1,2}\s+[A-Za-z]{3,9}\s+\d{2,4})\)",
            txt, re.I
        )
        if m:
            val, day = num(m.group(1)), parse_day(m.group(2))
            if val and day:
                s = pd.Series({day: val}, dtype=float)

    return s, "UOBAM SG"

def fetch_phillip():
    # POEMS Fund Finder (Phillip Securities retail portal) updates daily for ISIN SG9999005987 (symbol 534010)
    url = "https://www.poems.com.sg/fund-finder/phillip-money-market-fund-534010/"
    _, _, captured = asyncio.run(
        browser_fetch(url, "POEMS SG9999005987", wait_for="Close", sniff_json=True)
    )

    combined = pd.Series(dtype=float)
    xhr_urls = []
    for u, body in captured:
        ep = u.split("?")[0].split("/")[-1] or u[:60]
        xhr_urls.append(ep)
        if "ohlcv" in u.lower():
            DIAG.append(dict(src="POEMS Ohlcv payload", how="json", code=200,
                             bytes=len(body), sample=clean(body)[:120]))
        try:
            js = walk_json_series(json.loads(body))
            if not js.empty:
                combined = js.combine_first(combined)
        except Exception:
            pass

    DIAG.append(dict(src="POEMS XHRs", how="sniff", code="-", bytes=len(captured),
                     sample=" | ".join(dict.fromkeys(xhr_urls))[:110]))

    if not combined.empty:
        return combined.sort_index(), "POEMS (SG9999005987)"

    return pd.Series(dtype=float), "POEMS (SG9999005987)"

def fetch_lionglobal():
    url = "https://www.lionglobalinvestors.com/en/fund.html?officialNav=SGMM"
    html, txt, _ = asyncio.run(browser_fetch(url, "LionGlobal SG", wait_for="LATEST NAV"))
    DIAG.append(dict(src="LionGlobal snippet", how="text", code="-", bytes=len(txt),
                     sample=around(txt, r"LATEST NAV", 150)))

    s = parse_html_date_nav_tables(html)
    if s.empty:
        m = re.search(
            r"NAV\s+as\s+of\s+(\d{4}-\d{2}-\d{2}|\d{1,2}[-/\s][A-Za-z]{3}[-/\s]\d{2,4})\s+SGD\s+(1\.\d{3,6})",
            txt, re.I
        )
        if m:
            day, val = parse_day(m.group(1)), num(m.group(2))
            if day and val:
                s = pd.Series({day: val}, dtype=float)
    if not s.empty:
        return s, "LionGlobal SG"

    search_url = "https://www.lionglobalinvestors.com/en/fund-centre.html?&search=money"
    _, txt_s, _ = asyncio.run(browser_fetch(search_url, "LionGlobal Search", wait_for="Money Market"))
    m_s = re.search(
        r"LionGlobal\s+SGD\s+Money\s+Market\s+Fund\s+Class\s+A\s+SGD\s*\(Acc\).{0,160}?"
        r"SGD\s+(1\.\d{3,6}).{0,60}?(\d{4}-\d{2}-\d{2})",
        txt_s, re.I
    )
    if m_s:
        val, day = num(m_s.group(1)), parse_day(m_s.group(2))
        if val and day:
            return pd.Series({day: val}, dtype=float), "LionGlobal SG (search)"

    return pd.Series(dtype=float), "LionGlobal SG"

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
print(f"Cash Funds Daily NAV Extractor - Run at {run_ts}\n")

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

    # 2. Fetch daily NAV from confirmed fund-house / portal endpoint
    try:
        s_prov, src_prov = PROVIDER_FETCHERS[header]()
        if not s_prov.empty:
            combined = s_prov.combine_first(combined)
            fresh_series = s_prov.combine_first(fresh_series)
            primary_source = src_prov
            sources_used.append(f"{src_prov}[{len(s_prov)}]")
    except Exception as e:
        err_notes.append(f"{type(e).__name__}: {clean(str(e))[:100]}")

    combined = combined.sort_index()
    fresh_series = fresh_series.sort_index()

    if combined.empty:
        reason = " ; ".join(err_notes) or "no data returned"
        print(f"   !! FAILED ({reason})")
        latest_meta[header] = dict(
            nav=None, nav_date="", source="", captured_at_sgt=run_ts, status=f"FAILED: {reason}"
        )
        continue

    # Anchor-date verification when anchor date falls inside scraped range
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
if series:
    start = pd.Timestamp(START_DATE)
    if not existing_hist.empty:
        start = min(start, existing_hist.index.min())
    end = pd.Timestamp(END_DATE) if END_DATE else max(s.index.max() for s in series.values())

    days_asc = pd.date_range(start, end, freq="D")
    hist_out = pd.DataFrame(index=days_asc)
    for h in FUNDS:
        if h in series:
            s = series[h]
            hist_out[h] = s.reindex(s.index.union(days_asc)).ffill().reindex(days_asc)
        else:
            hist_out[h] = float("nan")

    hist_out = hist_out.sort_index(ascending=False)
    hist_out.index.name = "NAV date"
    hist_out.to_csv(history_path, float_format="%.6f")
    print(f"\nSaved {history_path}: {len(hist_out)} days ({hist_out.index.max().date()} newest -> {hist_out.index.min().date()} oldest)")

if DIAG:
    print("\n===== DIAGNOSTICS =====")
    print(pd.DataFrame(DIAG).to_string(index=False, max_colwidth=90))
