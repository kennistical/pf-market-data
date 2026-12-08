# fetch_Prulink_NAV_DailyRates.py - GitHub Actions Edition (Spot NAV Valuation)
# Refactored from Colab v4: 6 PRULink funds -> Investment Portfolio G23:G28
# Primary Source : Prudential SG official PRULink pricing page
# Fallback Source: FSMOne SG daily prices (with lookback & stealth Playwright)
# Output         : data/current/latest_prulink_nav.csv

import re
import io
import sys
import json
import time
import asyncio
import subprocess
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

# Auto-install required third-party libraries (no requirements.txt needed)
subprocess.run(
    [sys.executable, "-m", "pip", "install", "-q",
     "beautifulsoup4", "lxml", "playwright", "curl_cffi", "requests", "pandas"],
    check=True,
)

import requests
import pandas as pd
from bs4 import BeautifulSoup

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SGT           = ZoneInfo("Asia/Singapore")
HOUSE         = "Prudential Assurance (Singapore)"
NAV_DATE      = ""   # "" = latest available (steps back up to LOOKBACK_DAYS)
LOOKBACK_DAYS = 7
TIMEOUT       = 30

PRU_URL = "https://pruaccess.prudential.com.sg/prulinkfund/viewFundPricing.do"
FSM_URL = "https://www.fsmone.com.sg/funds/daily-prices"

UA_STR = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
XHDR = {"Accept-Language": "en-SG,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
UA = {"User-Agent": UA_STR, **XHDR}

# Exact sequence matching Investment Portfolio G23:G28
FUNDS = [
    ("G23", "PRULINK SINGAPORE CASH FUND",         "Prulink Singapore Cash"),
    ("G24", "PRULINK SINGAPORE DYNAMIC BOND FUND", "Prulink Singapore Dynamic Bond Fd Acc SGD"),
    ("G25", "PRULINK AMERICA FUND",                "Prulink America Fd"),
    ("G26", "PRULINK ASIAN EQUITY FUND",           "Prulink Asian Equity"),
    ("G27", "PRULINK ASIAN INCOME FUND",           "Prulink Asian Income Fd"),
    ("G28", "PRULINK GREATER CHINA FUND",          "Prulink Greater China Fund"),
]

LOG, DIAG = [], []

def now_sgt():
    return datetime.now(SGT)

def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()

def norm(s):
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s or "")).strip().lower()

def num(v):
    if v is None:
        return None
    t = re.sub(r"[^\d.-]", "", str(v).replace(",", "").strip())
    try:
        val = float(t)
        return val if 0.05 <= val <= 100.0 else None
    except Exception:
        return None

def parse_date_str(s):
    if not s:
        return ""
    d = pd.to_datetime(str(s).strip(), dayfirst=True, errors="coerce")
    return d.strftime("%Y-%m-%d") if pd.notna(d) else clean(str(s))

