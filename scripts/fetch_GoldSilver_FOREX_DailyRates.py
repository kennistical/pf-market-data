# fetch_GoldSilver_FOREX_DailyRates.py - GitHub Actions Edition (Spot Valuation Only)
# Refactored from v9.1: 9 sources -> 17 rows (Excel rows 9-25)
# Output: data/current/latest_forex_metals.csv (overwritten each run; preserves prior valid
#         values and timestamps on individual rows if a source fails)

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

# Auto-install required third-party libraries (eliminates need for requirements.txt)
subprocess.run(
    [sys.executable, "-m", "pip", "install", "-q",
     "beautifulsoup4", "lxml", "playwright", "curl_cffi", "requests", "pandas"],
    check=True,
)

import requests
import pandas as pd
from bs4 import BeautifulSoup

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SGT         = ZoneInfo("Asia/Singapore")
USE_BROWSER = True   # False = no Chromium; JS-only sources stay blank (fast run)
TIMEOUT     = 30
UA_STR = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
XHDR = {"Accept-Language": "en-SG,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
UA = {"User-Agent": UA_STR, **XHDR}
OZ_PER_KG = 32.1507466

ROWS, LOG, DIAG, ERR, DEBUG = [], [], [], {}, []

def now_sgt():
    return datetime.now(SGT)

# ---------------------------------------------------------------- helpers ---
def num(t):
    """'4,131.00' -> 4131.0 ; '-' or '' -> None (blank is authoritative)."""
    if t is None:
        return None
    t = str(t).replace(",", "").strip()
    return float(t) if re.fullmatch(r"-?\d*\.?\d+", t) else None

def add(row, sell, buy, ts="", lo=None, hi=None, why=""):
    st = "OK" + (f" ({why})" if why else "")
    if sell is None and buy is None:
        st = "FAILED: no value parsed"
    elif lo is not None:
        for v in (sell, buy):
            if v is not None and not (lo <= v <= hi):
                st = f"SUSPECT: {v} outside {lo}-{hi} - NOT written"
                sell = buy = None
    ROWS.append(dict(row=row, bank_sell=sell, bank_buy=buy, source_ts=ts, status=st))

def guard(name):
    """Isolate each adapter and remember WHY it failed (goes to status col)."""
    def deco(fn):
        def wrapped():
            try:
                fn()
                LOG.append(f"  OK      {name}")
            except Exception as e:
                msg = clean(f"{type(e).__name__}: {e}").split(" Call log:")[0]
                ERR[name] = msg
                LOG.append(f"  FAILED  {name}: {msg}")
        wrapped.__name__ = name
        return wrapped
    return deco

def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()

def curl_get_text(url, note, accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                  referer=None, timeout=TIMEOUT):
    """Fetch via curl_cffi Chrome/Safari TLS fingerprints."""
    try:
        from curl_cffi import requests as creq
    except ImportError:
        return None, ""
    headers = {"Accept-Language": "en-SG,en;q=0.9", "Accept": accept}
    if referer:
        headers["Referer"] = referer
    for imp in ("chrome", "chrome124", "safari17_0"):
        try:
            r = creq.get(url, impersonate=imp, timeout=timeout, headers=headers)
            DIAG.append(dict(src=note, how=f"curl_cffi/{imp}", code=r.status_code,
                             bytes=len(r.text), tr=r.text.lower().count("<tr"),
                             sample=clean(r.text)[:90]))
            if r.status_code == 200 and r.text.strip():
                return r.text, f"curl_cffi/{imp}"
        except Exception as e:
            DIAG.append(dict(src=note, how=f"curl_cffi/{imp}", code="EXC",
                             bytes=0, tr=0, sample=type(e).__name__))
    return None, ""

def fetch(url, note, tries=(TIMEOUT,)):
    """requests.get with retries; logs http/bytes/tr-count to DIAG."""
    last = None
    for i, tmo in enumerate(tries, 1):
        try:
            r = requests.get(url, headers=UA, timeout=tmo)
            sp = BeautifulSoup(r.text, "lxml")
            DIAG.append(dict(src=note, how=f"http try{i}", code=r.status_code,
                             bytes=len(r.text), tr=len(sp.find_all("tr")),
                             sample=clean(sp.get_text(" "))[:90]))
            r.raise_for_status()
            return r, sp, clean(sp.get_text(" ", strip=True))
        except Exception as e:
            last = e
            DIAG.append(dict(src=note, how=f"http try{i}", code="EXC",
                             bytes=0, tr=0, sample=f"{type(e).__name__}"[:90]))
    raise last

def table_rows(sp):
    out = []
    for tr in sp.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if cells:
            out.append(cells)
    return out

def find_row(rows, label, ncols):
    """First row whose 1st cell == label and that has >= ncols numbers."""
    lab = label.lower()
    for cells in rows:
        if cells and cells[0].strip().lower() == lab:
            nums = [n for n in (num(c) for c in cells[1:]) if n is not None]
            if len(nums) >= ncols:
                return nums
    raise ValueError(f"row '{label}' not found in {len(rows)} table rows")

DEC = re.compile(r"(?<![\d.])\d{1,3}(?:,\d{3})*\.\d+|(?<![\d.,])\d+\.\d+")

def pair_after(txt, label, lo, hi, span=200, ncols=2, max_spread=None):
    """Works on RENDERED page text (no table structure needed)."""
    for m in re.finditer(re.escape(label), txt, re.I):
        seg = txt[m.end(): m.end() + span]
        vals = [num(x) for x in DEC.findall(seg)]
        if max_spread is None:
            good = [v for v in vals if v is not None and lo <= v <= hi]
            if len(good) >= ncols:
                return good[:ncols]
        else:
            for a, b in zip(vals, vals[1:]):
                if a and b and lo <= a <= hi and lo <= b <= hi \
                        and abs(a - b) / max(a, b) <= max_spread:
                    return [a, b]
    raise ValueError(f"'{label}' with {ncols} numbers in {lo}-{hi} not found "
                     f"(text length {len(txt)})")

# ------------------------------------------------- shared headless browser ---
def render(url, wait_for=None, note="", settle_ms=4000, wait_js=None,
           after=None, http2=True, goto_ms=90_000, sniff=None, sniff_bodies=None):
    """Open url in headless Chromium (pre-installed by GitHub Actions) and return visible text."""
    if not USE_BROWSER:
        raise RuntimeError("needs browser but USE_BROWSER=False")
    from playwright.async_api import async_playwright
    args = ["--no-sandbox", "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled"]
    if not http2:
        args.append("--disable-http2")

    async def _go():
        async with async_playwright() as p:
            br  = await p.chromium.launch(args=args)
            ctx = await br.new_context(user_agent=UA_STR, locale="en-SG",
                                       timezone_id="Asia/Singapore",
                                       extra_http_headers=XHDR,
                                       viewport={"width": 1366, "height": 900})
            page = await ctx.new_page()
            if sniff is not None or sniff_bodies is not None:
                async def _on_resp(r):
                    if r.request.resource_type in ("xhr", "fetch"):
                        if sniff is not None:
                            sniff.append(r.url)
                        if sniff_bodies is not None and r.status == 200:
                            try:
                                sniff_bodies.append((r.url, await r.text()))
                            except Exception:
                                pass
                page.on("response", _on_resp)
            await page.goto(url, wait_until="domcontentloaded", timeout=goto_ms)
            if wait_for:
                try:
                    await page.wait_for_function(
                        "t => document.body && document.body.innerText"
                        ".toLowerCase().includes(t.toLowerCase())",
                        arg=wait_for, timeout=30_000)
                except Exception:
                    pass
            if after:
                try:
                    await after(page)
                except Exception as e:
                    DEBUG.append(f"{note}: after-step failed - {type(e).__name__}")
            for _ in range(4):
                await page.mouse.wheel(0, 1200)
                await page.wait_for_timeout(400)
            if wait_js:
                try:
                    await page.wait_for_function(wait_js, timeout=30_000)
                except Exception:
                    DEBUG.append(f"{note}: wait_js never turned true")
            await page.wait_for_timeout(settle_ms)
            body = await page.inner_text("body")
            await br.close()
            return clean(body)

    txt = asyncio.run(_go())
    DIAG.append(dict(src=note or url[:30], how="browser", code="-",
                     bytes=len(txt), tr="-", sample=txt[:90]))
    return txt

def around(txt, pat, n=220):
    """Debug helper: n chars of page text starting at the first match."""
    m = re.search(pat, txt, re.I)
    return clean(txt[max(0, m.start() - 20): m.start() + n]) if m else "(no match)"

def _parse_uob_metals_payload(raw_text, source_tag):
    """Parse UOB gold-silver JSON payload and emit rows 13-15."""
    txt = (raw_text or "").strip()
    if not txt or not txt.lstrip().startswith("{"):
        raise ValueError(f"{source_tag} returned non-JSON ({len(txt)} bytes): {clean(txt)[:80]}")
    j = json.loads(txt)
    ts = f"{j.get('currentDate','')} {j.get('time','')}".strip()
    idx = {}
    for t in j.get("types", []):
        code = (t.get("description") or "").strip().split()[0].upper()
        idx[(code, (t.get("unit") or "").strip().upper())] = t

    def grab(code, unit):
        t = idx.get((code, unit))
        if t is None:
            raise ValueError(f"{code} / {unit} missing from feed")
        return num(t.get("bankSell")), num(t.get("bankBuy"))

    s, b = grab("CTB", "1 KILOBAR"); add(13, s, b, ts, 50e3, 500e3, why=source_tag)
    s, b = grab("PGL", "1 OZ");      add(14, s, b, ts, 1e3, 20e3, why=source_tag)
    s, b = grab("SSA", "1 OZ");      add(15, s, b, ts, 10, 500, why=source_tag)

# ================================================================ ADAPTERS ===
@guard("UOB SG metals")
def uob_metals():
    url = "https://www.uobgroup.com/wsm/gold-silver"
    last_err = None
    for attempt in (1, 2):
        try:
            r = requests.get(url, headers={**UA, "Accept": "application/json,text/plain,*/*"},
                             timeout=TIMEOUT)
            DIAG.append(dict(src="UOB SG metals", how=f"http try{attempt}", code=r.status_code,
                             bytes=len(r.text), tr=0, sample=clean(r.text)[:90]))
            r.raise_for_status()
            _parse_uob_metals_payload(r.text, "http")
            return
        except Exception as e:
            last_err = e
            time.sleep(1.5 * attempt)

    raw_c, how_c = curl_get_text(url, "UOB SG metals", accept="application/json,text/plain,*/*",
                                 referer="https://www.uobgroup.com/")
    if raw_c:
        try:
            _parse_uob_metals_payload(raw_c, how_c)
            return
        except Exception as e:
            last_err = e

    bodies = []
    render("https://www.uobgroup.com/online-rates/gold-and-silver-prices.page",
           wait_for="CTB", note="UOB SG metals", sniff_bodies=bodies)
    for _, body in bodies:
        if '"types"' in body and '"bankSell"' in body:
            _parse_uob_metals_payload(body, "browser-xhr")
            return

    raise RuntimeError(f"UOB SG metals feed failed ({type(last_err).__name__}: {last_err})")

@guard("Kitco")
def kitco():
    url = "https://www.kitco.com/price/precious-metals"
    res, how = {}, ""
    BANDS = {"gold": (1e3, 20e3), "silver": (5, 300)}

    def ok(metal, a, b):
        lo, hi = BANDS[metal]
        return a and b and lo <= a <= hi and lo <= b <= hi \
               and abs(a - b) / max(a, b) <= 0.03

    try:
        r, sp, _ = fetch(url, "Kitco")
        src = r.text.replace('\\"', '"')
        for metal, keys in (("gold", ("gold", "AU")), ("silver", ("silver", "AG"))):
            for key in keys:
                if metal in res:
                    break
                for m in re.finditer(rf'"(?:symbol|name|metal)"\s*:\s*"{key}"', src, re.I):
                    seg = src[m.end(): m.end() + 1500]
                    b = re.search(r'"bid"\s*:\s*"?([\d.,]+)', seg)
                    a = re.search(r'"ask"\s*:\s*"?([\d.,]+)', seg)
                    if a and b and ok(metal, num(a.group(1)), num(b.group(1))):
                        res[metal] = (num(a.group(1)), num(b.group(1)))
                        how += f"{metal}=JSON:{key} "
                        break
        if len(res) < 2:
            DEBUG.append("Kitco static: " + around(src, r'"bid"\s*:', 200))
    except Exception as e:
        LOG.append(f"  NOTE    Kitco static fetch: {type(e).__name__}")

    if len(res) < 2:
        txt = render(url, wait_for="Silver", note="Kitco", settle_ms=3000,
                     wait_js=r"() => /\d,\d{3}\.\d{1,2}/.test(document.body.innerText)")
        DEBUG.append("Kitco rendered: " + around(txt, r"\d,\d{3}\.\d", 260))
        for metal in ("gold", "silver"):
            if metal not in res:
                lo, hi = BANDS[metal]
                a, b = pair_after(txt, metal, lo, hi, span=350,
                                  max_spread=0.01 if metal == "gold" else 0.03)
                res[metal] = (max(a, b), min(a, b))
                how += f"{metal}=rendered "

    g, s = res["gold"], res["silver"]
    k = lambda v: round(v * OZ_PER_KG, 2)
    for row, (a, b) in zip((9, 10, 11, 12),
                           ((k(g[0]), k(g[1])), (k(s[0]), k(s[1])),
                            (g[0], g[1]), (s[0], s[1]))):
        add(row, a, b, why="via " + how.strip())

async def bs_pick_sgd(page):
    if re.search(r"Help\s+SGD", await page.inner_text("body")):
        return
    steps = []
    await page.context.add_cookies([dict(name="currency", value="SGD",
                                         domain=".bullionstar.com", path="/")])
    await page.reload(wait_until="domcontentloaded")
    await page.wait_for_timeout(5000)
    if re.search(r"Help\s+SGD", await page.inner_text("body")):
        DEBUG.append("BullionStar switch: SGD via cookie")
        return
    for sel in await page.query_selector_all("select"):
        opts = await sel.eval_on_selector_all(
            "option", "os => os.map(o => o.value + '|' + o.textContent.trim())")
        hit = [o.split("|")[0] for o in opts if "SGD" in o.upper()]
        if hit:
            await sel.select_option(hit[0])
            steps.append(f"select -> {hit[0]}")
            break
    if not steps:
        for loc in (page.get_by_text("USD", exact=True),
                    page.locator("text=/^\\s*USD\\s*$/")):
            try:
                await loc.first.click(timeout=4000)
                steps.append("clicked USD")
                break
            except Exception:
                pass
        await page.wait_for_timeout(1500)
        seen = await page.evaluate(
            "() => [...document.querySelectorAll('a,button,li,span,div,label')]"
            ".filter(e => e.offsetParent && /\\bSGD\\b/.test(e.innerText || '')"
            " && (e.innerText || '').trim().length < 40)"
            ".map(e => e.tagName + ':' + e.innerText.trim().replace(/\\s+/g, ' '))")
        steps.append("SGD options seen: " + ("; ".join(seen[:8]) or "none"))
        for loc in (page.get_by_text("SGD", exact=True),
                    page.get_by_text(re.compile(r"^\s*SGD\b")),
                    page.get_by_text(re.compile(r"Singapore Dollar", re.I))):
            try:
                await loc.first.click(timeout=4000)
                steps.append("clicked SGD")
                break
            except Exception:
                pass
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    await page.wait_for_timeout(4000)
    if not re.search(r"Help\s+SGD", await page.inner_text("body")):
        await page.reload(wait_until="domcontentloaded")
        await page.wait_for_timeout(4000)
    ck = [c["name"] + "=" + str(c["value"])[:20] for c in await page.context.cookies()
          if re.search(r"curr|ccy|locale", c["name"], re.I)]
    steps.append("currency cookies: " + (", ".join(ck) or "none"))
    DEBUG.append("BullionStar switch: " + " | ".join(steps))

def bs_api_tiers(pid):
    url = (f"https://services.bullionstar.com/product/v2/prices?currency=SGD"
           f"&locationId=1&productIds={pid}&_={int(time.time() * 1000)}")
    r = requests.get(url, headers={**UA, "Accept": "application/json",
                                   "Referer": "https://www.bullionstar.com/",
                                   "Origin": "https://www.bullionstar.com"},
                     timeout=TIMEOUT)
    DIAG.append(dict(src=f"BS API {pid}", how="json", code=r.status_code,
                     bytes=len(r.text), tr="-", sample=clean(r.text)[:90]))
    r.raise_for_status()
    DEBUG.append(f"BullionStar API {pid}: " + clean(r.text)[:600])
    if re.search(r'"(?:currency|currencyCode|ccy)"\s*:\s*"(?!SGD)[A-Z]{3}"', r.text):
        raise ValueError("API answered in a non-SGD currency")
    tiers = []
    def walk(o):
        if isinstance(o, dict):
            q = next((o[k] for k in o if re.fullmatch(
                r"(?i)(min|from|start)?_?(quantity|qty)(from|min|start)?", k)), None)
            p = next((o[k] for k in o if re.fullmatch(
                r"(?i)(unit_?|buy_?|sell_?)?price(_?(value|amount|sgd))?|amount|value", k)
                and isinstance(o[k], (int, float, str))), None)
            if q is not None and p is not None:
                try:
                    tiers.append((int(float(q)), num(re.sub(r"[^\d.]", "", str(p)))))
                except Exception:
                    pass
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(r.json())
    return tiers

@guard("BullionStar")
def bullionstar():
    targets = [(16, "gold-bullionstar-100g",  1106, 10,  5e3, 50e3),
               (17, "silver-bullionstar-1kg", 1568, 100, 500, 10e3)]
    for row, slug, pid, qty, lo, hi in targets:
        errs = []
        try:
            tiers = bs_api_tiers(pid)
            hit = [p for q, p in tiers if q == qty and p is not None]
            if not hit:
                raise ValueError(f"no {qty}+ tier in API tiers {tiers[:8]}")
            add(row, hit[0], None, now_sgt().strftime("%Y-%m-%d %H:%M SGT"),
                lo, hi, why=f"API SGD tier {qty}+")
            continue
        except Exception as e:
            errs.append(f"API: {type(e).__name__}: {str(e)[:120]}")
        url = f"https://www.bullionstar.com/buy/product/{slug}?currency=SGD"
        try:
            calls = []
            txt = render(url, wait_for="or more", note=f"BullionStar {qty}",
                         after=bs_pick_sgd, sniff=calls)
            api = [u for u in dict.fromkeys(calls) if "prices" in u]
            DEBUG.append(f"BullionStar {qty} price calls: " + (" , ".join(api[:2]) or "none"))
            DEBUG.append(f"BullionStar {qty}: " + around(txt, r"or\s*more", 200))
            pat = (rf"(?<!\d){qty}\s*(?:or\s*more|\+|-\s*\d+|and\s*above)"
                   r".{0,120}?(S\$|SGD|US\$|USD|\$)\s*([\d,]+\.\d{2})")
            m = re.search(pat, txt, re.I)
            if not m:
                raise ValueError(f"'{qty} or more' tier price not on page")
            cur, price = m.group(1).upper(), num(m.group(2))
            shown = (re.search(r"Help\s+(SGD|USD)", txt) or [None, "?"])[1]
            if cur in ("US$", "USD") or (cur == "$" and shown != "SGD"):
                raise ValueError(f"page still in {shown} - value NOT written")
            add(row, price, None, now_sgt().strftime("%Y-%m-%d %H:%M SGT"),
                lo, hi, why=f"page {shown} {cur} tier {qty}+")
        except Exception as e:
            errs.append(f"page: {type(e).__name__}: {e}")
            ROWS.append(dict(row=row, bank_sell=None, bank_buy=None, source_ts="",
                             status=clean("FAILED: " + " || ".join(errs))))

@guard("UOB SG forex")
def uob_fx():
    url = ("https://www.uobgroup.com/online-rates/"
           "foreign-exchange-rates-against-singapore-dollar.page")
    txt = render(url, wait_for="US DOLLAR", note="UOB SG forex",
                 wait_js=r"() => /US\s+DOLLAR[\s\S]{0,120}\d\.\d{3,4}/i.test(document.body.innerText)",
                 settle_ms=6000)
    if "US DOLLAR" not in txt.upper():
        txt = render(url, wait_for="US DOLLAR", note="UOB SG forex retry",
                     http2=False, settle_ms=7000)
    ts  = (re.search(r"Rates as at ([^A-Z]{0,40}[AP]M)", txt) or [None, ""])[1]
    s, b = pair_after(txt, "US DOLLAR", 0.5, 3, span=120)
    add(19, s, b, ts.strip(), 0.5, 3)

@guard("Maybank SG forex")
def maybank_sg():
    _, sp, txt = fetch("https://sslsecure.maybank.com.sg/cgi-bin/mbs/"
                       "JSPscripts/mbb_rates/fx_rate.jsp", "Maybank SG")
    ts = (re.search(r"Effective Date:\s*(\d+ \w+ \d{4})", txt) or [None, ""])[1]
    n = find_row(table_rows(sp), "US Dollar", 4)
    add(20, n[1], n[2], ts, 0.5, 3)

@guard("Maybank MY forex")
def maybank_my():
    url = ("https://www.maybank2u.com.my/maybank2u/malaysia/en/"
           "personal/rates/forex_rates.page")
    html, how = curl_get_text(url, "Maybank MY", accept="text/html,*/*", timeout=45)
    if html and "<table" in html.lower():
        page_txt = clean(BeautifulSoup(html, "lxml").get_text(" "))
        m = re.search(r"(?:as at|as of|effective(?: date)?|last updated?(?: on)?)\s*:?\s*"
                      r"([^|]{6,45}?\d{1,2}[:.]\d{2}(?:\s*[AP]M)?)", page_txt, re.I)
        ts = m.group(1).strip(" ,") if m else ""
        got = {}
        for tb in pd.read_html(io.StringIO(html)):
            if isinstance(tb.columns, pd.MultiIndex):
                tb.columns = [" ".join(map(str, c)) for c in tb.columns]
            cols = [str(c) for c in tb.columns]
            low = [c.lower() for c in cols]
            sc = next((c for c, l in zip(cols, low) if "selling tt" in l), None)
            bc = next((c for c, l in zip(cols, low) if "buying tt" in l), None)
            if not (sc and bc):
                continue
            uc = next((c for c, l in zip(cols, low) if "unit" in l), None)
            for _, rr in tb.iterrows():
                line = " ".join(map(str, rr.values))
                for k, pat in (("USD", r"US\s*Dollar|\bUSD\b"),
                               ("SGD", r"Singapore\s*Dollar|\bSGD\b")):
                    if k not in got and re.search(pat, line, re.I):
                        u = (num(rr[uc]) if uc else None) or 1.0
                        sv, bv = num(rr[sc]), num(rr[bc])
                        got[k] = (sv / u if sv else None, bv / u if bv else None)
            if got:
                break
        if "USD" in got and "SGD" in got:
            add(22, *got["USD"], ts, 2, 8, why=how)
            add(24, *got["SGD"], ts, 2, 6, why=how)
            return
        LOG.append(f"  NOTE    Maybank MY: page via {how} but table not parsed - fallback")

    try:
        _, _, txt = fetch(url, "Maybank MY", tries=(25,))
        if not re.search(r"US Dollar.{0,80}\d\.\d", txt, re.I):
            raise ValueError("rates not in static HTML")
        how = "http"
    except Exception:
        try:
            txt = render(url, wait_for="Singapore Dollar", note="Maybank MY",
                         http2=False, goto_ms=45_000)
        except Exception as e:
            raise RuntimeError("Maybank MY refused every route (curl_cffi, http, browser)") from e
        how = "browser"
    s, b = pair_after(txt, "US Dollar", 2, 8, span=120)
    add(22, s, b, "", 2, 8, why=how)
    s, b = pair_after(txt, "Singapore Dollar", 2, 6, span=120)
    add(24, s, b, "", 2, 6, why=how)

@guard("CIMB MY forex")
def cimb_my():
    url = ("https://www.cimb.com.my/en/personal/help-support/"
           "rates-charges/forex-rates.html")
    html, how = curl_get_text(url, "CIMB MY")
    if html and "<table" in html.lower() and "just a moment" not in html.lower():
        sp = BeautifulSoup(html, "lxml")
        txt = clean(sp.get_text(" "))
        ts = (re.search(r"Last Updated:\s*([^,]+, \d+ \w+ \d{4})", txt) or [None, ""])[1]
        rows = table_rows(sp)
        n = find_row(rows, "US Dollar", 2);        add(23, n[0], n[1], ts, 2, 8, why=how)
        n = find_row(rows, "Singapore Dollar", 2); add(25, n[0], n[1], ts, 2, 6, why=how)
        return
    txt = render(url, wait_for="US Dollar", note="CIMB MY browser", settle_ms=6000)
    ts = (re.search(r"Last Updated:\s*([^,]+, \d+ \w+ \d{4})", txt) or [None, ""])[1]
    s, b = pair_after(txt, "US Dollar", 2, 8, span=140)
    add(23, s, b, ts, 2, 8, why="browser")
    s, b = pair_after(txt, "Singapore Dollar", 2, 6, span=140)
    add(25, s, b, ts, 2, 6, why="browser")

@guard("CIMB SG forex")
def cimb_sg_fx():
    url = ("https://www.cimb.com.sg/en/personal/help-support/"
           "rates-charges/rates/foreign-exchange-rates.html")
    html, how = curl_get_text(url, "CIMB SG")
    if html and "<table" in html.lower() and "attention required" not in html.lower():
        sp = BeautifulSoup(html, "lxml")
        txt = clean(sp.get_text(" "))
        ts = (re.search(r"as at\s*([^|]{0,40}\d{4})", txt) or [None, ""])[1].strip()
        n = find_row(table_rows(sp), "US Dollar", 2)
        add(21, n[0], n[1], ts, 0.5, 3, why=how)
        return
    txt = render(url, wait_for="US Dollar", note="CIMB SG browser", settle_ms=6000)
    ts = (re.search(r"as at\s*([^|]{0,40}\d{4})", txt) or [None, ""])[1].strip()
    s, b = pair_after(txt, "US Dollar", 0.5, 3, span=140)
    add(21, s, b, ts, 0.5, 3, why="browser")

@guard("CIMB SG MYR")
def cimb_sg_myr():
    txt = render("https://www.cimbclicks.com.sg/sgd-to-myr", wait_for="MYR",
                 note="CIMB SG MYR", settle_ms=6000)
    m = (re.search(r"SGD\s*1(?:\.00)?\s*=\s*MYR\s*([\d.,]+)", txt) or
         re.search(r"MYR\s*([\d.,]+)\s*(?:per|/)\s*SGD", txt) or
         re.search(r"1\s*SGD\s*=\s*([\d.,]+)\s*MYR", txt))
    if not m:
        raise ValueError("SGD->MYR rate pattern not found on page")
    ts = (re.search(r"indicative as of\s*([^|]{0,40}[ap]m)", txt) or [None, ""])[1]
    add(18, num(m.group(1)), None, ts.strip(), 2, 6)

# ================================================================= RUN ALL ===
ADAPTERS = [uob_metals, maybank_sg, cimb_my, cimb_sg_fx,
            kitco, uob_fx, maybank_my, bullionstar, cimb_sg_myr]
for fn in ADAPTERS:
    fn()

# Exact row sequence matching Excel rows 9 to 25 (D9:E25)
LABELS = [
    (9,  "Kitco USD / Gold - Kilo"),
    (10, "Kitco USD / Silver - Kilo"),
    (11, "Kitco USD / Gold - Oz"),
    (12, "Kitco USD / Silver - Oz"),
    (13, "UOB SG / Gold - Kilobar"),
    (14, "UOB SG / Gold - Oz"),
    (15, "UOB SG / Silver - Oz"),
    (16, "BullionStar / Gold - 100g Bar"),
    (17, "BullionStar / Silver - Kilobar"),
    (18, "CIMB SG / MYR"),
    (19, "UOB SG / USD"),
    (20, "Maybank SG / USD"),
    (21, "CIMB SG / USD"),
    (22, "Maybank MY / USD"),
    (23, "CIMB MY / USD"),
    (24, "Maybank MY / SGD"),
    (25, "CIMB MY / SGD"),
]
ADAPTER_ROWS = {
    "Kitco": [9, 10, 11, 12],
    "UOB SG metals": [13, 14, 15],
    "BullionStar": [16, 17],
    "CIMB SG MYR": [18],
    "UOB SG forex": [19],
    "Maybank SG forex": [20],
    "CIMB SG forex": [21],
    "Maybank MY forex": [22, 24],
    "CIMB MY forex": [23, 25],
}
WHY = {r: ERR[a] for a, rs in ADAPTER_ROWS.items() if a in ERR for r in rs}

run_ts_full = now_sgt().strftime("%Y-%m-%d %H:%M:%S SGT")

got = pd.DataFrame(ROWS, columns=["row", "bank_sell", "bank_buy", "source_ts", "status"])
got = got.drop_duplicates("row", keep="last")

base = pd.DataFrame(LABELS, columns=["row", "label"])
full = base.merge(got, on="row", how="left").sort_values("row").reset_index(drop=True)
full["status"] = [
    s if isinstance(s, str) else "FAILED: " + WHY.get(r, "no row")
    for r, s in zip(full.row, full.status)
]
full["captured_at_sgt"] = run_ts_full

assert len(full) == 17, f"expected 17 rows, built {len(full)}"

print("\n".join(LOG))
ok = full.status.str.startswith("OK").sum()
print(f"\nScript v9.1 (GitHub Actions) - {ok} of 17 rows OK at {run_ts_full}")
pd.set_option("display.max_colwidth", 90)
print(full[["row", "label", "bank_sell", "bank_buy", "status"]].to_string(index=False))

if DEBUG:
    print("\n===== PAGE SNIPPETS =====")
    print("\n".join(DEBUG))
if DIAG:
    print("\n===== DIAGNOSTICS =====")
    print(pd.DataFrame(DIAG).to_string(index=False, max_colwidth=90))

# ============================================================== SAVE CSV ===
data_dir = Path("data") / "current"
data_dir.mkdir(parents=True, exist_ok=True)
latest_path = data_dir / "latest_forex_metals.csv"

# Column order places bank_sell & bank_buy side-by-side (Cols C & D -> Excel D9:E25)
cols_out = ["row", "label", "bank_sell", "bank_buy", "source_ts", "captured_at_sgt", "status"]
latest_df = full[cols_out].copy()

# If a source failed today, preserve its prior valid values & timestamp so nothing is wiped
if latest_path.exists():
    prev_df = pd.read_csv(latest_path).set_index("row")
    for idx, r_data in latest_df.iterrows():
        r_num = r_data["row"]
        if not str(r_data["status"]).startswith("OK") and r_num in prev_df.index:
            prev_row = prev_df.loc[r_num]
            if pd.notna(prev_row["bank_sell"]) or pd.notna(prev_row["bank_buy"]):
                latest_df.at[idx, "bank_sell"]       = prev_row["bank_sell"]
                latest_df.at[idx, "bank_buy"]        = prev_row["bank_buy"]
                latest_df.at[idx, "source_ts"]       = prev_row["source_ts"]
                latest_df.at[idx, "captured_at_sgt"] = prev_row["captured_at_sgt"]
                latest_df.at[idx, "status"]          = f"STALE (kept prior) | {r_data['status']}"

latest_df.to_csv(latest_path, index=False)
print(f"\nOverwrote {latest_path} ({ok}/17 rows fresh)")
