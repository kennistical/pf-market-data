# fetch_Prulink_NAV_DailyRates.py - GitHub Actions Edition (Spot NAV Valuation)
# Scrapes individual Prudential SG PRULink fund pages (G23:G28)
# Output: data/current/latest_prulink_nav.csv

import re
import sys
import asyncio
import subprocess
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

# Auto-install required third-party libraries (no requirements.txt needed)
subprocess.run(
    [sys.executable, "-m", "pip", "install", "-q",
     "playwright", "pandas"],
    check=True,
)

import pandas as pd

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SGT      = ZoneInfo("Asia/Singapore")
BASE_URL = "https://www.prudential.com.sg/en/products/wealth/ilp/prulink-funds/"
UA_STR   = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
XHDR     = {"Accept-Language": "en-SG,en;q=0.9"}

# (Excel cell, Workbook Fund Name, FSM Name, URL slug, Optional direct URL with citicode)
FUNDS = [
    ("G23", "PRULINK SINGAPORE CASH FUND",         "Prulink Singapore Cash",
     "prulink-singapore-cash-fund", ""),
    ("G24", "PRULINK SINGAPORE DYNAMIC BOND FUND", "Prulink Singapore Dynamic Bond Fd Acc SGD",
     "prulink-singapore-dynamic-bond-fund-accumulation",
     "https://www.prudential.com.sg/en/products/wealth/ilp/prulink-funds/prulink-singapore-dynamic-bond-fund-accumulation/?citicode=NFK2"),
    ("G25", "PRULINK AMERICA FUND",                "Prulink America Fd",
     "prulink-america-fund",
     "https://www.prudential.com.sg/en/products/wealth/ilp/prulink-funds/prulink-america-fund/?citicode=CXB1"),
    ("G26", "PRULINK ASIAN EQUITY FUND",           "Prulink Asian Equity",
     "prulink-asian-equity-fund", ""),
    ("G27", "PRULINK ASIAN INCOME FUND",           "Prulink Asian Income Fd",
     "prulink-asian-income-fund", ""),
    ("G28", "PRULINK GREATER CHINA FUND",          "Prulink Greater China Fund",
     "prulink-greater-china-fund", ""),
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
        return val if 0.05 <= val <= 500.0 else None
    except Exception:
        return None

def parse_date_str(s):
    if not s:
        return ""
    d = pd.to_datetime(str(s).strip(), dayfirst=True, errors="coerce")
    return d.strftime("%Y-%m-%d") if pd.notna(d) else clean(str(s))

def around(txt, pat, n=180):
    m = re.search(pat, txt, re.I)
    return clean(txt[max(0, m.start() - 20): m.start() + n]) if m else clean(txt)[:n]

def parse_fund_text(txt):
    """Extract (nav_date, bid_nav) from rendered Prudential fund page text."""
    # 1. Extract valuation date from the Prices card (fallback to any 'Updated as of' date)
    m_dt = (re.search(r"Prices\s+Updated as of\s+(\d{1,2}\s+[A-Za-z]+\s+\d{4})", txt, re.I) or
            re.search(r"Updated as of\s+(\d{1,2}\s+[A-Za-z]+\s+\d{4})", txt, re.I))
    nav_date = parse_date_str(m_dt.group(1)) if m_dt else ""

    # 2. Extract Bid price in SGD
    m_bid = re.search(
        r"Bid price\s*(?:S\$|SGD|\$)?\s*([\d,]+\.\d+)\s*([A-Z]{3})?",
        txt, re.I
    )
    if not m_bid:
        raise ValueError("Could not find 'Bid price' on rendered page")

    bid_val = num(m_bid.group(1))
    ccy = (m_bid.group(2) or "SGD").upper()
    if bid_val is None:
        raise ValueError(f"Parsed Bid price '{m_bid.group(1)}' out of valid range")
    if ccy != "SGD":
        raise ValueError(f"Non-SGD currency '{ccy}' detected on page")

    return nav_date, bid_val

async def scrape_all_funds():
    from playwright.async_api import async_playwright

    results = {}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        ctx = await browser.new_context(
            user_agent=UA_STR,
            locale="en-SG",
            timezone_id="Asia/Singapore",
            extra_http_headers=XHDR,
            viewport={"width": 1366, "height": 900},
        )
        page = await ctx.new_page()

        # Step 1: Visit PRULink directory page to harvest ?citicode= links
        discovered_by_slug = {}
        discovered_by_name = {}
        try:
            resp = await page.goto(BASE_URL, wait_until="domcontentloaded", timeout=60_000)
            status_code = resp.status if resp else "NO_RESP"
            await page.wait_for_timeout(4000)
            for _ in range(5):
                await page.mouse.wheel(0, 1200)
                await page.wait_for_timeout(400)

            links = await page.evaluate("""() => {
                return [...document.querySelectorAll('a[href]')]
                    .map(a => ({
                        href: a.href,
                        text: (a.innerText || a.textContent || '').trim()
                    }))
                    .filter(x => x.href.includes('/prulink-funds/') && x.href !== window.location.href);
            }""")

            DIAG.append(dict(
                step="Directory",
                code=status_code,
                url=BASE_URL,
                detail=f"Found {len(links)} fund links",
            ))

            for item in links:
                href = item["href"]
                txt_norm = norm(item["text"])
                m_slug = re.search(r"/prulink-funds/([^/?#]+)", href)
                slug_found = m_slug.group(1).lower() if m_slug else ""

                if slug_found:
                    existing = discovered_by_slug.get(slug_found, "")
                    if not existing or ("citicode=" in href and "citicode=" not in existing):
                        discovered_by_slug[slug_found] = href
                if txt_norm:
                    existing_n = discovered_by_name.get(txt_norm, "")
                    if not existing_n or ("citicode=" in href and "citicode=" not in existing_n):
                        discovered_by_name[txt_norm] = href

            if links:
                sample_urls = " | ".join(dict.fromkeys(x["href"] for x in links[:10]))
                DIAG.append(dict(
                    step="Discovered URLs",
                    code="-",
                    url="-",
                    detail=sample_urls[:300],
                ))
        except Exception as e:
            DIAG.append(dict(
                step="Directory",
                code="EXC",
                url=BASE_URL,
                detail=f"{type(e).__name__}: {clean(str(e))[:120]}",
            ))

        # Step 2: Visit each individual fund page and extract Bid price + date
        for cell, sheet_name, _, slug, direct_url in FUNDS:
            target_url = (
                direct_url
                or discovered_by_slug.get(slug)
                or discovered_by_name.get(norm(sheet_name))
                or f"{BASE_URL}{slug}/"
            )
            try:
                resp = await page.goto(target_url, wait_until="domcontentloaded", timeout=60_000)
                code = resp.status if resp else "NO_RESP"
                try:
                    await page.wait_for_function(
                        "() => document.body && document.body.innerText.toLowerCase().includes('bid price')",
                        timeout=25_000,
                    )
                except Exception:
                    pass
                await page.wait_for_timeout(1500)

                body_txt = clean(await page.inner_text("body"))
                DIAG.append(dict(
                    step=cell,
                    code=code,
                    url=target_url,
                    detail=around(body_txt, r"Prices|Bid price", 160),
                ))

                if code in (403, 404, 500, 502, 503):
                    raise RuntimeError(f"HTTP {code} on fund page")

                nav_date, bid_val = parse_fund_text(body_txt)
                results[cell] = dict(
                    nav_date=nav_date,
                    bid_nav=bid_val,
                    source="Prudential SG",
                    status="OK",
                )
                LOG.append(f"  OK      {cell} ({sheet_name}): {bid_val} SGD (as of {nav_date or 'N/A'})")
            except Exception as e:
                msg = f"{type(e).__name__}: {clean(str(e))[:120]}"
                results[cell] = dict(
                    nav_date="",
                    bid_nav=None,
                    source="",
                    status=f"FAILED: {msg}",
                )
                LOG.append(f"  FAILED  {cell} ({sheet_name}): {msg}")

        await browser.close()
    return results

# ================================================================= RUN ALL ===
results_map = asyncio.run(scrape_all_funds())
run_ts_full = now_sgt().strftime("%Y-%m-%d %H:%M:%S SGT")

records = []
for cell, sheet_name, fsm_name, _, _ in FUNDS:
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
    print(pd.DataFrame(DIAG).to_string(index=False, max_colwidth=110))
