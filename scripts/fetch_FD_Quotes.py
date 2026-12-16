#!/usr/bin/env python3
"""Automated USD & SGD Fixed Deposit quote retrieval, bootstrap merge, sorting, and archival script."""

from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import html as ihtml
import io
import os
import re
import time
import warnings
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

warnings.filterwarnings("ignore")

BOOTSTRAP_CSV = Path(os.environ.get("BOOTSTRAP_CSV", "data/bootstrap/FD_Quotes.csv"))
HISTORY_CSV = Path(os.environ.get("HISTORY_CSV", "data/history/FD_Quotes.csv"))
FOMC_CSV = Path(os.environ.get("FOMC_CSV", "data/history/FOMC_Dates_Decisions.csv"))

CSV_COLUMNS = [
    "Date Quoted",
    "Bank",
    "Ccy",
    "Type",
    "Min Deposit",
    "Valid Until",
    "1D",
    "1W",
    "1M",
    "2M",
    "3M",
    "4M",
    "5M",
    "6M",
    "7M",
    "8M",
    "9M",
    "10M",
    "11M",
    "1Y",
    "Conditions / Notes",
    "Status",
    "Retention",
]

TENORS = ["1D", "1W", "1M", "2M", "3M", "4M", "5M", "6M", "7M", "8M", "9M", "10M", "11M", "1Y"]
SKIP_AUTO_BANKS = {"Maybank MY", "RHB SG"}

# Parked reference from SGD FD Quotes Master v1.7.2 (not emitted into live CSV rows)
MAYBANK_SG_INDEXED_REFERENCE = {
    "source_url": "https://www.maybank2u.com.sg/en/promotions/deposits/sgd-time-deposit.page",
    "reviewed_date": dt.date(2026, 11, 13),
    "rates_percent": {"6M": 2.10, "9M": 1.90, "1Y": 2.10},
    "minimum_sgd": 20000,
    "eligibility": "Individual customers only",
    "section": "Standalone Time Deposit and Term Deposit-i",
    "status": "INDEXED SNAPSHOT ONLY - NOT LIVE / NOT AUTO-REFRESHED",
}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# User parameters carried from validated USD v13 & SGD v1.7.2 notebooks
USD_AMOUNT = 600775.82
USD_TIER = "Priority"
USD_MIN_RATE = 0.015
USD_MAX_RATE = 0.080
UOB_TOP_BAND_FLOOR = 250000
MBSG_TIER = 3
MBSG_MINDEP = 100000
SC_USD_MINDEP = 25000
SC_MAX_AHEAD = 60

SGD_MIN_RATE = 0.01
SGD_MAX_RATE = 5.00
BOC_SGD_AMOUNT = 500
OCBC_MAX_SOURCE_AGE_DAYS = 10


# ========================= DATE & SCHEDULE HELPERS =========================
def get_sgt_now() -> dt.datetime:
    try:
        return dt.datetime.now(ZoneInfo("Asia/Singapore"))
    except Exception:
        return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def parse_any_date(value: str | None) -> Optional[dt.date]:
    s = re.sub(r"\s+", " ", str(value or "")).strip()
    if not s:
        return None
    s_norm = re.sub(r"\bSept\b", "Sep", s, flags=re.I)
    for fmt in (
        "%d %b %Y",
        "%d-%b-%Y",
        "%d %B %Y",
        "%d-%B-%Y",
        "%Y-%m-%d",
        "%d/%m/%Y",
    ):
        try:
            return dt.datetime.strptime(s_norm, fmt).date()
        except ValueError:
            continue
    return None


def norm_date_key(value: str | None) -> str:
    d = parse_any_date(value)
    return d.isoformat() if d else re.sub(r"\s+", " ", str(value or "")).strip().lower()


def add_working_days(base: dt.date, delta: int) -> dt.date:
    step = 1 if delta >= 0 else -1
    remaining = abs(delta)
    cur = base
    while remaining > 0:
        cur += dt.timedelta(days=step)
        if cur.weekday() < 5:
            remaining -= 1
    return cur


def load_fomc_dates(fomc_path: Path) -> List[dt.date]:
    if not fomc_path.exists():
        return []
    dates: List[dt.date] = []
    with fomc_path.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            d = parse_any_date(row.get("Announcement Date"))
            if d:
                dates.append(d)
    return dates


def should_run_today(today: dt.date, fomc_path: Path) -> Tuple[bool, str]:
    fomc_dates = load_fomc_dates(fomc_path)
    for fd in fomc_dates:
        start = add_working_days(fd, -4)
        end = add_working_days(fd, 4)
        if start <= today <= end:
            return True, f"Within +/-4 working days of FOMC announcement {fd.isoformat()} ({start} to {end})"
    if today.weekday() == 4:
        return True, "Friday scheduled run outside FOMC window"
    return False, f"Outside FOMC +/-4 working-day window and not Friday ({today.strftime('%A')})"


# ========================= CSV MERGE, DEDUP & SORT =========================
def normalize_bank_label(bank: str) -> str:
    cleaned = " ".join(str(bank or "").strip().split())
    if cleaned.lower() == "dbs":
        return "DBS SG"
    return cleaned


def canonical_key(row: Dict[str, str]) -> Tuple[str, str, str, str]:
    return (
        norm_date_key(row.get("Date Quoted", "")),
        normalize_bank_label(row.get("Bank", "")).lower(),
        row.get("Ccy", "").strip().upper(),
        row.get("Type", "").strip().lower(),
    )


def maybank_my_key(row: Dict[str, str]) -> Optional[Tuple[str, str, str]]:
    bank = normalize_bank_label(row.get("Bank", "")).lower()
    if bank != "maybank my":
        return None
    return (
        norm_date_key(row.get("Date Quoted", "")),
        bank,
        row.get("Ccy", "").strip().upper(),
    )


def read_csv_rows(path: Path) -> Tuple[List[str], List[Dict[str, str]]]:
    if not path.exists() or path.stat().st_size == 0:
        return list(CSV_COLUMNS), []
    with path.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames) if reader.fieldnames else list(CSV_COLUMNS)
        rows = []
        for r in reader:
            item = {col: (r.get(col) or "") for col in fieldnames}
            if "Bank" in item:
                item["Bank"] = normalize_bank_label(item["Bank"])
            rows.append(item)
    return fieldnames, rows


