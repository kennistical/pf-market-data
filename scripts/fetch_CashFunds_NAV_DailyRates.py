# fetch_CashFunds_NAV_DailyRates.py
# Collects daily NAVs for 5 SGD cash & money market funds and maintains:
#   1. data/current/Cash_Funds_Historical_NAV.csv : Latest spot NAV snapshot (C:G order)
#   2. data/history/Cash_Funds_NAV.csv            : Merged bootstrap + live history (newest first)
# Reads (never modifies or deletes) audited bootstrap at:
#   data/bootstrap/Cash_Funds_NAV.csv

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
BOOTSTRAP_START_DATE = "2022-01-01"
BOOTSTRAP_END_DATE   = "2026-12-08"
END_DATE             = ""             # "" = latest available date (at least BOOTSTRAP_END_DATE)
STRICT_CHECK         = True           # True = reject column if anchor-date NAV mismatches sheet
CHECK_TOL            = 1e-3           # Tolerance for 3-dp / 4-dp vs 6-dp source rounding
TIMEOUT              = 30

HISTORY_COLUMNS = [
    "NAV date",
    "Fullerton SGD Cash Fund A",
    "Eastspring Cash A Fund",
    "United SGD Money Market A1",
    "Philip Money Market SGD",
    "LionGlobal SGD Money Market A",
]

FUND_COLS = HISTORY_COLUMNS[1:]

# Sheet header : (Target Excel Col, ISIN, (anchor_date, anchor_nav))
FUNDS = {
    "Fullerton SGD Cash Fund A":     ("C", "SG9999005961", ("2026-10-30", 1.23488)),
    "Eastspring Cash A Fund":        ("D", "SG9999003511", ("2026-10-29", 1.230319)),
    "United SGD Money Market A1":    ("E", "SGXZ56370984", ("2026-10-29", 1.1258)),
    "Philip Money Market SGD":       ("F", "SG9999005987", ("2026-10-30", 1.357)),
    "LionGlobal SGD Money Market A": ("G", "SG9999002760", ("2026-10-29", 1.5052)),
}