# ============================================== ROUTE 1: PRUDENTIAL SG DIRECT ===
def fetch_prudential():
    """Fetch official PRULink Bid Prices directly from Prudential Singapore."""
    html, how = None, ""

    # Attempt 1: curl_cffi with Chrome TLS fingerprint
    try:
        from curl_cffi import requests as creq
        for imp in ("chrome", "chrome124", "safari17_0"):
            try:
                r = creq.get(PRU_URL, impersonate=imp, timeout=TIMEOUT, headers=XHDR)
                DIAG.append(dict(src="Prudential SG", how=f"curl_cffi/{imp}",
                                 code=r.status_code, bytes=len(r.text),
                                 sample=clean(BeautifulSoup(r.text, "lxml").get_text(" "))[:80]))
                if r.status_code == 200 and "prulink" in r.text.lower():
                    html, how = r.text, f"Prudential SG ({imp})"
                    break
            except Exception as e:
                DIAG.append(dict(src="Prudential SG", how=f"curl_cffi/{imp}",
                                 code="EXC", bytes=0, sample=type(e).__name__))
    except ImportError:
        pass

    # Attempt 2: Standard requests
    if not html:
        try:
            r = requests.get(PRU_URL, headers=UA, timeout=TIMEOUT)
            DIAG.append(dict(src="Prudential SG", how="requests",
                             code=r.status_code, bytes=len(r.text),
                             sample=clean(BeautifulSoup(r.text, "lxml").get_text(" "))[:80]))
            if r.status_code == 200 and "prulink" in r.text.lower():
                html, how = r.text, "Prudential SG (http)"
        except Exception as e:
            DIAG.append(dict(src="Prudential SG", how="requests",
                             code="EXC", bytes=0, sample=type(e).__name__))

    # Attempt 3: Headless Chromium
    if not html:
        from playwright.async_api import async_playwright
        async def _pru_browser():
            async with async_playwright() as p:
                br = await p.chromium.launch(args=[
                    "--no-sandbox", "--disable-dev-shm-usage",
                    "--disable-blink-features=AutomationControlled"
                ])
                ctx = await br.new_context(user_agent=UA_STR, locale="en-SG",
                                           timezone_id="Asia/Singapore",
                                           extra_http_headers=XHDR)
                page = await ctx.new_page()
                await page.goto(PRU_URL, wait_until="domcontentloaded", timeout=60_000)
                await page.wait_for_timeout(4000)
                content = await page.content()
                await br.close()
                return content
        content = asyncio.run(_pru_browser())
        DIAG.append(dict(src="Prudential SG", how="browser", code="-",
                         bytes=len(content),
                         sample=clean(BeautifulSoup(content, "lxml").get_text(" "))[:80]))
        if "prulink" in content.lower():
            html, how = content, "Prudential SG (browser)"

    if not html:
        raise RuntimeError("Could not retrieve Prudential SG fund pricing page")

    sp = BeautifulSoup(html, "lxml")
    full_txt = clean(sp.get_text(" "))

    # Extract page-level pricing date if shown (e.g., "as at 07 Dec 2026" or "07/12/2026")
    page_dt = ""
    m_dt = re.search(
        r"(?:as at|as of|pricing date|valuation date)\s*:?\s*"
        r"(\d{1,2}[\s/-](?:[A-Za-z]{3,9}|\d{1,2})[\s/-]\d{4})",
        full_txt, re.I
    )
    if m_dt:
        page_dt = parse_date_str(m_dt.group(1))

    # Parse HTML tables for fund rows
    found = {}
    for tr in sp.find_all("tr"):
        cells = [clean(c.get_text(" ")) for c in tr.find_all(["td", "th"])]
        if len(cells) < 2:
            continue
        row_norm = norm(cells[0])
        if "prulink" not in row_norm:
            continue

        # Extract numeric prices and any row-specific date from remaining cells
        prices = []
        row_dt = page_dt
        for c in cells[1:]:
            if re.search(r"\d{1,2}[\s/-](?:[A-Za-z]{3,9}|\d{1,2})[\s/-]\d{4}", c):
                parsed = parse_date_str(c)
                if parsed:
                    row_dt = parsed
            v = num(c)
            if v is not None:
                prices.append(v)

        if prices:
            # First price / minimum of Bid-Offer pair corresponds to Bid Price (NAV)
            bid_val = min(prices[:2]) if len(prices) >= 2 else prices[0]
            found[row_norm] = (row_dt, bid_val)

    if not found:
        raise ValueError("Prudential SG page loaded, but 0 PRULink fund rows parsed")

    results = {}
    for cell, sheet_name, _ in FUNDS:
        target = norm(sheet_name)
        hit = found.get(target)
        if not hit:
            # Prefix / substring match fallback
            matches = [v for k, v in found.items() if target in k or k in target]
            if len(matches) == 1:
                hit = matches[0]
        if hit:
            results[cell] = dict(nav_date=hit[0], bid_nav=hit[1],
                                 source=how, status="OK")

    LOG.append(f"  OK      {how}: matched {len(results)}/{len(FUNDS)} funds")
    return results

# ============================================== ROUTE 2: FSMONE SG FALLBACK ===
def to_day(ms):
    return pd.to_datetime(int(ms), unit="ms", utc=True).tz_convert("Asia/Singapore").tz_localize(None).normalize()

def _day(v):
    if isinstance(v, (int, float)) and v > 1e11:
        return to_day(v)
    if isinstance(v, str):
        d = pd.to_datetime(v, dayfirst=True, errors="coerce")
        if pd.notna(d):
            return d.normalize()
    return None

def fsm_price_rows(data):
    rows = []
    def walk(x):
        if isinstance(x, list):
            for i in x:
                walk(i)
        elif isinstance(x, dict):
            nm = next((x[k] for k in ("fundName", "name", "fundNameDisplay", "fundDesc")
                       if isinstance(x.get(k), str)), "")
            pr = next((num(x[k]) for k in ("bidPrice", "bid", "navPrice", "nav", "unitPrice", "price", "offerPrice")
                       if num(x.get(k)) is not None), None)
            dt = next((_day(x[k]) for k in ("showDate", "navDate", "priceDate", "valuationDate", "date")
                       if _day(x.get(k)) is not None), None)
            if nm and pr is not None and dt is not None:
                rows.append((nm, dt, pr))
            else:
                for v in x.values():
                    walk(v)
    walk(data)
    return rows