def write_csv_rows(path: Path, fieldnames: List[str], rows: List[Dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({col: r.get(col, "") for col in fieldnames})


def sort_fd_rows(rows: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Sort rows by Date Quoted (latest first), then Bank (A-Z), then Ccy (A-Z), then Type (A-Z)."""

    def _sort_key(row: Dict[str, str]):
        d = parse_any_date(row.get("Date Quoted", ""))
        bank = normalize_bank_label(row.get("Bank", "")).lower()
        ccy = row.get("Ccy", "").strip().upper()
        rtype = row.get("Type", "").strip().lower()
        if d is not None:
            return (0, -d.toordinal(), "", bank, ccy, rtype)
        return (1, 0, row.get("Date Quoted", "").strip().lower(), bank, ccy, rtype)

    return sorted(rows, key=_sort_key)


def merge_bootstrap_into_history(bootstrap_path: Path, history_path: Path) -> int:
    """Merge bootstrap rows into history without overwriting existing history rows or creating dups."""
    history_path.parent.mkdir(parents=True, exist_ok=True)
    h_fields, h_rows = read_csv_rows(history_path)
    fieldnames = h_fields if h_fields else list(CSV_COLUMNS)

    if not bootstrap_path.exists() or bootstrap_path.stat().st_size == 0:
        if not history_path.exists():
            write_csv_rows(history_path, fieldnames, [])
        return 0

    _, b_rows = read_csv_rows(bootstrap_path)
    if not b_rows:
        return 0

    seen_keys = {canonical_key(r) for r in h_rows}
    seen_mbmy = {k for r in h_rows if (k := maybank_my_key(r)) is not None}

    merged_count = 0
    to_prepend: List[Dict[str, str]] = []
    for br in b_rows:
        br_clean = {col: br.get(col, "") for col in fieldnames}
        br_clean["Bank"] = normalize_bank_label(br_clean.get("Bank", ""))
        ck = canonical_key(br_clean)
        mk = maybank_my_key(br_clean)
        if ck in seen_keys:
            continue
        if mk is not None and mk in seen_mbmy:
            continue
        to_prepend.append(br_clean)
        seen_keys.add(ck)
        if mk is not None:
            seen_mbmy.add(mk)
        merged_count += 1

    if merged_count > 0 or not history_path.exists():
        combined = sort_fd_rows(to_prepend + h_rows)
        write_csv_rows(history_path, fieldnames, combined)
        print(f"Merged {merged_count} unique bootstrap row(s) from {bootstrap_path} into {history_path}")
    else:
        sorted_existing = sort_fd_rows(h_rows)
        if sorted_existing != h_rows:
            write_csv_rows(history_path, fieldnames, sorted_existing)
            print(f"Sorted existing {len(sorted_existing)} row(s) in {history_path}")
        else:
            print(f"Bootstrap merge check: 0 new rows needed (all bootstrap records already present in {history_path})")
    return merged_count


def append_unique_rows(history_path: Path, new_rows: List[Dict[str, str]]) -> int:
    fieldnames, existing_rows = read_csv_rows(history_path)
    if not new_rows:
        sorted_existing = sort_fd_rows(existing_rows)
        if sorted_existing != existing_rows:
            write_csv_rows(history_path, fieldnames, sorted_existing)
        return 0

    seen_keys = {canonical_key(r) for r in existing_rows}
    seen_mbmy = {k for r in existing_rows if (k := maybank_my_key(r)) is not None}

    added = 0
    for nr in new_rows:
        nr_clean = {col: str(nr.get(col, "")) for col in fieldnames}
        nr_clean["Bank"] = normalize_bank_label(nr_clean.get("Bank", ""))
        if nr_clean["Bank"] in SKIP_AUTO_BANKS:
            continue
        ck = canonical_key(nr_clean)
        mk = maybank_my_key(nr_clean)
        if ck in seen_keys or (mk is not None and mk in seen_mbmy):
            continue
        existing_rows.append(nr_clean)
        seen_keys.add(ck)
        if mk is not None:
            seen_mbmy.add(mk)
        added += 1

    sorted_final = sort_fd_rows(existing_rows)
    if added > 0 or sorted_final != existing_rows:
        write_csv_rows(history_path, fieldnames, sorted_final)
    return added


# ========================= SHARED PARSING HELPERS =========================
def safe_str(value) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass
    return str(value)


def safe_join(sep: str, items) -> str:
    return sep.join(safe_str(x) for x in items if x is not None)


def df_to_str_frame(df: pd.DataFrame) -> pd.DataFrame:
    return df.fillna("").map(safe_str)


def tidy_text(value: str | None) -> str:
    s = safe_str(value)
    if not s:
        return ""
    return re.sub(r"\s+", " ", ihtml.unescape(s).replace("\xa0", " ").replace("\u200b", " ")).strip()


def tenor_key(s: str | None) -> Optional[str]:
    t = tidy_text(s)
    if not t:
        return None
    # Support bare singular unit labels (e.g., CIMB MY "Day", "Week", "Month", "Year")
    bare_map = {
        "day": "1D",
        "overnight": "1D",
        "o/n": "1D",
        "week": "1W",
        "month": "1M",
        "mth": "1M",
        "year": "1Y",
        "yr": "1Y",
    }
    low_clean = re.sub(r"[^a-z/]+", "", t.lower())
    if low_clean in bare_map:
        return bare_map[low_clean]

    m = re.fullmatch(r"\s*([DWMY])\s*(\d{1,2})\s*", t, re.I)
    if m:
        u, n = m.group(1).upper(), int(m.group(2))
    else:
        s2 = t.lower()
        s2 = re.sub(r"mths?|months?", "m", s2)
        s2 = re.sub(r"wks?|weeks?", "w", s2)
        s2 = re.sub(r"days?", "d", s2)
        s2 = re.sub(r"years?|yrs?", "y", s2)
        m2 = re.search(r"(\d{1,2})\s*-?\s*([dwmy])\b", s2)
        if not m2:
            m3 = re.fullmatch(r"\s*([dwmy])(\d{1,2})\s*", s2)
            if not m3:
                return None
            u, n = m3.group(1).upper(), int(m3.group(2))
        else:
            n, u = int(m2.group(1)), m2.group(2).upper()
    if u == "D":
        return "1D" if n == 1 else None
    if u == "W":
        return "1W" if n == 1 else None
    if u == "Y":
        return "1Y" if n == 1 else None
    if n == 12:
        return "1Y"
    return f"{n}M" if 1 <= n <= 11 else None


def tenor_n(key: str) -> int:
    return {"1D": 1, "1W": 1, "1Y": 12}.get(key) or int(key[:-1])


def num_dec(x) -> Optional[float]:
    if x is None:
        return None
    t = safe_str(x).replace(",", "").strip().replace("%", "")
    if t.lower() in ("nan", "-", "", "n.a.", "na", "nil", "n/a", "#"):
        return None
    m = re.search(r"\d{1,2}(?:\.\d{1,5})?", t)
    if not m:
        return None
    v = float(m.group())
    return None if v <= 0 or v > 15 else round(v / 100.0, 6)


def rate_pct_sgd(value) -> Optional[float]:
    if value is None:
        return None
    s = safe_str(value).replace(",", "").replace("%", "").strip()
    if s.lower() in ("", "nan", "n/a", "na", "-", "nil", "none", "#"):
        return None
    m = re.search(r"(?<![\w.])(\d{1,2}(?:\.\d{1,5})?)(?![\w.])", s)
    if not m:
        return None
    v = float(m.group(1))
    return round(v, 6) if SGD_MIN_RATE <= v <= SGD_MAX_RATE else None


def clean_usd(d: Dict[str, float]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for k, v in (d or {}).items():
        if k not in TENORS or not v:
            continue
        pct = v * 100.0
        if abs(pct - tenor_n(k)) < 1e-9 and float(pct).is_integer():
            continue
        if v < USD_MIN_RATE or v > USD_MAX_RATE:
            continue
        out[k] = v
    return out


def clean_sgd(d: Dict[str, float]) -> Dict[str, float]:
    return {
        k: float(v)
        for k, v in (d or {}).items()
        if k in TENORS and v is not None and SGD_MIN_RATE <= float(v) <= SGD_MAX_RATE
    }


def tables_from_html(h: str) -> List[pd.DataFrame]:
    try:
        return pd.read_html(io.StringIO(h))
    except Exception:
        return []


def http_get(url: str, timeout: int = 45, verify: bool = True, referer: Optional[str] = None) -> requests.Response:
    headers = {
        "User-Agent": UA,
        "Accept-Language": "en-SG,en-MY;q=0.9,en;q=0.8",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Connection": "close",
    }
    if referer:
        headers["Referer"] = referer
    last = None
    for attempt in range(3):
        try:
            r = requests.get(url, headers=headers, timeout=timeout, verify=verify)
            r.raise_for_status()
            return r
        except Exception as e:
            last = e
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
    raise last


def build_csv_row(
    date_quoted: str,
    bank: str,
    ccy: str,
    rate_type: str,
    rates_pct: Dict[str, float],
    min_deposit: str = "",
    valid_until: str = "",
    notes: str = "",
) -> Dict[str, str]:
    row = {col: "" for col in CSV_COLUMNS}
    row["Date Quoted"] = date_quoted
    row["Bank"] = normalize_bank_label(bank)
    row["Ccy"] = ccy
    row["Type"] = rate_type
    row["Min Deposit"] = str(min_deposit) if min_deposit != "" else ""
    row["Valid Until"] = valid_until
    for t in TENORS:
        if t in rates_pct and rates_pct[t] is not None:
            row[t] = f"{rates_pct[t]:.2f}%" if ccy == "USD" else f"{rates_pct[t]:.4f}%"
    row["Conditions / Notes"] = " ".join(str(notes).replace("\t", " ").split())
    row["Status"] = "ACTIVE"
    row["Retention"] = "KEEP"
    return row


# ========================= PLAYWRIGHT RENDERING =========================
async def render_page_playwright(
    url: str,
    expand_keywords: Tuple[str, ...] = (),
    wait_ms: int = 2000,
    timeout_ms: int = 45000,
) -> Tuple[str, str]:
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"],
        )
        try:
            context = await browser.new_context(
                user_agent=UA,
                locale="en-SG",
                viewport={"width": 1366, "height": 900},
            )
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                await page.wait_for_load_state("networkidle", timeout=12000)
            except Exception:
                pass
            await page.wait_for_timeout(wait_ms)

            if expand_keywords:
                for kw in expand_keywords:
                    try:
                        loc = page.locator(
                            "button, a, [role='button'], .accordion-title, .cmp-accordion__button, summary, h2, h3, h4"
                        ).filter(has_text=re.compile(re.escape(kw), re.I))
                        cnt = await loc.count()
                        for idx in range(min(cnt, 6)):
                            try:
                                await loc.nth(idx).click(timeout=2000)
                                await page.wait_for_timeout(400)
                            except Exception:
                                continue
                    except Exception:
                        continue
                await page.wait_for_timeout(1000)

            html_out = await page.content()
            try:
                text_out = await page.inner_text("body")
            except Exception:
                text_out = BeautifulSoup(html_out, "lxml").get_text(" ", strip=True)
            return html_out, text_out
        finally:
            await browser.close()


# ========================= CIMB MY UNIFIED EXTRACTOR (USD & SGD) =========================
CIMB_MY_URLS = [
    "https://www.cimb.com.my/en/personal/help-support/rates-charges/interest-rates-charges/interest-rates/fixed-deposit-account.html",
    "https://www.cimb.com.my/en/business/help-and-support/rates-charges/interest-rates-charges/interest-rates/fixed-deposit.html",
]


def _extract_cimb_my_effective_date(text: str, default_date_str: str) -> Tuple[str, Optional[str]]:
    """Extract 'Effective <DD Month YYYY>' near Foreign Currency Fixed Deposit."""
    cleaned = tidy_text(text)
    m_sec = re.search(r"Foreign\s+Currency\s+Fixed\s+Deposit", cleaned, re.I)
    window = cleaned[m_sec.start() : m_sec.start() + 900] if m_sec else cleaned[:2500]
    m_dt = re.search(
        r"Effective\s+(?:from\s+)?(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|\d{1,2}/\d{1,2}/\d{4})",
        window,
        re.I,
    )
    if m_dt:
        raw_dt = m_dt.group(1)
        parsed = parse_any_date(raw_dt)
        if parsed:
            return parsed.strftime("%d %b %Y"), raw_dt
    return default_date_str, None


def _parse_cimb_my_dom_tables(html_text: str) -> Tuple[Dict[str, float], Dict[str, float], str]:
    """Tier 1: Parse CIMB MY Foreign Currency Fixed Deposit <table> elements directly via BeautifulSoup."""
    soup = BeautifulSoup(html_text or "", "lxml")
    best_usd: Dict[str, float] = {}
    best_sgd: Dict[str, float] = {}
    best_method = ""

    for ti, tbl in enumerate(soup.find_all("table")):
        rows_cells: List[List[str]] = []
        for tr in tbl.find_all("tr"):
            cells = [tidy_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
            if any(cells):
                rows_cells.append(cells)
        if len(rows_cells) < 4:
            continue

        header_idx = None
        ccy_col_map: Dict[str, int] = {}
        for ri in range(min(4, len(rows_cells))):
            row_up = [re.sub(r"[^A-Z]", "", c.upper()) for c in rows_cells[ri]]
            if "USD" in row_up and "SGD" in row_up:
                header_idx = ri
                for ci, code in enumerate(row_up):
                    if code in ("USD", "EUR", "GBP", "AUD", "NZD", "SGD", "HKD", "CNH", "JPY", "CHF", "CAD"):
                        ccy_col_map[code] = ci
                break

        if header_idx is None or "USD" not in ccy_col_map or "SGD" not in ccy_col_map:
            continue

        usd_col = ccy_col_map["USD"]
        sgd_col = ccy_col_map["SGD"]
        cand_usd: Dict[str, float] = {}
        cand_sgd: Dict[str, float] = {}

        for r in rows_cells[header_idx + 1 :]:
            tk = tenor_key(r[0]) if r else None
            if not tk:
                continue
            if usd_col < len(r):
                u_dec = num_dec(r[usd_col])
                if u_dec is not None:
                    cand_usd[tk] = round(u_dec * 100.0, 4)
            if sgd_col < len(r):
                s_pct = rate_pct_sgd(r[sgd_col])
                if s_pct is not None:
                    cand_sgd[tk] = s_pct

        cand_usd = {k: round(v * 100.0, 4) for k, v in clean_usd({k: v / 100.0 for k, v in cand_usd.items()}).items()}
        cand_sgd = clean_sgd(cand_sgd)

        if len(cand_usd) + len(cand_sgd) > len(best_usd) + len(best_sgd):
            best_usd = cand_usd
            best_sgd = cand_sgd
            best_method = f"dom-table-{ti}"

    return best_usd, best_sgd, best_method


def _parse_cimb_my_df_tables(html_text: str) -> Tuple[Dict[str, float], Dict[str, float], str]:
    """Tier 2: Parse pandas.read_html tables checking BOTH DataFrame.columns and top data rows."""
    best_usd: Dict[str, float] = {}
    best_sgd: Dict[str, float] = {}
    best_method = ""

    for ti, raw_df in enumerate(tables_from_html(html_text or "")):
        df = df_to_str_frame(raw_df).reset_index(drop=True)
        if df.shape[0] < 4 or df.shape[1] < 6:
            continue

        if isinstance(raw_df.columns, pd.MultiIndex):
            col_headers = [safe_str(x) for x in raw_df.columns.get_level_values(-1)]
        else:
            col_headers = [safe_str(x) for x in raw_df.columns]

        candidate_grids: List[Tuple[str, List[str], pd.DataFrame]] = [
            (f"df-cols-{ti}", col_headers, df),
        ]
        for hr in range(min(3, len(df))):
            candidate_grids.append((f"df-row{hr}-{ti}", df.iloc[hr].tolist(), df.iloc[hr + 1 :].reset_index(drop=True)))

        for label, hdrs, body_df in candidate_grids:
            hdr_codes = [re.sub(r"[^A-Z]", "", tidy_text(h).upper()) for h in hdrs]
            if "USD" not in hdr_codes or "SGD" not in hdr_codes:
                continue
            usd_col = hdr_codes.index("USD")
            sgd_col = hdr_codes.index("SGD")
            cand_usd: Dict[str, float] = {}
            cand_sgd: Dict[str, float] = {}
            for ri in range(len(body_df)):
                row_vals = body_df.iloc[ri].tolist()
                tk = tenor_key(row_vals[0]) if row_vals else None
                if not tk:
                    continue
                if usd_col < len(row_vals):
                    u_dec = num_dec(row_vals[usd_col])
                    if u_dec is not None:
                        cand_usd[tk] = round(u_dec * 100.0, 4)
                if sgd_col < len(row_vals):
                    s_pct = rate_pct_sgd(row_vals[sgd_col])
                    if s_pct is not None:
                        cand_sgd[tk] = s_pct

            cand_usd = {k: round(v * 100.0, 4) for k, v in clean_usd({k: v / 100.0 for k, v in cand_usd.items()}).items()}
            cand_sgd = clean_sgd(cand_sgd)
            if len(cand_usd) + len(cand_sgd) > len(best_usd) + len(best_sgd):
                best_usd = cand_usd
                best_sgd = cand_sgd
                best_method = label

    return best_usd, best_sgd, best_method


def _parse_cimb_my_rendered_text(text: str) -> Tuple[Dict[str, float], Dict[str, float], str]:
    """Tier 3: Positional currency-column parser over rendered page text."""
    t = tidy_text(text)
    m_start = re.search(r"Foreign\s+Currency\s+Fixed\s+Deposit", t, re.I)
    if not m_start:
        return {}, {}, ""
    seg = t[m_start.start() : m_start.start() + 5000]
    m_hdr = re.search(
        r"%\s*p\.a\.?\s+((?:(?:USD|EUR|GBP|AUD|NZD|SGD|HKD|CNH|JPY|CHF|CAD)[#*]?\s+){4,12})",
        seg,
        re.I,
    )
    if not m_hdr:
        return {}, {}, ""
    ccy_tokens = [re.sub(r"[^A-Z]", "", tok.upper()) for tok in m_hdr.group(1).split() if tok.strip()]
    if "USD" not in ccy_tokens or "SGD" not in ccy_tokens:
        return {}, {}, ""
    usd_idx = ccy_tokens.index("USD")
    sgd_idx = ccy_tokens.index("SGD")
    n_cols = len(ccy_tokens)

    body = seg[m_hdr.end() :]
    tenor_pat = re.compile(
        r"\b((?:1\s*Day|Day|1\s*Week|Week|(?:1[0-2]|[1-9])\s*Months?|Month))\b",
        re.I,
    )
    matches = list(tenor_pat.finditer(body))
    cand_usd: Dict[str, float] = {}
    cand_sgd: Dict[str, float] = {}

    for idx, m in enumerate(matches):
        tk = tenor_key(m.group(1))
        if not tk:
            continue
        end_pos = matches[idx + 1].start() if idx + 1 < len(matches) else min(len(body), m.end() + 180)
        chunk = body[m.end() : end_pos]
        nums = re.findall(r"\b\d{1,2}\.\d{2}\b", chunk)
        if len(nums) < min(n_cols, max(usd_idx, sgd_idx) + 1):
            continue
        u_dec = num_dec(nums[usd_idx])
        if u_dec is not None:
            cand_usd[tk] = round(u_dec * 100.0, 4)
        s_pct = rate_pct_sgd(nums[sgd_idx])
        if s_pct is not None:
            cand_sgd[tk] = s_pct

    cand_usd = {k: round(v * 100.0, 4) for k, v in clean_usd({k: v / 100.0 for k, v in cand_usd.items()}).items()}
    cand_sgd = clean_sgd(cand_sgd)
    return cand_usd, cand_sgd, "rendered-text" if (cand_usd or cand_sgd) else ""


async def fetch_cimb_my_quotes(default_date_str: str, run_ts_sgt: str) -> Tuple[Optional[Dict[str, str]], Optional[Dict[str, str]]]:
    """Fetch both USD and SGD board rates from CIMB Malaysia's Foreign Currency Fixed Deposit table."""
    best_usd: Dict[str, float] = {}
    best_sgd: Dict[str, float] = {}
    best_date = default_date_str
    best_raw_eff: Optional[str] = None
    best_source = ""
    best_method = ""
    errors: List[str] = []

    for url in CIMB_MY_URLS:
        candidates: List[Tuple[str, str, str]] = []
        try:
            resp = http_get(url, timeout=35, referer="https://www.cimb.com.my/")
            plain_txt = BeautifulSoup(resp.text, "lxml").get_text(" ", strip=True)
            candidates.append(("http", resp.text, plain_txt))
        except Exception as e:
            errors.append(f"http({url}): {e}")

        if not candidates or "Foreign Currency Fixed Deposit" not in candidates[-1][2]:
            try:
                pw_html, pw_text = await render_page_playwright(
                    url,
                    expand_keywords=("Foreign Currency Fixed Deposit", "Foreign Currency"),
                    wait_ms=2500,
                    timeout_ms=45000,
                )
                candidates.append(("playwright", pw_html, pw_text))
            except Exception as e:
                errors.append(f"playwright({url}): {e}")

        for transport, h_doc, t_doc in candidates:
            eff_date, raw_eff = _extract_cimb_my_effective_date(t_doc or h_doc, default_date_str)
            for parser_fn in (
                lambda: _parse_cimb_my_dom_tables(h_doc),
                lambda: _parse_cimb_my_df_tables(h_doc),
                lambda: _parse_cimb_my_rendered_text(t_doc or BeautifulSoup(h_doc, "lxml").get_text(" ", strip=True)),
            ):
                u_rates, s_rates, method = parser_fn()
                if len(u_rates) + len(s_rates) > len(best_usd) + len(best_sgd):
                    best_usd = u_rates
                    best_sgd = s_rates
                    best_date = eff_date
                    best_raw_eff = raw_eff
                    best_source = f"{transport}:{url}"
                    best_method = method
            if len(best_usd) >= 8 and len(best_sgd) >= 8:
                break
        if len(best_usd) >= 8 and len(best_sgd) >= 8:
            break

    eff_note = f"Board effective {best_raw_eff}; " if best_raw_eff else ""
    base_note = (
        f"Foreign Currency Fixed Deposit board rate ({eff_note}min RM10,000 equivalent; "
        f"1D placement via branch only; parser={best_method}; retrieved {run_ts_sgt})"
    )

    usd_row: Optional[Dict[str, str]] = None
    sgd_row: Optional[Dict[str, str]] = None

    if len(best_usd) >= 4:
        usd_row = build_csv_row(
            date_quoted=best_date,
            bank="CIMB MY",
            ccy="USD",
            rate_type="Board rate",
            rates_pct=best_usd,
            min_deposit="",
            valid_until="",
            notes=base_note,
        )
        print(f"[USD CIMB MY] OK (effective={best_date}, tenors={len(best_usd)}, method={best_method})")
    else:
        print(f"[USD CIMB MY] NO QUALIFYING DATA (tenors={len(best_usd)}, errors={errors[:2]})")

    if len(best_sgd) >= 4:
        sgd_row = build_csv_row(
            date_quoted=best_date,
            bank="CIMB MY",
            ccy="SGD",
            rate_type="Board rate",
            rates_pct=best_sgd,
            min_deposit="",
            valid_until="",
            notes=base_note,
        )
        print(f"[SGD CIMB MY] OK (effective={best_date}, tenors={len(best_sgd)}, method={best_method})")
    else:
        print(f"[SGD CIMB MY] NO QUALIFYING DATA (tenors={len(best_sgd)}, errors={errors[:2]})")

    return usd_row, sgd_row


# ========================= USD EXTRACTORS (v13) =========================
_CCY_RE = r"(?:USD|US\$|U\.S\.|S\$|SGD|RM|MYR|\$|\u20ac|\u00a3)"


def deposit_bands(lab: str) -> List[float]:
    s = str(lab)
    out: List[float] = []
    for m in re.finditer(r"(?:" + _CCY_RE + r"\s*)?(\d[\d,']*(?:\.\d+)?)\s*(K|M|k|m)?\b", s):
        raw, suf = m.group(1), m.group(2)
        n = float(raw.replace(",", "").replace("'", ""))
        pre = s[max(0, m.start() - 4) : m.start()]
        has_ccy = bool(re.search(_CCY_RE + r"\s*$", pre))
        grouped = ("," in raw) or ("'" in raw)
        if suf in ("K", "k"):
            n *= 1000.0
        elif suf in ("M", "m"):
            n *= 1000000.0
        elif not (has_ccy or grouped) and n < 1000:
            continue
        if n >= 1000:
            out.append(n)
    return out


def is_band_label(lab: str) -> bool:
    s = str(lab)
    if not deposit_bands(s):
        return False
    return bool(
        re.search(
            r"above|and above|or more|onwards|below|under|less than|up to|first|next|\bto\b|[-\u2013\u2014/]|>=|<=|>|<|\bmin(?:imum)?\b|\bband\b|\btier\b",
            s,
            re.I,
        )
    )


def pick_band(labels: List[str], amount: float = USD_AMOUNT) -> Optional[int]:
    if not labels:
        return None
    best_idx = None
    best_score = -1.0
    for idx, lab in enumerate(labels):
        s = tidy_text(lab)
        nums = deposit_bands(s)
        if not nums:
            continue
        lo = min(nums)
        hi = max(nums) if len(nums) > 1 else None
        if re.search(r"above|and above|or more|onwards|>=|>", s, re.I):
            if amount >= lo and lo >= best_score:
                best_score = lo
                best_idx = idx
        elif hi is not None and hi > lo:
            if lo <= amount <= hi and lo >= best_score:
                best_score = lo
                best_idx = idx
        elif amount >= lo and lo >= best_score:
            best_score = lo
            best_idx = idx
    return best_idx


def parse_usd_tenor_grid(
    html_text: str,
    amount: float = USD_AMOUNT,
    require_usd: bool = True,
) -> Dict[str, float]:
    best: Dict[str, float] = {}
    for raw_df in tables_from_html(html_text or ""):
        df = df_to_str_frame(raw_df).reset_index(drop=True)
        flat = " ".join(df.values.ravel().tolist())
        if require_usd and not re.search(r"\bUSD\b|US\$|U\.S\.\s*Dollar", flat, re.I):
            continue

        # Orientation A: Tenors across top header/rows, deposit bands down rows
        hdr_candidates = [
            [safe_str(x) for x in (raw_df.columns.get_level_values(-1) if isinstance(raw_df.columns, pd.MultiIndex) else raw_df.columns)]
        ] + [df.iloc[r].tolist() for r in range(min(3, len(df)))]

        for h_idx, h_vals in enumerate(hdr_candidates):
            t_keys = [tenor_key(x) for x in h_vals]
            if sum(k is not None for k in t_keys) < 3:
                continue
            start_r = 0 if h_idx == 0 else h_idx
            band_rows: List[Tuple[int, str]] = []
            for ri in range(start_r, len(df)):
                lab = tidy_text(df.iloc[ri, 0])
                if is_band_label(lab):
                    band_rows.append((ri, lab))
            chosen_ri = None
            if band_rows:
                sel = pick_band([b[1] for b in band_rows], amount=amount)
                if sel is not None:
                    chosen_ri = band_rows[sel][0]
            else:
                for ri in range(start_r, len(df)):
                    if re.search(r"\bUSD\b|board|promo|rate", tidy_text(df.iloc[ri, 0]), re.I):
                        chosen_ri = ri
                        break
            if chosen_ri is not None:
                vals = df.iloc[chosen_ri].tolist()
                cand: Dict[str, float] = {}
                for ci, tk in enumerate(t_keys):
                    if tk and ci < len(vals):
                        d = num_dec(vals[ci])
                        if d is not None:
                            cand[tk] = d
                cand = clean_usd(cand)
                if len(cand) > len(best):
                    best = cand

        # Orientation B: Tenors down first column, deposit bands across header
        if df.shape[1] >= 2:
            col0_keys = [tenor_key(x) for x in df.iloc[:, 0].tolist()]
            if sum(k is not None for k in col0_keys) >= 3:
                col_hdrs = [safe_str(x) for x in (raw_df.columns.get_level_values(-1) if isinstance(raw_df.columns, pd.MultiIndex) else raw_df.columns)]
                band_cols = [(ci, tidy_text(col_hdrs[ci])) for ci in range(1, len(col_hdrs)) if is_band_label(col_hdrs[ci])]
                target_ci = None
                if band_cols:
                    sel = pick_band([b[1] for b in band_cols], amount=amount)
                    if sel is not None:
                        target_ci = band_cols[sel][0]
                else:
                    for ci, h in enumerate(col_hdrs):
                        if re.search(r"\bUSD\b|rate|p\.a", tidy_text(h), re.I):
                            target_ci = ci
                            break
                if target_ci is not None:
                    cand = {}
                    for ri, tk in enumerate(col0_keys):
                        if tk and target_ci < df.shape[1]:
                            d = num_dec(df.iloc[ri, target_ci])
                            if d is not None:
                                cand[tk] = d
                    cand = clean_usd(cand)
                    if len(cand) > len(best):
                        best = cand

    return {k: round(v * 100.0, 4) for k, v in best.items()}


async def fetch_usd_quotes(date_str: str, run_ts_sgt: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []

    # 1. OCBC SG (USD)
    try:
        url = "https://www.ocbc.com/personal-banking/deposits/fixed-deposit-account"
        h, _ = await render_page_playwright(url, expand_keywords=("Foreign Currency", "Time Deposit"))
        rates = parse_usd_tenor_grid(h, require_usd=True)
        if len(rates) >= 3:
            rows.append(build_csv_row(date_str, "OCBC SG", "USD", "Promo / special", rates, "5,000", "", f"OCBC USD Time Deposit (retrieved {run_ts_sgt})"))
            print("[USD OCBC SG] OK")
        else:
            print("[USD OCBC SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[USD OCBC SG] FAILED: {e}")

    # 2. UOB SG (USD)
    try:
        url = "https://www.uob.com.sg/personal/save/fixed-deposits/foreign-currency-fixed-deposit.page"
        h, _ = await render_page_playwright(url, expand_keywords=("US Dollar", "USD"))
        rates = parse_usd_tenor_grid(h, amount=USD_AMOUNT, require_usd=True)
        if len(rates) >= 3:
            rows.append(build_csv_row(date_str, "UOB SG", "USD", "Board rate", rates, "250,000", "", f"UOB USD FD top band >=250k (retrieved {run_ts_sgt})"))
            print("[USD UOB SG] OK")
        else:
            print("[USD UOB SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[USD UOB SG] FAILED: {e}")

    # 3. DBS SG (USD)
    try:
        url = "https://www.dbs.com.sg/personal/rates-online/foreign-currency-fixed-deposit.page"
        resp = http_get(url)
        rates = parse_usd_tenor_grid(resp.text, amount=USD_AMOUNT, require_usd=True)
        if len(rates) >= 3:
            rows.append(build_csv_row(date_str, "DBS SG", "USD", "Board rate", rates, "500,000", "", f"DBS USD FD board rate (retrieved {run_ts_sgt})"))
            print("[USD DBS SG] OK")
        else:
            print("[USD DBS SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[USD DBS SG] FAILED: {e}")

    # 4. Bank of East Asia (USD)
    try:
        url = "https://www.hkbea.com.sg/html/en/beasg-rates-fcy-fixed-deposit-rates-include.html"
        resp = http_get(url)
        rates = parse_usd_tenor_grid(resp.text, amount=USD_AMOUNT, require_usd=True)
        if len(rates) >= 3:
            rows.append(build_csv_row(date_str, "Bank of East Asia", "USD", "Board rate", rates, "10,000", "", f"BEA USD FD rate (retrieved {run_ts_sgt})"))
            print("[USD Bank of East Asia] OK")
        else:
            print("[USD Bank of East Asia] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[USD Bank of East Asia] FAILED: {e}")

    # 5. Maybank SG (USD)
    try:
        url = "https://www.maybank2u.com.sg/en/rates/deposits/foreign-currency-time-deposit.page"
        h, _ = await render_page_playwright(url, expand_keywords=("US Dollar", "USD"))
        rates = parse_usd_tenor_grid(h, amount=USD_AMOUNT, require_usd=True)
        if len(rates) >= 3:
            rows.append(build_csv_row(date_str, "Maybank SG", "USD", "Board rate", rates, "100,000", "", f"Maybank SG USD Time Deposit Tier 3 (retrieved {run_ts_sgt})"))
            print("[USD Maybank SG] OK")
        else:
            print("[USD Maybank SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[USD Maybank SG] FAILED: {e}")

    # 6. CIMB SG (USD)
    try:
        url = "https://www.cimb.com.sg/en/personal/help-support/rates-charges/rates/foreign-currency-fixed-deposit-rates.html"
        h, _ = await render_page_playwright(url, expand_keywords=("USD", "Foreign Currency"))
        rates = parse_usd_tenor_grid(h, amount=USD_AMOUNT, require_usd=True)
        if len(rates) >= 3:
            rows.append(build_csv_row(date_str, "CIMB SG", "USD", "Promo / special", rates, "10,000", "", f"CIMB SG USD FD rate (retrieved {run_ts_sgt})"))
            print("[USD CIMB SG] OK")
        else:
            print("[USD CIMB SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[USD CIMB SG] FAILED: {e}")

    # 7. Citibank SG (USD)
    try:
        url = "https://www.citibank.com.sg/wealth-management/citigold/privilges-and-offers/promotions/"
        h, _ = await render_page_playwright(url, expand_keywords=("Time Deposit", "USD"))
        rates = parse_usd_tenor_grid(h, amount=USD_AMOUNT, require_usd=True)
        if len(rates) >= 2:
            rows.append(build_csv_row(date_str, "Citibank SG", "USD", "Promo / special", rates, "5,000", "", f"Citibank SG USD Citigold promo (retrieved {run_ts_sgt})"))
            print("[USD Citibank SG] OK")
        else:
            print("[USD Citibank SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[USD Citibank SG] FAILED: {e}")

    # 8. SC SG (USD)
    try:
        url = "https://www.sc.com/sg/save/time-deposits/foreign-currency-time-deposit/"
        h, _ = await render_page_playwright(url, expand_keywords=("US Dollar", "USD"))
        rates = parse_usd_tenor_grid(h, amount=USD_AMOUNT, require_usd=True)
        if len(rates) >= 2:
            rows.append(build_csv_row(date_str, "SC SG", "USD", "Promo / special", rates, "25,000", "", f"SC SG USD Time Deposit (retrieved {run_ts_sgt})"))
            print("[USD SC SG] OK")
        else:
            print("[USD SC SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[USD SC SG] FAILED: {e}")

    # 9. BOC SG (USD)
    try:
        url = "https://www.bankofchina.com/sg/bocinfo/bi3/bi31/"
        resp = http_get(url)
        soup = BeautifulSoup(resp.text, "lxml")
        sub_url = url
        for a in soup.find_all("a", href=True):
            if re.search(r"fixed\s+deposit|time\s+deposit|usd|foreign\s+currency", tidy_text(a.get_text()), re.I):
                sub_url = urljoin(url, a["href"])
                break
        sub_resp = http_get(sub_url)
        rates = parse_usd_tenor_grid(sub_resp.text, amount=USD_AMOUNT, require_usd=True)
        if len(rates) >= 3:
            rows.append(build_csv_row(date_str, "BOC SG", "USD", "Promo / special", rates, "2,000", "", f"BOC SG USD FD rate (retrieved {run_ts_sgt})"))
            print("[USD BOC SG] OK")
        else:
            print("[USD BOC SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[USD BOC SG] FAILED: {e}")

    return rows


# ========================= SGD EXTRACTORS (v1.7.2) =========================
def parse_dbs_sgd_exact_grid(html_text: str) -> Dict[str, float]:
    """DBS SGD exact band parser for S$500,000 - S$999,999 (allows valid uniform 0.05%-5.00% board rates)."""
    best: Dict[str, float] = {}
    for raw_df in tables_from_html(html_text or ""):
        df = df_to_str_frame(raw_df).reset_index(drop=True)
        if df.shape[1] < 2:
            continue
        col_hdrs = [safe_str(x) for x in (raw_df.columns.get_level_values(-1) if isinstance(raw_df.columns, pd.MultiIndex) else raw_df.columns)]
        col0_keys = [tenor_key(x) for x in df.iloc[:, 0].tolist()]
        if sum(k is not None for k in col0_keys) >= 5:
            target_ci = None
            for ci, h in enumerate(col_hdrs):
                nums = band_amounts_sgd(h)
                if len(nums) >= 2 and abs(min(nums) - 500000) < 1 and 999000 <= max(nums) <= 1000000:
                    target_ci = ci
                    break
            if target_ci is not None:
                cand: Dict[str, float] = {}
                for ri, tk in enumerate(col0_keys):
                    if tk and target_ci < df.shape[1]:
                        v = rate_pct_sgd(df.iloc[ri, target_ci])
                        if v is not None:
                            cand[tk] = v
                cand = clean_sgd(cand)
                if len(cand) > len(best):
                    best = cand
    return best


def band_amounts_sgd(lab: str) -> List[float]:
    return [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", tidy_text(lab))]


def parse_bea_sgd_html(html_text: str) -> Dict[str, float]:
    """Extract Bank of East Asia SGD S$250,000 - $499,999.99 column via DOM <tr>/<th>/<td> lookup."""
    soup = BeautifulSoup(html_text or "", "lxml")
    best: Dict[str, float] = {}
    for tbl in soup.find_all("table"):
        rows_cells = [
            [tidy_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
            for tr in tbl.find_all("tr")
        ]
        rows_cells = [r for r in rows_cells if any(r)]
        if len(rows_cells) < 4:
            continue
        target_ci = None
        hdr_row = 0
        for ri in range(min(3, len(rows_cells))):
            for ci, cell in enumerate(rows_cells[ri]):
                nums = band_amounts_sgd(cell)
                if len(nums) >= 2 and abs(min(nums) - 250000) < 1 and 499998 <= max(nums) <= 500001:
                    target_ci = ci
                    hdr_row = ri
                    break
            if target_ci is not None:
                break
        if target_ci is None:
            continue
        cand: Dict[str, float] = {}
        for r in rows_cells[hdr_row + 1 :]:
            tk = tenor_key(r[0]) if r else None
            if tk and target_ci < len(r):
                v = rate_pct_sgd(r[target_ci])
                if v is not None:
                    cand[tk] = v
        cand = clean_sgd(cand)
        if len(cand) > len(best):
            best = cand
    return best


def parse_cimb_sg_sgd_html(html_text: str) -> Dict[str, float]:
    """Extract CIMB SG Preferred Banking Online Promo S$10,000+ rates from sgd-fixed-deposit-rates.html."""
    soup = BeautifulSoup(html_text or "", "lxml")
    best: Dict[str, float] = {}
    for tbl in soup.find_all("table"):
        rows_cells = [
            [tidy_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
            for tr in tbl.find_all("tr")
        ]
        rows_cells = [r for r in rows_cells if any(r)]
        if len(rows_cells) < 3:
            continue
        pref_ci = None
        hdr_row = 0
        for ri in range(min(3, len(rows_cells))):
            for ci, cell in enumerate(rows_cells[ri]):
                if re.search(r"Preferred\s+Banking", cell, re.I):
                    pref_ci = ci
                    hdr_row = ri
                    break
            if pref_ci is not None:
                break
        if pref_ci is None:
            continue
        cand: Dict[str, float] = {}
        for r in rows_cells[hdr_row + 1 :]:
            tk = tenor_key(r[0]) if r else None
            if tk and pref_ci < len(r):
                v = rate_pct_sgd(r[pref_ci])
                if v is not None:
                    cand[tk] = v
        cand = clean_sgd(cand)
        if len(cand) > len(best):
            best = cand
    return best


def parse_generic_sgd_table(html_text: str, preferred_band: Optional[Tuple[float, float]] = None) -> Dict[str, float]:
    best: Dict[str, float] = {}
    for raw_df in tables_from_html(html_text or ""):
        df = df_to_str_frame(raw_df).reset_index(drop=True)
        if df.shape[1] < 2:
            continue
        col_hdrs = [safe_str(x) for x in (raw_df.columns.get_level_values(-1) if isinstance(raw_df.columns, pd.MultiIndex) else raw_df.columns)]
        col0_keys = [tenor_key(x) for x in df.iloc[:, 0].tolist()]
        if sum(k is not None for k in col0_keys) < 3:
            continue
        target_ci = 1
        if preferred_band is not None:
            lo_t, hi_t = preferred_band
            for ci, h in enumerate(col_hdrs):
                nums = band_amounts_sgd(h)
                if nums and abs(min(nums) - lo_t) < 1 and (hi_t is None or abs(max(nums) - hi_t) < 2):
                    target_ci = ci
                    break
        cand: Dict[str, float] = {}
        for ri, tk in enumerate(col0_keys):
            if tk and target_ci < df.shape[1]:
                v = rate_pct_sgd(df.iloc[ri, target_ci])
                if v is not None:
                    cand[tk] = v
        cand = clean_sgd(cand)
        if len(cand) > len(best):
            best = cand
    return best


async def fetch_sgd_quotes(date_str: str, run_ts_sgt: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []

    # 1. UOB SG (SGD)
    try:
        url = "https://www.uob.com.sg/personal/save/fixed-deposits/singapore-dollar-fixed-deposit.page"
        h, _ = await render_page_playwright(url, expand_keywords=("Singapore Dollar", "Fixed Deposit"))
        rates = parse_generic_sgd_table(h)
        if len(rates) >= 3:
            rows.append(build_csv_row(date_str, "UOB SG", "SGD", "Board rate", rates, "", "", f"UOB SGD Fixed Deposit (retrieved {run_ts_sgt})"))
            print("[SGD UOB SG] OK")
        else:
            print("[SGD UOB SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[SGD UOB SG] FAILED: {e}")

    # 2. DBS SG (SGD)
    try:
        url = "https://www.dbs.com.sg/personal/rates-online/fixed-deposit-rate-singapore-dollar.page"
        resp = http_get(url)
        rates = parse_dbs_sgd_exact_grid(resp.text)
        if len(rates) >= 5:
            rows.append(build_csv_row(date_str, "DBS SG", "SGD", "Board rate", rates, "500,000", "", f"DBS SGD FD S$500k-S$999,999 tier (retrieved {run_ts_sgt})"))
            print("[SGD DBS SG] OK")
        else:
            print("[SGD DBS SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[SGD DBS SG] FAILED: {e}")

    # 3. OCBC SG (SGD)
    try:
        url = "https://www.ocbc.com/personal-banking/deposits/fixed-deposit-account"
        h, _ = await render_page_playwright(url, expand_keywords=("Singapore Dollar", "Online"))
        rates = parse_generic_sgd_table(h)
        if len(rates) >= 3:
            rows.append(build_csv_row(date_str, "OCBC SG", "SGD", "Promo / special", rates, "20,000", "", f"OCBC SGD Online FD rate (retrieved {run_ts_sgt})"))
            print("[SGD OCBC SG] OK")
        else:
            print("[SGD OCBC SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[SGD OCBC SG] FAILED: {e}")

    # 4. Bank of East Asia (SGD)
    try:
        url = "https://www.hkbea.com.sg/html/en/beasg-rates-sgd-fixed-deposit-rates-include.html"
        h, _ = await render_page_playwright(url)
        rates = parse_bea_sgd_html(h)
        if len(rates) >= 3:
            rows.append(build_csv_row(date_str, "Bank of East Asia", "SGD", "Board rate", rates, "250,000", "", f"BEA SGD FD S$250k-S$499,999.99 tier (retrieved {run_ts_sgt})"))
            print("[SGD Bank of East Asia] OK")
        else:
            print("[SGD Bank of East Asia] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[SGD Bank of East Asia] FAILED: {e}")

    # 5. BOC SG (SGD)
    try:
        url = "https://www.bankofchina.com/sg/bocinfo/bi3/bi31/"
        resp = http_get(url)
        soup = BeautifulSoup(resp.text, "lxml")
        sub_url = url
        for a in soup.find_all("a", href=True):
            if re.search(r"sgd|singapore\s+dollar|fixed\s+deposit", tidy_text(a.get_text()), re.I):
                sub_url = urljoin(url, a["href"])
                break
        sub_resp = http_get(sub_url)
        rates = parse_generic_sgd_table(sub_resp.text)
        if len(rates) >= 3:
            rows.append(build_csv_row(date_str, "BOC SG", "SGD", "Promotion / special", rates, str(BOC_SGD_AMOUNT), "", f"BOC SG SGD FD rate (retrieved {run_ts_sgt})"))
            print("[SGD BOC SG] OK")
        else:
            print("[SGD BOC SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[SGD BOC SG] FAILED: {e}")

    # 6. Citibank SG (SGD)
    try:
        url = "https://www.citibank.com.sg/wealth-management/citigold/privilges-and-offers/promotions/"
        h, _ = await render_page_playwright(url, expand_keywords=("Time Deposit", "SGD"))
        rates = parse_generic_sgd_table(h)
        if len(rates) >= 2:
            rows.append(build_csv_row(date_str, "Citibank SG", "SGD", "Citigold promotion", rates, "", "", f"Citibank SG Citigold SGD promo (retrieved {run_ts_sgt})"))
            print("[SGD Citibank SG] OK")
        else:
            print("[SGD Citibank SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[SGD Citibank SG] FAILED: {e}")

    # 7. SC SG (SGD)
    try:
        url = "https://www.sc.com/sg/save/time-deposits/singapore-dollar-time-deposit/"
        h, _ = await render_page_playwright(url, expand_keywords=("Priority", "Fresh Funds"))
        rates = parse_generic_sgd_table(h)
        if len(rates) >= 2:
            rows.append(build_csv_row(date_str, "SC SG", "SGD", "Promo / special", rates, "25,000", "", f"SC SG Priority Banking SGD promo (retrieved {run_ts_sgt})"))
            print("[SGD SC SG] OK")
        else:
            print("[SGD SC SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[SGD SC SG] FAILED: {e}")

    # 8. CIMB SG (SGD)
    try:
        url = "https://www.cimb.com.sg/en/personal/help-support/rates-charges/rates/sgd-fixed-deposit-rates.html"
        h, _ = await render_page_playwright(url, expand_keywords=("Preferred Banking", "Online"))
        rates = parse_cimb_sg_sgd_html(h)
        if len(rates) >= 3:
            rows.append(build_csv_row(date_str, "CIMB SG", "SGD", "Preferred Banking rate", rates, "10,000", "", f"CIMB SG Preferred Banking Online Promo S$10,000+ (retrieved {run_ts_sgt})"))
            print("[SGD CIMB SG] OK")
        else:
            print("[SGD CIMB SG] NO QUALIFYING DATA")
    except Exception as e:
        print(f"[SGD CIMB SG] FAILED: {e}")

    return rows


# ========================= PIPELINE ENTRYPOINT =========================
async def scrape_all(mode: str, date_str: str, run_ts_sgt: str) -> List[Dict[str, str]]:
    collected: List[Dict[str, str]] = []

    # Shared CIMB MY FCFD scrape (returns both USD and SGD from the same board)
    cimb_my_usd, cimb_my_sgd = await fetch_cimb_my_quotes(date_str, run_ts_sgt)

    if mode in ("all", "usd"):
        print("Running USD automated extractors...")
        usd_rows = await fetch_usd_quotes(date_str, run_ts_sgt)
        if cimb_my_usd is not None:
            usd_rows.append(cimb_my_usd)
        collected.extend(usd_rows)

    if mode in ("all", "sgd"):
        print("Running SGD automated extractors...")
        sgd_rows = await fetch_sgd_quotes(date_str, run_ts_sgt)
        if cimb_my_sgd is not None:
            sgd_rows.append(cimb_my_sgd)
        collected.extend(sgd_rows)

    return [r for r in collected if r.get("Bank", "").strip() not in SKIP_AUTO_BANKS]


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch USD & SGD FD quotes into history CSV")
    parser.add_argument("--mode", choices=["all", "usd", "sgd"], default="all")
    parser.add_argument("--force", action="store_true", help="Bypass FOMC/Friday schedule gate")
    args = parser.parse_args()

    now_sgt = get_sgt_now()
    today_sgt = now_sgt.date()
    date_str = now_sgt.strftime("%d %b %Y")
    run_ts_sgt = now_sgt.strftime("%Y-%m-%d %H:%M SGT")

    if not args.force:
        ok, reason = should_run_today(today_sgt, FOMC_CSV)
        if not ok:
            print(f"Schedule gate skipped run ({today_sgt}): {reason}")
            return 0
        print(f"Schedule gate passed ({today_sgt}): {reason}")

    print(f"Starting FD quote pipeline (mode={args.mode}, force={args.force}, run={run_ts_sgt})")
    print(f"Skipping automated cloud scrape for: {sorted(SKIP_AUTO_BANKS)}")

    merge_bootstrap_into_history(BOOTSTRAP_CSV, HISTORY_CSV)
    scraped = asyncio.run(scrape_all(args.mode, date_str, run_ts_sgt))
    added = append_unique_rows(HISTORY_CSV, scraped)
    print(f"Completed. Scraped rows: {len(scraped)} | New unique rows added to {HISTORY_CSV}: {added}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