KNOWN_CORRECTIONS = {
    ("2025-09-01", "LionGlobal SGD Money Market A"): 1.480700,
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
    """Parse numeric SGD cash/money-market NAVs within [0.50, 10.00]."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        if pd.isna(v):
            return None
        val = float(v)
        return val if 0.50 <= val <= 10.00 else None
    s = str(v).strip()
    if not s or s.lower() in {"nan", "none", "null", "na", "n/a", "#n/a", "#na", "#value!", "#ref!", "-", "—"}:
        return None
    t = re.sub(r"[^\d.-]", "", s.replace(",", ""))
    if not t or t in {".", "-", "-."}:
        return None
    try:
        val = float(t)
        return val if 0.50 <= val <= 10.00 else None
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
        if pd.isna(s):
            return None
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


def _match_column_name(raw_columns, target_col: str):
    """Find matching column in CSV ignoring surrounding whitespace and case."""
    norm_target = re.sub(r"\s+", " ", target_col).strip().lower()
    for c in raw_columns:
        if re.sub(r"\s+", " ", str(c)).strip().lower() == norm_target:
            return c
    return None


def load_nav_table(csv_path: Path, label: str) -> pd.DataFrame:
    """Load a NAV CSV into a date-indexed DataFrame with exact 6-column schema, deduplicated."""
    empty = pd.DataFrame(columns=FUND_COLS, dtype=float)
    empty.index = pd.DatetimeIndex([], name="NAV date")
    if not csv_path.exists():
        print(f"[INFO] {label} not found at {csv_path}")
        return empty

    raw = pd.read_csv(csv_path, dtype=str, encoding="utf-8-sig")
    if raw.empty:
        print(f"[INFO] {label} at {csv_path} is empty")
        return empty

    date_col = _match_column_name(raw.columns, "NAV date") or raw.columns[0]
    parsed_days = raw[date_col].apply(parse_day)
    valid_mask = parsed_days.notna().to_numpy()
    dropped = int((~valid_mask).sum())
    if dropped:
        print(f"[WARN] {label}: dropped {dropped} rows with invalid/missing NAV date")

    clean_index = pd.DatetimeIndex(parsed_days.to_numpy()[valid_mask], name="NAV date")
    work = pd.DataFrame(index=clean_index, columns=FUND_COLS, dtype=float)

    for col in FUND_COLS:
        matched_col = _match_column_name(raw.columns, col)
        if matched_col is not None:
            sub_vals = raw[matched_col].to_numpy()[valid_mask]
            parsed_nums = [num(v) for v in sub_vals]
            work[col] = pd.to_numeric(pd.Series(parsed_nums, index=clean_index), errors="coerce")
        else:
            work[col] = float("nan")

    # Deduplicate by NAV date without letting blanks/NaNs overwrite valid floats
    if work.index.duplicated().any():
        dup_cnt = int(work.index.duplicated().sum())
        print(f"[INFO] {label}: consolidating {dup_cnt} duplicate NAV date rows")
        dedup_rows = {}
        for dt_val, grp in work.groupby(level=0, sort=True):
            consolidated = {}
            for col in FUND_COLS:
                s_vals = grp[col].dropna()
                consolidated[col] = float(s_vals.iloc[-1]) if not s_vals.empty else float("nan")
            dedup_rows[dt_val] = consolidated
        work = pd.DataFrame.from_dict(dedup_rows, orient="index")[FUND_COLS]
        work.index = pd.DatetimeIndex(work.index, name="NAV date")

    work = work.sort_index()
    non_null_counts = {c: int(work[c].notna().sum()) for c in FUND_COLS}
    print(f"[OK] Loaded {label} ({csv_path}): {len(work)} rows ({work.index.min().date()} .. {work.index.max().date()})")
    print(f"     Columns found: {list(raw.columns)}")
    print(f"     Non-null counts: {non_null_counts}")
    if sum(non_null_counts.values()) == 0 and len(raw) > 0:
        print(f"     [DEBUG] Sample row 0 raw values: {raw.iloc[0].to_dict()}")
    return work


def merge_non_null_frames(base_df: pd.DataFrame, incoming_df: pd.DataFrame) -> pd.DataFrame:
    """Merge incoming_df onto base_df on NAV date, never replacing valid NAVs with NaN."""
    all_idx = base_df.index.union(incoming_df.index).sort_values()
    merged = base_df.reindex(all_idx)
    inc_aligned = incoming_df.reindex(all_idx)

    for col in FUND_COLS:
        if col not in merged.columns:
            merged[col] = float("nan")
        if col in inc_aligned.columns:
            inc_col = pd.to_numeric(inc_aligned[col], errors="coerce")
            mask = inc_col.notna()
            merged.loc[mask, col] = inc_col.loc[mask]

    merged.index.name = "NAV date"
    return merged


def write_text_if_changed(path: Path, new_text: str) -> bool:
    """Write UTF-8 text only when content differs from existing file on disk."""
    if path.exists():
        old_text = path.read_text(encoding="utf-8")
        if old_text == new_text:
            print(f"[UNCHANGED] {path} (no diff; skipping write)")
            return False
    path.write_text(new_text, encoding="utf-8", newline="\n")
    print(f"[UPDATED] {path}")
    return True


def format_history_csv(df_desc: pd.DataFrame) -> str:
    """Render reverse-chronological historical DataFrame to exact 6-column CSV string."""
    out = df_desc.reindex(columns=FUND_COLS).copy()
    out.index = pd.DatetimeIndex(out.index).strftime("%Y-%m-%d")
    out.index.name = "NAV date"

    lines = [",".join(HISTORY_COLUMNS)]
    for dt_str, row in out.iterrows():
        formatted_vals = []
        for col in FUND_COLS:
            v = row[col]
            if pd.isna(v):
                formatted_vals.append("")
            else:
                formatted_vals.append(f"{float(v):.6f}")
        lines.append(f"{dt_str}," + ",".join(formatted_vals))
    return "\n".join(lines) + "\n"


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
            elif len(x) >= 2 and isinstance(x[0], str):
                day = parse_day(x[0])
                if day is not None:
                    for cand in x[1:]:
                        if isinstance(cand, str) and "%" in cand:
                            continue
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
                if isinstance(v, str) and "<tr" in v.lower():
                    html_s = parse_html_date_nav_tables(v)
                    for h_dt, h_val in html_s.items():
                        out[h_dt] = float(h_val)
                else:
                    _walk(v)

    _walk(obj)
    return pd.Series(out, dtype=float).sort_index()


def parse_html_date_nav_tables(html, row_filter=None):
    """Extract (date, nav) pairs from HTML pricing tables or ARIA grid rows, optionally filtering by row text."""
    sp = BeautifulSoup(html, "lxml")
    out = {}
    row_nodes = sp.find_all("tr") + sp.find_all(attrs={"role": "row"})
    for tr in row_nodes:
        cell_nodes = tr.find_all(["td", "th"]) or tr.find_all(attrs={"role": ["cell", "gridcell", "columnheader"]})
        cells = [clean(c.get_text(" ")) for c in cell_nodes]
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


def _pick_fullerton_poems_href(links):
    """Select the best POEMS fund-finder detail URL for Fullerton SGD Cash Fund Class A (SG9999005961)."""
    best_score = -1
    best_href = None
    for item in links:
        href = (item.get("href") or "").strip()
        txt = re.sub(r"\s+", " ", item.get("text") or "").strip()
        blob = f"{href} {txt}".lower()
        if "/fund-finder/" not in href.lower():
            continue
        if href.rstrip("/").lower().endswith("/fund-finder"):
            continue
        if "fullerton" not in blob:
            continue
        if any(bad in blob for bad in ("usd", "class b", "class-b", "class c", "class-c", "rmb", "aud", "eur")):
            continue
        score = 0
        if "sg9999005961" in blob:
            score += 10
        if "cash fund" in blob or "cash-fund" in blob:
            score += 5
        if "sgd" in blob:
            score += 3
        if re.search(r"\bclass[\s-]*a\b|\ba[\s-]*sgd\b", blob):
            score += 4
        if score > best_score:
            best_score = score
            best_href = href
    return best_href


# ============================================= INDIVIDUAL PROVIDER ADAPTERS ===
def fetch_fullerton():
    # 1. Try Fullerton official page first (works on non-datacenter IPs; returns 403 WAF on GH Actions)
    url = "https://www.fullertonfund.com/fund/fullerton-sgd-cash-fund-a/"
    try:
        html = http_get(url, "Fullerton SG")
        s = parse_html_date_nav_tables(html)
        if not s.empty:
            return s, "Fullerton SG (http)"
    except Exception:
        pass

    # 2. Fallback to POEMS Fund Finder (accessible from GitHub Actions; exposes Detail + OHLCV XHRs)
    finder_url = "https://www.poems.com.sg/fund-finder/"

    async def _poems_fullerton_actions(page):
        try:
            await page.wait_for_load_state("networkidle", timeout=12_000)
        except Exception:
            pass

        async def _find_target_href():
            links = await page.evaluate("""() => Array.from(document.querySelectorAll('a[href]')).map(a => ({
                href: a.href || '',
                text: (a.innerText || a.textContent || '')
            }))""")
            return _pick_fullerton_poems_href(links)

        target_href = await _find_target_href()
        if not target_href:
            search_sel = (
                "input[type='search'], input[placeholder*='Search' i], "
                "input[placeholder*='Fund' i], input[placeholder*='ISIN' i], "
                "main input[type='text'], [role='main'] input[type='text']"
            )
            inp = page.locator(search_sel).first
            if await inp.count() > 0:
                for query_term in ("SG9999005961", "Fullerton SGD Cash Fund"):
                    try:
                        await inp.click(timeout=3000)
                        await inp.fill("")
                        await inp.fill(query_term)
                        await page.keyboard.press("Enter")
                        await page.wait_for_timeout(3000)
                        target_href = await _find_target_href()
                        if target_href:
                            break
                    except Exception:
                        pass

        if target_href:
            await page.goto(target_href, wait_until="domcontentloaded", timeout=60_000)
            for _ in range(4):
                await page.mouse.wheel(0, 1000)
                await page.wait_for_timeout(350)
            try:
                await page.wait_for_function(
                    "t => document.body && document.body.innerText.toLowerCase().includes(t.toLowerCase())",
                    arg="Close", timeout=20_000
                )
            except Exception:
                pass
            await page.wait_for_timeout(4000)
        else:
            # Click matching row directly if rendered as an SPA button/row without <a href>
            row_loc = page.locator("text=/Fullerton SGD Cash Fund.*Class A|SG9999005961/i").first
            if await row_loc.count() > 0:
                try:
                    await row_loc.click(timeout=5000)
                    await page.wait_for_timeout(5000)
                except Exception:
                    pass

    html, txt, captured = asyncio.run(
        browser_fetch(finder_url, "POEMS SG9999005961", wait_for="Fund", sniff_json=True, actions=_poems_fullerton_actions)
    )

    combined = pd.Series(dtype=float)
    xhr_urls = []
    for u, body in captured:
        ep = u.split("?")[0].split("/")[-1] or u[:60]
        xhr_urls.append(ep)
        if "ohlcv" in u.lower():
            DIAG.append(dict(src="POEMS Fullerton Ohlcv", how="json", code=200,
                             bytes=len(body), sample=clean(body)[:120]))
        try:
            js = walk_json_series(json.loads(body))
            if not js.empty:
                combined = js.combine_first(combined)
        except Exception:
            pass

    DIAG.append(dict(src="POEMS Fullerton XHRs", how="sniff", code="-", bytes=len(captured),
                     sample=" | ".join(dict.fromkeys(xhr_urls))[:110]))
    DIAG.append(dict(src="POEMS Fullerton text", how="text", code="-", bytes=len(txt),
                     sample=around(txt, r"Fullerton\s+SGD\s+Cash", 160)))

    if not combined.empty:
        return combined.sort_index(), "POEMS (SG9999005961)"

    s_tbl = parse_html_date_nav_tables(html, row_filter=r"fullerton\s+sgd\s+cash.*class\s*a|sg9999005961")
    if not s_tbl.empty:
        return s_tbl, "POEMS (SG9999005961)"

    return pd.Series(dtype=float), "POEMS (SG9999005961)"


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
bootstrap_path = Path("data") / "bootstrap" / "Cash_Funds_NAV.csv"
current_dir    = Path("data") / "current"
history_dir    = Path("data") / "history"
current_dir.mkdir(parents=True, exist_ok=True)
history_dir.mkdir(parents=True, exist_ok=True)

current_path = current_dir / "Cash_Funds_Historical_NAV.csv"
history_path = history_dir / "Cash_Funds_NAV.csv"

run_ts = now_sgt().strftime("%Y-%m-%d %H:%M:%S SGT")
print(f"Cash Funds Daily & Historical NAV Extractor - Run at {run_ts}\n")

# 1. Load audited bootstrap (read-only; never deleted or modified) and existing history
bootstrap_df = load_nav_table(bootstrap_path, "Bootstrap")
existing_hist = load_nav_table(history_path, "Existing History")

# Merge existing history onto bootstrap first, preserving all valid non-null entries
base_hist = merge_non_null_frames(bootstrap_df, existing_hist)

# 2. Scrape latest NAVs per fund and merge valid points into base_hist
valid_funds = {}
latest_meta = {}

for header, (excel_col, isin, (chk_dt_str, chk_val)) in FUNDS.items():
    print(f"\n--- {header} (Col {excel_col}) ---")
    cd = pd.Timestamp(chk_dt_str).normalize()
    seed_s = base_hist[header].dropna() if header in base_hist.columns else pd.Series(dtype=float)

    fresh_series = pd.Series(dtype=float)
    primary_source = ""
    err_notes = []

    try:
        s_prov, src_prov = PROVIDER_FETCHERS[header]()
        if not s_prov.empty:
            s_clean = s_prov.dropna()
            s_clean.index = pd.DatetimeIndex(s_clean.index).normalize()
            s_clean = s_clean[~s_clean.index.duplicated(keep="last")].sort_index()
            fresh_series = s_clean
            primary_source = src_prov
            print(f"   Fetched {src_prov}: {len(s_clean)} pts ({s_clean.index.min().date()} .. {s_clean.index.max().date()})")
    except Exception as e:
        err_notes.append(f"{type(e).__name__}: {clean(str(e))[:100]}")
        print(f"   NOTE Fetch error: {err_notes[-1]}")

    # Combine historical seed + fresh scraped points without overwriting valid values with NaN
    combined = seed_s.copy()
    for dt_idx, val in fresh_series.items():
        if pd.notna(val):
            combined.loc[dt_idx] = float(val)
    combined = combined.sort_index()

    if combined.empty:
        reason = " ; ".join(err_notes) or "no data available"
        print(f"   !! NO DATA ({reason})")
        latest_meta[header] = dict(
            nav=None, nav_date="", source="", captured_at_sgt=run_ts, status=f"FAILED: {reason}"
        )
        continue

    # Anchor-date verification when anchor date falls inside range
    filled_check = combined.reindex(combined.index.union([cd])).ffill()
    v = filled_check.get(cd)
    ok = None if pd.isna(v) else abs(float(v) - chk_val) <= CHECK_TOL
    tag = "MATCH" if ok else ("MISMATCH" if ok is False else "n/a (anchor date not in range)")
    print(f"   Range  : {combined.index.min().date()} .. {combined.index.max().date()} ({len(combined)} pts)")
    print(f"   Check  : {cd.date()} sheet={chk_val} scraped={v} -> {tag}")

    if ok is False and STRICT_CHECK:
        reason = f"anchor mismatch on {cd.date()} (expected {chk_val}, got {v})"
        print(f"   !! REJECTED ({reason})")
        latest_meta[header] = dict(
            nav=None, nav_date="", source="", captured_at_sgt=run_ts, status=f"FAILED: {reason}"
        )
        continue

    # Write only valid non-null scraped values onto base_hist
    for dt_idx, val in fresh_series.items():
        if pd.notna(val):
            if dt_idx not in base_hist.index:
                base_hist = base_hist.reindex(base_hist.index.union([dt_idx])).sort_index()
            base_hist.loc[dt_idx, header] = float(val)

    valid_funds[header] = combined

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
        reason = " ; ".join(err_notes) or "no fresh quote today (using history)"
        latest_meta[header] = dict(
            nav=None, nav_date="", source="", captured_at_sgt=run_ts, status=f"FAILED: {reason}"
        )

# 3. Save current snapshot CSV (preserving prior valid spot NAV if a fund had no fresh quote)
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

if current_path.exists():
    prev_curr = pd.read_csv(current_path).set_index("fund_name")
    for idx, r_data in current_df.iterrows():
        fname = r_data["fund_name"]
        if not str(r_data["status"]).startswith("OK") and fname in prev_curr.index:
            prev_row = prev_curr.loc[fname]
            if pd.notna(prev_row.get("nav")):
                current_df.at[idx, "nav"]             = prev_row["nav"]
                current_df.at[idx, "nav_date"]        = prev_row["nav_date"]
                current_df.at[idx, "source"]          = prev_row["source"]
                current_df.at[idx, "captured_at_sgt"] = prev_row["captured_at_sgt"]
                current_df.at[idx, "status"]          = f"STALE (kept prior) | {r_data['status']}"

write_text_if_changed(current_path, current_df.to_csv(index=False))

ok_count = int(current_df["status"].str.startswith("OK").sum())
print(f"\nCurrent snapshot ready: {current_path} ({ok_count}/{len(FUNDS)} funds fresh)")
pd.set_option("display.max_colwidth", 90)
print(current_df[["excel_col", "fund_name", "nav", "nav_date", "source", "status"]].to_string(index=False))

# 4. Build continuous daily history (weekend/holiday ffill, no interpolation, reverse chronological)
start_candidates = [pd.Timestamp(BOOTSTRAP_START_DATE).normalize()]
if not base_hist.empty:
    start_candidates.append(base_hist.index.min())
start_dt = min(start_candidates)

end_candidates = [pd.Timestamp(BOOTSTRAP_END_DATE).normalize()]
if END_DATE:
    end_candidates.append(pd.Timestamp(END_DATE).normalize())
if not base_hist.empty:
    end_candidates.append(base_hist.index.max())
end_dt = max(end_candidates)

days_asc = pd.date_range(start_dt, end_dt, freq="D")
hist_out = pd.DataFrame(index=days_asc, columns=FUND_COLS, dtype=float)

for col in FUND_COLS:
    s_col = base_hist[col].dropna() if col in base_hist.columns else pd.Series(dtype=float)
    if not s_col.empty:
        # Forward-fill weekends/public holidays from prior valid quotes; never interpolate
        hist_out[col] = s_col.reindex(s_col.index.union(days_asc)).sort_index().ffill().reindex(days_asc)

# Apply explicit point correction on 2025-09-01 without overwriting other dates
for (dt_str, col), corrected_val in KNOWN_CORRECTIONS.items():
    c_day = pd.Timestamp(dt_str).normalize()
    if c_day in hist_out.index:
        hist_out.loc[c_day, col] = float(corrected_val)

# Sort reverse chronological (newest first, oldest last) and deduplicate index
hist_out = hist_out[~hist_out.index.duplicated(keep="first")].sort_index(ascending=False)

csv_payload = format_history_csv(hist_out)
changed = write_text_if_changed(history_path, csv_payload)

print(f"\nHistorical series: {history_path} ({len(hist_out)} days: {hist_out.index.max().date()} newest -> {hist_out.index.min().date()} oldest; changed={changed})")
print("\nHead preview (newest 5 days):")
print(hist_out.head(5).to_string())

if DIAG:
    print("\n===== DIAGNOSTICS =====")
    print(pd.DataFrame(DIAG).to_string(index=False, max_colwidth=90))