def fsm_match(site, key):
    hit = site.get(key)
    if hit and len(hit) == 1:
        return hit[0], "exact"
    c = [v[0] for k, v in site.items() if len(v) == 1 and (k.startswith(key) or key.startswith(k))]
    if len(c) == 1:
        return c[0], "prefix"
    return None, ("ambiguous" if hit or len(c) > 1 else "not found")

async def _fsm_scrape():
    from playwright.async_api import async_playwright
    store = {"calls": [], "log": []}

    async def on_resp(r):
        try:
            if r.request.resource_type in ("xhr", "fetch") and "/rest/" in r.url:
                body = await r.text()
                store["calls"].append((r.url, body))
                store["log"].append((r.request.method, r.url, r.status, len(body)))
        except Exception:
            pass

    async def open_options(page, idx):
        await page.locator(".selectize-control").nth(idx).locator(".selectize-input").click()
        await page.wait_for_timeout(900)

    async def click_option(page, text):
        pat = re.compile(r"^\s*" + r"\s+".join(map(re.escape, text.split())) + r"\s*$", re.I)
        await page.locator(".selectize-dropdown:visible .option").filter(has_text=pat).first.click()
        await page.wait_for_timeout(1500)

    async def dismiss(page):
        loc = page.locator(".sweet-alert.visible")
        if not await loc.count():
            return None
        msg = None
        try:
            msg = clean(await loc.first.inner_text())
        except Exception:
            pass
        try:
            await page.locator(".sweet-alert.visible button.confirm").first.click(timeout=3000)
        except Exception:
            await page.keyboard.press("Enter")
        await page.wait_for_timeout(700)
        return msg

    async def tag_date_input(page):
        return await page.evaluate("""() => {
            const els = [...document.querySelectorAll('input')]
                .filter(e => e.type !== 'hidden' && e.offsetParent !== null && !e.closest('.selectize-control'));
            const pick = els.find(e => e.hasAttribute('uib-datepicker-popup') || e.hasAttribute('datepicker-popup')
                || /date/i.test((e.getAttribute('ng-model')||'') + (e.getAttribute('placeholder')||'') + (e.className||''))) || els[0];
            if (pick) pick.setAttribute('data-navdate', '1');
            return !!pick;
        }""")

    async def type_date(page, d):
        inp = page.locator("[data-navdate='1']").first
        await inp.click()
        await page.keyboard.press("Control+A")
        await inp.type(d.strftime("%d %b %Y"), delay=40)
        await inp.press("Tab")
        await page.wait_for_timeout(500)
        return await inp.input_value()

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=[
            "--no-sandbox", "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled"
        ])
        ctx = await browser.new_context(
            user_agent=UA_STR, locale="en-SG", timezone_id="Asia/Singapore",
            extra_http_headers=XHDR, viewport={"width": 1400, "height": 1000}
        )
        page = await ctx.new_page()
        page.on("response", on_resp)
        resp = await page.goto(FSM_URL, wait_until="domcontentloaded", timeout=60_000)
        status_code = resp.status if resp else "NO_RESP"
        await page.wait_for_timeout(4000)

        body_preview = clean(await page.inner_text("body"))[:100]
        DIAG.append(dict(src="FSMOne SG", how="browser", code=status_code,
                         bytes=len(body_preview), sample=body_preview))

        if status_code in (403, 429) or "access denied" in body_preview.lower():
            await browser.close()
            raise RuntimeError(f"FSMOne SG blocked cloud IP (HTTP {status_code})")

        await open_options(page, 0)
        await page.keyboard.type(HOUSE[:14], delay=60)
        await page.wait_for_timeout(1200)
        await click_option(page, HOUSE)
        if not await tag_date_input(page):
            await browser.close()
            raise RuntimeError("FSMOne NAV date input not found (likely blocked/changed)")
        await open_options(page, 1)
        await click_option(page, "All")

        today = pd.Timestamp.now(tz="Asia/Singapore").tz_localize(None).normalize()
        tries = [pd.Timestamp(NAV_DATE)] if NAV_DATE else [today - pd.Timedelta(days=i) for i in range(LOOKBACK_DAYS + 1)]
        rows = []

        for t in tries:
            await dismiss(page)
            store["calls"].clear()
            store["log"].clear()
            await type_date(page, t)
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(300)
            await page.evaluate("""() => {
                const b = Array.from(document.querySelectorAll('button'))
                    .find(x => /^\\s*display\\s*$/i.test(x.textContent));
                if (b && !b.disabled) b.click();
            }""")
            for _ in range(16):
                await page.wait_for_timeout(500)
                best = []
                for _, body in store["calls"]:
                    try:
                        rr = fsm_price_rows(json.loads(body))
                        if len(rr) > len(best):
                            best = rr
                    except Exception:
                        pass
                if best:
                    rows = best
                    break
                if await page.locator(".sweet-alert.visible").count():
                    break
            await dismiss(page)
            if rows:
                break

        await browser.close()
        return rows

def fetch_fsmone():
    rows = asyncio.run(_fsm_scrape())
    if not rows:
        raise ValueError("FSMOne returned 0 fund rows across lookback window")

    site = {}
    for n, dt, p in rows:
        site.setdefault(norm(n), []).append((dt, p))

    results = {}
    for cell, _, fsm_name in FUNDS:
        hit, how = fsm_match(site, norm(fsm_name))
        if hit:
            results[cell] = dict(nav_date=hit[0].strftime("%Y-%m-%d"), bid_nav=hit[1],
                                 source=f"FSMOne SG ({how})", status="OK")

    LOG.append(f"  OK      FSMOne SG: matched {len(results)}/{len(FUNDS)} funds")
    return results

# ================================================================= RUN ALL ===
results_map = {}

try:
    results_map.update(fetch_prudential())
except Exception as e:
    LOG.append(f"  FAILED  Prudential SG: {type(e).__name__}: {clean(str(e))[:120]}")

# Only call FSMOne fallback if any funds are still missing
missing_cells = [c for c, _, _ in FUNDS if c not in results_map]
if missing_cells:
    try:
        fsm_res = fetch_fsmone()
        for c in missing_cells:
            if c in fsm_res:
                results_map[c] = fsm_res[c]
    except Exception as e:
        LOG.append(f"  FAILED  FSMOne SG: {type(e).__name__}: {clean(str(e))[:120]}")

run_ts_full = now_sgt().strftime("%Y-%m-%d %H:%M:%S SGT")
err_summary = " ; ".join([l.strip() for l in LOG if "FAILED" in l]) or "No data returned"

records = []
for cell, sheet_name, fsm_name in FUNDS:
    if cell in results_map:
        r = results_map[cell]
        records.append(dict(
            cell=cell,
            fund_name=sheet_name,
            fsm_name=fsm_name,
            bid_nav=r["bid_nav"],
            nav_date=r["nav_date"],
            source=r["source"],
            captured_at_sgt=run_ts_full,
            status=r["status"],
        ))
    else:
        records.append(dict(
            cell=cell,
            fund_name=sheet_name,
            fsm_name=fsm_name,
            bid_nav=None,
            nav_date="",
            source="",
            captured_at_sgt=run_ts_full,
            status=f"FAILED: {err_summary}",
        ))

latest_df = pd.DataFrame(records)

# ============================================================== SAVE CSV ===
data_dir = Path("data") / "current"
data_dir.mkdir(parents=True, exist_ok=True)
latest_path = data_dir / "latest_prulink_nav.csv"

# Preserve prior valid NAVs & timestamps if any fund failed today
if latest_path.exists():
    prev_df = pd.read_csv(latest_path).set_index("cell")
    for idx, r_data in latest_df.iterrows():
        c_id = r_data["cell"]
        if not str(r_data["status"]).startswith("OK") and c_id in prev_df.index:
            prev_row = prev_df.loc[c_id]
            if pd.notna(prev_row["bid_nav"]):
                latest_df.at[idx, "bid_nav"]         = prev_row["bid_nav"]
                latest_df.at[idx, "nav_date"]        = prev_row["nav_date"]
                latest_df.at[idx, "source"]          = prev_row["source"]
                latest_df.at[idx, "captured_at_sgt"] = prev_row["captured_at_sgt"]
                latest_df.at[idx, "status"]          = f"STALE (kept prior) | {r_data['status']}"

latest_df.to_csv(latest_path, index=False)

ok_count = latest_df.status.str.startswith("OK").sum()
print("\n".join(LOG))
print(f"\nPRULink NAV Extractor (GitHub Actions) - {ok_count} of {len(FUNDS)} funds OK at {run_ts_full}")
pd.set_option("display.max_colwidth", 90)
print(latest_df[["cell", "fund_name", "bid_nav", "nav_date", "source", "status"]].to_string(index=False))

if DIAG:
    print("\n===== DIAGNOSTICS =====")
    print(pd.DataFrame(DIAG).to_string(index=False, max_colwidth=90))
