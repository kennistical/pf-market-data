#!/usr/bin/env python3
"""Automated USD & SGD Fixed Deposit quote retrieval, bootstrap merge, and archival script."""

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
from bs4.element import NavigableString, Tag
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
CANCELLED_MARKERS = {"cancelled", "canceled"}
NON_DECISION_MARKERS = (
    "non-decision",
    "non decision",
    "non_decision",
    "strategy",
    "no rate decision",
    "no-decision",
    "no decision",
    "not anticipated",
)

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


def is_cancelled_fomc_row(row: Dict[str, str]) -> bool:
    for col in ("Action", "Decision Type", "Cycle Phase", "Announced?"):
        if (row.get(col) or "").strip().lower() in CANCELLED_MARKERS:
            return True
    return False


def is_non_decision_fomc_row(row: Dict[str, str]) -> bool:
    for col in ("Decision Type", "Action", "Cycle Phase"):
        val = (row.get(col) or "").strip().lower()
        if any(marker in val for marker in NON_DECISION_MARKERS):
            return True
    return False


def load_fomc_dates(fomc_path: Path) -> List[dt.date]:
    if not fomc_path.exists():
        return []
    dates: List[dt.date] = []
    skipped_cancelled = 0
    skipped_non_decision = 0
    with fomc_path.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if is_cancelled_fomc_row(row):
                skipped_cancelled += 1
                continue
            if is_non_decision_fomc_row(row):
                skipped_non_decision += 1
                continue
            d = parse_any_date(row.get("Announcement Date"))
            if d:
                dates.append(d)
    if skipped_cancelled:
        print(f"FOMC loader: skipped {skipped_cancelled} cancelled row(s) in {fomc_path}")
    if skipped_non_decision:
        print(f"FOMC loader: skipped {skipped_non_decision} non-decision row(s) in {fomc_path}")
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


# ========================= CSV MERGE & DEDUP =========================
def standardize_bank_label(bank: str | None) -> str:
    cleaned = re.sub(r"\s+", " ", str(bank or "")).strip()
    if cleaned.lower() == "dbs":
        return "DBS SG"
    return cleaned


def canonical_key(row: Dict[str, str]) -> Tuple[str, str, str, str]:
    return (
        norm_date_key(row.get("Date Quoted", "")),
        standardize_bank_label(row.get("Bank", "")).lower(),
        row.get("Ccy", "").strip().upper(),
        row.get("Type", "").strip().lower(),
    )


def maybank_my_key(row: Dict[str, str]) -> Optional[Tuple[str, str, str]]:
    bank = standardize_bank_label(row.get("Bank", "")).lower()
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
        rows = [{col: (r.get(col) or "") for col in fieldnames} for r in reader]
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
        if d is not None:
            date_group = 0
            date_order = -d.toordinal()
        else:
            date_group = 1
            date_order = row.get("Date Quoted", "").strip().lower()

        bank = standardize_bank_label(row.get("Bank", "")).lower()
        ccy = row.get("Ccy", "").strip().upper()
        rtype = row.get("Type", "").strip().lower()

        if date_group == 0:
            return (0, date_order, "", bank, ccy, rtype)
        return (1, 0, date_order, bank, ccy, rtype)

    return sorted(rows, key=_sort_key)


def _normalize_and_dedup_rows(
    fieldnames: List[str], rows: List[Dict[str, str]]
) -> List[Dict[str, str]]:
    """Normalize 'DBS' -> 'DBS SG' and deduplicate rows by canonical_key while filling blanks."""
    merged_by_key: Dict[Tuple[str, str, str, str], Dict[str, str]] = {}
    for raw in rows:
        item = {col: (raw.get(col) or "") for col in fieldnames}
        item["Bank"] = standardize_bank_label(item.get("Bank", ""))
        ck = canonical_key(item)
        if ck not in merged_by_key:
            merged_by_key[ck] = item
        else:
            existing = merged_by_key[ck]
            for col in fieldnames:
                if not (existing.get(col) or "").strip() and (item.get(col) or "").strip():
                    existing[col] = item[col]
    return sort_fd_rows(list(merged_by_key.values()))


def merge_bootstrap_into_history(bootstrap_path: Path, history_path: Path) -> int:
    """Merge bootstrap rows into history without overwriting existing history rows or creating dups."""
    history_path.parent.mkdir(parents=True, exist_ok=True)
    h_fields, h_raw_rows = read_csv_rows(history_path)
    fieldnames = h_fields if h_fields else list(CSV_COLUMNS)
    h_rows = _normalize_and_dedup_rows(fieldnames, h_raw_rows)

    if not bootstrap_path.exists() or bootstrap_path.stat().st_size == 0:
        if not history_path.exists() or h_rows != h_raw_rows:
            write_csv_rows(history_path, fieldnames, h_rows)
        return 0

    _, b_raw_rows = read_csv_rows(bootstrap_path)
    if not b_raw_rows:
        if h_rows != h_raw_rows:
            write_csv_rows(history_path, fieldnames, h_rows)
        return 0

    b_rows = _normalize_and_dedup_rows(fieldnames, b_raw_rows)
    seen_keys = {canonical_key(r) for r in h_rows}
    seen_mbmy = {k for r in h_rows if (k := maybank_my_key(r)) is not None}

    merged_count = 0
    to_prepend: List[Dict[str, str]] = []
    for br in b_rows:
        ck = canonical_key(br)
        mk = maybank_my_key(br)
        if ck in seen_keys:
            continue
        if mk is not None and mk in seen_mbmy:
            continue
        to_prepend.append({col: br.get(col, "") for col in fieldnames})
        seen_keys.add(ck)
        if mk is not None:
            seen_mbmy.add(mk)
        merged_count += 1

    combined = sort_fd_rows(to_prepend + h_rows)
    if merged_count > 0 or not history_path.exists() or combined != h_raw_rows:
        write_csv_rows(history_path, fieldnames, combined)
        if merged_count > 0:
            print(f"Merged {merged_count} unique bootstrap row(s) from {bootstrap_path} into {history_path}")
        elif combined != h_raw_rows:
            print(f"Normalized & sorted {len(combined)} row(s) in {history_path}")
    else:
        print(f"Bootstrap merge check: 0 new rows needed (all bootstrap records already present in {history_path})")
    return merged_count


def append_unique_rows(history_path: Path, new_rows: List[Dict[str, str]]) -> int:
    fieldnames, raw_existing = read_csv_rows(history_path)
    existing_rows = _normalize_and_dedup_rows(fieldnames, raw_existing)

    if not new_rows:
        if existing_rows != raw_existing:
            write_csv_rows(history_path, fieldnames, existing_rows)
        return 0

    seen_keys = {canonical_key(r) for r in existing_rows}
    seen_mbmy = {k for r in existing_rows if (k := maybank_my_key(r)) is not None}

    added = 0
    for nr in new_rows:
        normalized_nr = {col: str(nr.get(col, "")) for col in fieldnames}
        normalized_nr["Bank"] = standardize_bank_label(normalized_nr.get("Bank", ""))
        if normalized_nr.get("Bank", "").strip() in SKIP_AUTO_BANKS:
            continue
        ck = canonical_key(normalized_nr)
        mk = maybank_my_key(normalized_nr)
        if ck in seen_keys or (mk is not None and mk in seen_mbmy):
            continue
        existing_rows.append(normalized_nr)
        seen_keys.add(ck)
        if mk is not None:
            seen_mbmy.add(mk)
        added += 1

    sorted_final = sort_fd_rows(existing_rows)
    if added > 0 or sorted_final != raw_existing:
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
    t = re.sub(r"[#*†‡]+", "", str(s or ""))
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return None
    if re.fullmatch(r"(?:day|days)", t, re.I):
        return "1D"
    if re.fullmatch(r"(?:week|weeks|wk|wks)", t, re.I):
        return "1W"
    if re.fullmatch(r"(?:month|months|mth|mths)", t, re.I):
        return "1M"
    if re.fullmatch(r"(?:year|years|yr|yrs)", t, re.I):
        return "1Y"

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
    t = str(x).replace(",", "").strip().replace("%", "")
    if t.lower() in ("nan", "-", "", "n.a.", "na", "nil", "n/a"):
        return None
    m = re.search(r"\d{1,2}(?:\.\d{1,5})?", t)
    if not m:
        return None
    v = float(m.group())
    return None if v <= 0 or v > 15 else round(v / 100.0, 6)


def rate_pct_sgd(value) -> Optional[float]:
    if value is None:
        return None
    s = str(value).replace(",", "").replace("%", "").strip()
    if s.lower() in ("", "nan", "n/a", "na", "-", "nil", "none"):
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


def tables_from_html(h: str, displayed_only: bool = True) -> List[pd.DataFrame]:
    try:
        return pd.read_html(io.StringIO(h), displayed_only=displayed_only)
    except Exception:
        try:
            return pd.read_html(io.StringIO(h))
        except Exception:
            return []


def http_get(url: str, timeout: int = 45, verify: bool = True) -> requests.Response:
    headers = {
        "User-Agent": UA,
        "Accept-Language": "en-SG,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Connection": "close",
    }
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
    row["Bank"] = standardize_bank_label(bank)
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


# ========================= USD PARSER HELPERS (v13) =========================
_CCY_RE = r"(?:USD|US\$|U\.S\.|S\$|SGD|RM|MYR|\$|\u20ac|\u00a3)"


def band_amounts(lab: str) -> List[float]:
    return [float(x.replace(",", "").replace("'", "")) for x in re.findall(r"\d[\d,']*(?:\.\d+)?", str(lab))]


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


def pick_band(labels: List[str]) -> Optional[int]:
    if not labels:
        return None
    best, best_lo = None, -1.0
    for i, lab in enumerate(labels):
        n = band_amounts(lab)
        if not n:
            continue
        lo, hi = min(n), (max(n) if len(n) > 1 else None)
        if len(n) == 1:
            if re.search(r"above|and above|or more|onwards|>=|>", str(lab), re.I):
                hi = None
            elif re.search(r"below|under|less than|up to|first|<", str(lab), re.I):
                lo, hi = 0.0, n[0]
            else:
                hi = None
        if lo <= USD_AMOUNT and (hi is None or USD_AMOUNT <= hi):
            return i
        if lo <= USD_AMOUNT and lo > best_lo:
            best, best_lo = i, lo
    if best is not None:
        return best
    tops = [(max(band_amounts(l)) if band_amounts(l) else -1, i) for i, l in enumerate(labels)]
    return max(tops)[1] if tops else None


def pick_uob_band(labels: List[str]) -> int:
    if not labels:
        return 0
    best, best_lo = None, -1.0
    for i, lab in enumerate(labels):
        n = band_amounts(lab)
        if not n:
            continue
        lo = min(n)
        if lo <= UOB_TOP_BAND_FLOOR and lo > best_lo:
            best, best_lo = i, lo
    return best if best is not None else (pick_band(labels) or 0)


def pick_col_band(labels: List[str]) -> int:
    tops = [(i, max(band_amounts(lab))) for i, lab in enumerate(labels) if band_amounts(lab)]
    if not tops:
        return 0
    for i, top in tops:
        if USD_AMOUNT <= top:
            return i
    return max(tops, key=lambda x: x[1])[0]


def walk_obj(o, path=""):
    if isinstance(o, dict):
        yield path, o
        for k, v in o.items():
            yield from walk_obj(v, f"{path}.{k}")
    elif isinstance(o, list):
        for i, v in enumerate(o):
            yield from walk_obj(v, f"{path}[{i}]")


def usd_dicts(j):
    out = []
    for p, d in walk_obj(j):
        for v in d.values():
            if isinstance(v, str) and re.fullmatch(r"\s*(usd|us ?dollars?|united states dollars?)\s*", v, re.I):
                out.append((p, d))
                break
    return out


def coded_rates(d: dict) -> Dict[str, float]:
    return {tenor_key(k): num_dec(v) for k, v in d.items() if tenor_key(k) and num_dec(v)}


def promo_end(txt: str) -> str:
    if not txt:
        return ""
    t = re.sub(r"\s+", " ", str(txt))
    pats = [
        r"(?:valid(?:\s+(?:until|till|to|through))?|until|till|ends?(?:\s+on)?|expires?(?:\s+on)?|by)\s+(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})",
        r"\d{1,2}\s+[A-Za-z]{3,9}\s*(?:-|\u2013|to)\s*(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})",
    ]
    for p in pats:
        m = re.search(p, t, re.I)
        if m:
            d = parse_any_date(m.group(1))
            if d:
                return d.strftime("%d %b %Y")
    return ""


def ocbc_dom_text(node) -> str:
    chunks: List[str] = []

    def walk(item):
        if isinstance(item, NavigableString):
            v = str(item).strip()
            if v:
                chunks.append(v)
            return
        if not isinstance(item, Tag):
            return
        if item.name in ("script", "style", "noscript", "svg"):
            return
        if item.name == "img":
            label = item.get("alt") or item.get("title") or ""
            if label:
                chunks.append(str(label))
            return
        if item.name == "br":
            chunks.append(" ")
            return
        for child in item.children:
            walk(child)
        if item.name in ("tr", "td", "th", "p", "div", "section", "h1", "h2", "h3", "li"):
            chunks.append(" ")

    walk(node)
    return tidy_text(" ".join(chunks))


def extract_ocbc_usd(today: dt.date, query_date_str: str) -> Optional[Dict[str, str]]:
    url = "https://www.ocbc.com/rates/daily_price_fd.html"
    try:
        resp = http_get(url, timeout=45)
        page_text = ocbc_dom_text(BeautifulSoup(resp.text, "html.parser"))
        m_asat = re.search(r"daily\s+prices\s+as\s+at\s+(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|\d{1,2}/\d{1,2}/\d{4})", page_text, re.I)
        as_at = parse_any_date(m_asat.group(1)) if m_asat else None
        if not as_at or (today - as_at).days > OCBC_MAX_SOURCE_AGE_DAYS or (today - as_at).days < 0:
            return None
        usd_m = re.search(r"USD\s*[-–:]?\s*American\s+Dollar", page_text, re.I)
        aud_m = re.search(r"AUD\s*[-–:]?\s*Australian\s+Dollar", page_text, re.I)
        if not usd_m:
            return None
        sec = page_text[usd_m.start() : (aud_m.start() if aud_m and aud_m.start() > usd_m.start() else len(page_text))]
        band_m = re.search(r"above\s*\$?\s*500\s*,?\s*000", sec, re.I)
        if not band_m:
            return None
        tail = sec[band_m.end() :]
        vd_m = re.search(r"\b(\d{1,2}/\d{1,2}/\d{4})\b", tail)
        if not vd_m:
            return None
        tokens = re.findall(r"(?<![\w,])(?:\d+\.\d+|\d+)(?![\w,])", tail[: vd_m.start()])
        source_tenors = ["1M", "2M", "3M", "5M", "6M", "7M", "8M", "9M", "1Y"]
        if len(tokens) != len(source_tenors):
            return None
        rates_pct: Dict[str, float] = {}
        for t, tok in zip(source_tenors, tokens):
            v = float(tok)
            if v == 0.0:
                continue
            if 1.50 <= v <= 8.00:
                rates_pct[t] = v
        if len(rates_pct) < 7:
            return None
        return build_csv_row(
            date_quoted=query_date_str,
            bank="OCBC SG",
            ccy="USD",
            rate_type="Board rate",
            rates_pct=rates_pct,
            min_deposit="500000",
            notes=f"OCBC FC Time Deposit; tier 'Above $500,000'; as at {as_at.strftime('%d %b %Y')}; value date {vd_m.group(1)}",
        )
    except Exception as e:
        print(f"  [USD OCBC SG] FAILED: {e}")
        return None


def boc_newest_pages(h: str, base: str = "https://www.bankofchina.com/sg/bocinfo/bi3/bi31/"):
    out = []
    for a in BeautifulSoup(h, "lxml").find_all("a", href=True):
        txt = tidy_text(a.get_text(" ", strip=True))
        if not re.search(r"personal\s+time\s+deposit\s+promotion\s+rates?", txt, re.I):
            continue
        if re.search(r"new[- ]to[- ]bank", txt, re.I):
            continue
        m = re.search(r"(?<!\d)(20\d{6})(?!\d)", txt)
        if not m:
            continue
        try:
            d = dt.datetime.strptime(m.group(1), "%Y%m%d").date()
        except Exception:
            continue
        out.append((d, urljoin(base, a["href"])))
    return sorted(set(out), key=lambda x: x[0], reverse=True)


def boc_usd_from_text(h: str) -> Optional[Tuple[Dict[str, float], int]]:
    text = tidy_text(BeautifulSoup(h, "lxml").get_text(" ", strip=True))
    seg = ""
    for m in re.finditer(r"(?<![A-Z])USD(?![A-Z])", text, re.I):
        tail = text[m.start() :]
        if not re.search(r"\b\d+\s+months?\b", tail[:120], re.I):
            continue
        cut = len(tail)
        for nx in ("AUD", "NZD", "EUR", "GBP", "RMB", "CNY"):
            q = re.search(r"\b" + re.escape(nx) + r"\b\s+\d+\s+months?\b", tail[3:], re.I)
            if q:
                cut = min(cut, 3 + q.start())
        seg = tail[:cut]
        break
    if not seg:
        return None
    seg = re.sub(r"^USD\s+(?=\d+\s+months?\b)", "", seg, count=1, flags=re.I)
    tokens = re.findall(r"\b\d+\s+months?\b|\bUSD\s+[\d,]+(?:\.\d+)?\b|\b\d+\.\d+\b", seg, re.I)
    cur_t = cur_amt = None
    cands = {}
    for tok in tokens:
        k = tenor_key(tok)
        if k:
            cur_t = k
            continue
        if re.match(r"USD\b", tok, re.I):
            a = band_amounts(tok)
            cur_amt = max(a) if a else None
            continue
        rt = num_dec(tok)
        if cur_t and cur_amt is not None and rt and cur_amt <= USD_AMOUNT:
            prev = cands.get(cur_t)
            if prev is None or cur_amt > prev[0]:
                cands[cur_t] = (cur_amt, rt)
    rates = clean_usd({k: v for k, (_, v) in cands.items()})
    if not all(k in rates for k in ("1M", "3M", "6M", "9M", "1Y")):
        return None
    md = int(max(m for k, (m, _) in cands.items() if k in rates))
    return {k: v * 100.0 for k, v in rates.items()}, md


def boc_sgd_from_html(h: str) -> Optional[Tuple[Dict[str, float], int]]:
    cands: Dict[str, List[Tuple[float, float]]] = {}
    for table in tables_from_html(h):
        df = table.copy()
        if df.empty:
            continue
        if isinstance(df.columns, pd.MultiIndex):
            headers = [
                " ".join(tidy_text(x) for x in col if tidy_text(x) and not str(x).lower().startswith("unnamed"))
                for col in df.columns
            ]
        else:
            headers = [tidy_text(x) for x in df.columns]
        ccy_i = next((i for i, hd in enumerate(headers) if re.search(r"currency", hd, re.I)), None)
        ten_i = next((i for i, hd in enumerate(headers) if re.search(r"tenor|tenure", hd, re.I)), None)
        min_i = next((i for i, hd in enumerate(headers) if re.search(r"minimum\s+amount|minimum\s+deposit", hd, re.I)), None)
        rt_i = next((i for i, hd in enumerate(headers) if re.search(r"interest\s+rates?|rate\s*\(%|%\s*p\.?a", hd, re.I)), None)
        if None in (ccy_i, ten_i, min_i, rt_i):
            continue
        for _, row in df.iterrows():
            vals = [tidy_text(x) for x in row.tolist()]
            if max(ccy_i, ten_i, min_i, rt_i) >= len(vals):
                continue
            if not re.search(r"\bSGD\b|Singapore\s+Dollar", vals[ccy_i], re.I):
                continue
            tk = tenor_key(vals[ten_i])
            if not tk:
                continue
            am = re.search(r"(?:SGD\s*|S\$\s*)([\d,]+(?:\.\d+)?)", vals[min_i], re.I)
            rt = rate_pct_sgd(vals[rt_i])
            if am and rt is not None:
                cands.setdefault(tk, []).append((float(am.group(1).replace(",", "")), rt))
    if not cands:
        return None
    sel: Dict[str, float] = {}
    mins: List[float] = []
    for t, opts in cands.items():
        opts = sorted(set(opts), key=lambda x: x[0])
        qual = [x for x in opts if x[0] <= BOC_SGD_AMOUNT]
        chosen = qual[-1] if qual else opts[0]
        if t in TENORS:
            sel[t] = chosen[1]
            mins.append(chosen[0])
    if not all(k in sel for k in ("1M", "3M", "6M", "9M", "1Y")):
        return None
    return sel, int(min(mins)) if mins else BOC_SGD_AMOUNT


def parse_ocbc_sgd_online(h: str) -> Dict[str, Tuple[float, str]]:
    found: Dict[str, Tuple[float, str]] = {}
    for table in tables_from_html(h):
        df = table.copy().fillna("")
        if df.empty:
            continue
        headers = [tidy_text(x) for x in (df.columns.get_level_values(-1) if isinstance(df.columns, pd.MultiIndex) else df.columns)]
        hblob = " ".join(headers)
        if not re.search(r"tenure|banking type|interest rate", hblob, re.I):
            for hr in range(min(4, len(df))):
                cand = [tidy_text(x) for x in df.iloc[hr].tolist()]
                b = " ".join(cand)
                if re.search(r"tenure", b, re.I) and re.search(r"banking type", b, re.I):
                    headers, df, hblob = cand, df.iloc[hr + 1 :].reset_index(drop=True), b
                    break
        if not re.search(r"tenure", hblob, re.I) or not re.search(r"banking type", hblob, re.I):
            continue
        col_i = lambda pats: next((i for i, hd in enumerate(headers) if any(re.search(p, hd, re.I) for p in pats)), None)
        ccy_i, ten_i, ch_i = col_i([r"currency"]), col_i([r"tenure"]), col_i([r"banking type"])
        rt_i, min_i = col_i([r"promotion interest rate", r"interest rate"]), col_i([r"minimum placement amount", r"minimum amount"])
        if None in (ten_i, ch_i, rt_i):
            continue
        cur_ccy = ""
        for _, row in df.iterrows():
            vals = [tidy_text(x) for x in row.tolist()]
            if ccy_i is not None and ccy_i < len(vals) and vals[ccy_i]:
                cur_ccy = vals[ccy_i]
            if not re.search(r"singapore\s+dollar|\bSGD\b|S\$", cur_ccy + " " + " ".join(vals), re.I):
                continue
            if not re.search(r"\bonline\b", vals[ch_i] if ch_i < len(vals) else "", re.I):
                continue
            ten_raw = vals[ten_i] if ten_i < len(vals) else ""
            tk = tenor_key(ten_raw) or (tenor_key(f"{int(float(ten_raw))} months") if re.fullmatch(r"\d{1,2}(?:\.0)?", ten_raw) else None)
            rt = rate_pct_sgd(vals[rt_i] if rt_i < len(vals) else "")
            if not tk or rt is None:
                continue
            md = ""
            if min_i is not None and min_i < len(vals):
                mm = re.findall(r"S\$\s*([\d,]+)", vals[min_i], re.I)
                if mm:
                    md = mm[0].replace(",", "")
            found[tk] = (rt, md)
    return found if all(k in found for k in ("6M", "1Y")) else {}


def parse_bea_sgd_html(h: str) -> Dict[str, float]:
    """Extract BEA SGD FD rates for the 250,000-499,999 tier across DOM tables, DataFrames, or text."""
    soup = BeautifulSoup(h, "lxml")

    # 1. Direct DOM table inspection (handles rowspan/colspan headers cleanly)
    for tbl in soup.find_all("table"):
        t_col: Optional[int] = None
        for tr in tbl.find_all("tr"):
            cells = [tidy_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
            for idx, txt in enumerate(cells):
                if re.search(r"250,000(?:\.\d+)?\s*[-–—to]+\s*\$?\s*499,999", txt, re.I):
                    t_col = idx
                    break
            if t_col is not None:
                break

        if t_col is not None:
            cand: Dict[str, float] = {}
            for tr in tbl.find_all("tr"):
                cells = [tidy_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
                if not cells or len(cells) <= t_col:
                    continue
                tk = tenor_key(cells[0]) or next((tenor_key(x) for x in cells[:2] if tenor_key(x)), None)
                rt = rate_pct_sgd(cells[t_col]) if tk else None
                if tk and rt is not None:
                    cand[tk] = rt
            if len(cand) >= 4:
                return clean_sgd(cand)

    # 2. pandas DataFrame fallback
    for tbl in tables_from_html(h, displayed_only=False):
        s = tbl.astype(str).fillna("").reset_index(drop=True)
        hdr_rows: List[List[str]] = []
        if isinstance(tbl.columns, pd.MultiIndex):
            for lvl in range(tbl.columns.nlevels):
                hdr_rows.append([tidy_text(x) for x in tbl.columns.get_level_values(lvl)])
        else:
            hdr_rows.append([tidy_text(x) for x in tbl.columns])
        for hr in range(min(4, len(s))):
            hdr_rows.append([tidy_text(x) for x in s.iloc[hr].tolist()])

        t_col = None
        for hrow in hdr_rows:
            t_col = next(
                (i for i, x in enumerate(hrow) if re.search(r"250,000(?:\.\d+)?\s*[-–—to]+\s*\$?\s*499,999", x, re.I)),
                None,
            )
            if t_col is not None:
                break

        if t_col is not None:
            cand = {}
            for ri in range(len(s)):
                row_vals = [tidy_text(x) for x in s.iloc[ri].tolist()]
                tk = tenor_key(row_vals[0]) if row_vals else None
                rt = rate_pct_sgd(row_vals[t_col]) if tk and t_col < len(row_vals) else None
                if tk and rt is not None:
                    cand[tk] = rt
            if len(cand) >= 4:
                return clean_sgd(cand)

    # 3. Rendered text fallback
    t = tidy_text(soup.get_text(" ", strip=True))
    head = re.search(r"Deposit\s+Amount\s*/\s*Rate\s*\(%\s*p\.a\.\)", t, re.I)
    after = t[head.end() :] if head else t
    first = re.search(r"\b1\s+months?\b", after, re.I)
    if not first:
        return {}
    bands = []
    for m in re.finditer(r"\$?\s*([\d,]+(?:\.\d{1,2})?)\s*(?:-|–|—|to)\s*\$?\s*([\d,]+(?:\.\d{1,2})?)", after[: first.start()], re.I):
        bands.append((float(m.group(1).replace(",", "")), float(m.group(2).replace(",", ""))))
    target_idx = next((i for i, (lo, hi) in enumerate(bands) if abs(lo - 250000) < 1 and 499998 <= hi <= 500001), None)
    if target_idx is None or len(bands) < 3:
        return {}
    data = after[first.start() :]
    stop = re.search(r"\(As\s+at\s+|Foreign\s+Currency\s+Fixed\s+Deposit\s+Rates|Terms\s+and\s+Conditions", data, re.I)
    if stop:
        data = data[: stop.start()]
    matches = list(re.finditer(r"(?<![\w])(?:1|2|3|4|5|6|7|8|9|10|11|12|18|24)\s+months?\b", data, re.I))
    out: Dict[str, float] = {}
    for i, m in enumerate(matches):
        seg = data[m.end() : (matches[i + 1].start() if i + 1 < len(matches) else len(data))]
        vals = re.findall(r"(?<![\w.])(?:\d+\.\d{1,4}|\d+)(?![\w.])", seg)
        if len(vals) < len(bands) or target_idx >= len(vals):
            continue
        tk, rt = tenor_key(m.group(0)), rate_pct_sgd(vals[target_idx])
        if tk and rt is not None:
            out[tk] = rt
    return out if len(out) >= 4 else {}


# ========================= SGD v1.7.2 PARSER HELPERS =========================
def validate_sgd_vector(rates: Dict[str, float]) -> Dict[str, float]:
    """Validate SGD rate percentages (0.01% to 5.00%) without rejecting valid uniform tier columns."""
    return clean_sgd(rates)


def amount_numbers_sgd(label: str) -> List[float]:
    out: List[float] = []
    for m in re.finditer(r"(?:S\$|SGD\s*)?([\d][\d,']*(?:\.\d+)?)\s*(K|M)?\b", str(label), re.I):
        raw, suf = m.group(1), (m.group(2) or "").upper()
        pre = str(label)[max(0, m.start() - 5) : m.start()]
        grouped = "," in raw or "'" in raw
        prefixed = bool(re.search(r"S\$|SGD\s*$", pre, re.I))
        n = float(raw.replace(",", "").replace("'", ""))
        if suf == "K":
            n *= 1000.0
        elif suf == "M":
            n *= 1000000.0
        elif n < 1000 and not (prefixed or grouped):
            continue
        if n >= 1000:
            out.append(n)
    return out


def match_sgd_band(label: str, target: Optional[Tuple[float, Optional[float]]]) -> bool:
    s = tidy_text(label).replace("'", ",").replace("–", "-").replace("—", "-").lower()
    if not target:
        return True
    lo, hi = target
    nums = amount_numbers_sgd(s)
    if not nums:
        return False
    if hi is None:
        return min(nums) >= lo or (re.search(r"above|and above|or more|onwards", s) and max(nums) == lo)
    if len(nums) >= 2:
        return abs(min(nums) - lo) <= max(1.0, lo * 0.002) and abs(max(nums) - hi) <= max(1.0, hi * 0.002)
    return abs(nums[0] - lo) <= max(1.0, lo * 0.002) and bool(re.search(r"up to|below|under|first|less than", s))


def walk_json_records(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from walk_json_records(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from walk_json_records(value)


def rates_from_json_record(record: dict, depth: int = 0) -> Dict[str, float]:
    out: Dict[str, float] = {}
    if not isinstance(record, dict) or depth > 4:
        return out
    for key, value in record.items():
        k = tenor_key(key)
        v = rate_pct_sgd(value)
        if k and v is not None:
            out[k] = v
        if isinstance(value, dict):
            out.update(rates_from_json_record(value, depth + 1))
        elif isinstance(value, list):
            for child in value:
                if isinstance(child, dict):
                    out.update(rates_from_json_record(child, depth + 1))
                    tenor_value = next((tenor_key(x) for x in child.values() if isinstance(x, str) and tenor_key(x)), None)
                    rate_value = next((rate_pct_sgd(x) for x in child.values() if rate_pct_sgd(x) is not None), None)
                    if tenor_value and rate_value is not None:
                        out[tenor_value] = rate_value
    return clean_sgd(out)


def json_sgd_records(payload) -> List[Tuple[str, Dict[str, float]]]:
    found: List[Tuple[str, Dict[str, float]]] = []
    for record in walk_json_records(payload):
        values = [str(v) for v in record.values() if isinstance(v, (str, int, float))]
        if not any(re.fullmatch(r"\s*SGD\s*", v, re.I) for v in values):
            continue
        rr = rates_from_json_record(record)
        if len(rr) >= 3:
            label = " ".join(
                v
                for v in values
                if re.search(r"above|and above|or more|onwards|below|under|less than|up to|first|next|\bto\b|[-–—]|band|tier", v, re.I)
                and amount_numbers_sgd(v)
            )
            found.append((label[:180] or "SGD record - tier not labelled", rr))
    return found


def parse_sgd_tenor_grid(h: str, allow_implicit_currency: bool = True, min_tenors: int = 3) -> List[Dict[str, object]]:
    parsed: List[Dict[str, object]] = []
    for table in tables_from_html(h, displayed_only=False):
        s = table.astype(str).fillna("").reset_index(drop=True)
        flat = " ".join(s.values.ravel().tolist())
        currency_hit = bool(re.search(r"\bSGD\b|S\$|Singapore\s+Dollar", flat, re.I))
        if not currency_hit and not allow_implicit_currency:
            continue

        col_headers = [
            str(x) for x in (table.columns.get_level_values(-1) if isinstance(table.columns, pd.MultiIndex) else table.columns)
        ]
        col_keys = [tenor_key(x) for x in col_headers]
        if sum(x is not None for x in col_keys) >= min_tenors:
            for ri in range(len(s)):
                vals = [str(x) for x in s.iloc[ri].tolist()]
                label = " | ".join(vals[: max(1, min(3, len(vals)))])
                rates = clean_sgd({col_keys[ci]: rate_pct_sgd(vals[ci]) for ci in range(len(col_keys)) if col_keys[ci] and ci < len(vals) and rate_pct_sgd(vals[ci]) is not None})
                if len(rates) >= min_tenors:
                    parsed.append({"rates": rates, "tier": label[:180]})

        for hr in range(min(5, len(s))):
            keys = [tenor_key(x) for x in s.iloc[hr].tolist()]
            if sum(x is not None for x in keys) < min_tenors:
                continue
            for ri in range(hr + 1, len(s)):
                vals = [str(x) for x in s.iloc[ri].tolist()]
                label = " | ".join(vals[: max(1, min(3, len(vals)))])
                rates = clean_sgd({keys[ci]: rate_pct_sgd(vals[ci]) for ci in range(len(keys)) if keys[ci] and ci < len(vals) and rate_pct_sgd(vals[ci]) is not None})
                if len(rates) >= min_tenors:
                    parsed.append({"rates": rates, "tier": label[:180]})

        if s.shape[1] >= 2:
            first = [tenor_key(x) for x in s.iloc[:, 0].tolist()]
            if sum(x is not None for x in first) >= min_tenors:
                headers = [str(x) for x in list(s.columns)]
                for ci in range(1, s.shape[1]):
                    col_label = headers[ci] if ci < len(headers) else ""
                    rates = clean_sgd({first[ri]: rate_pct_sgd(s.iloc[ri, ci]) for ri in range(len(first)) if first[ri] and rate_pct_sgd(s.iloc[ri, ci]) is not None})
                    if len(rates) >= min_tenors:
                        parsed.append({"rates": rates, "tier": col_label[:180]})

    uniq: List[Dict[str, object]] = []
    seen = set()
    for item in parsed:
        sig = tuple(sorted(item["rates"].items()))
        if sig not in seen:
            uniq.append(item)
            seen.add(sig)
    return uniq


def parse_sgd_tenor_rate_pairs(text: str, window: int = 5000) -> Dict[str, float]:
    t = tidy_text(text)
    m = re.search(r"\bSGD\b|S\$|Singapore\s+Dollar", t, re.I)
    seg = t[m.start() : m.start() + window] if m else t[:window]
    pairs = re.findall(r"(\d{1,2}\s*(?:month|mth|week|day|year)s?)\s*(?:fixed\s*deposit)?[^\d%]{0,45}(\d{1,2}(?:\.\d{1,3})?)\s*%", seg, re.I)
    if not pairs:
        pairs = re.findall(r"(\d{1,2}\s*(?:month|mth|week|day|year)s?)\s*[^\d]{0,30}(\d{1,2}\.\d{1,3})", seg, re.I)
    out: Dict[str, float] = {}
    for tn, rv in pairs:
        k = tenor_key(tn)
        v = rate_pct_sgd(rv)
        if k and v is not None and k not in out:
            out[k] = v
    return clean_sgd(out)


def parse_dbs_sgd_exact_grid(h: str) -> Optional[Dict[str, object]]:
    """DBS SGD grid parser targeting S$500,000-S$999,999 across row/column layouts."""
    target = (500000.0, 999999.0)
    best: Optional[Dict[str, object]] = None
    for table in tables_from_html(h, displayed_only=False):
        s = table.astype(str).fillna("").reset_index(drop=True)
        headers = [str(x) for x in (table.columns.get_level_values(-1) if isinstance(table.columns, pd.MultiIndex) else table.columns)]
        header_keys = [tenor_key(x) for x in headers]
        if sum(k is not None for k in header_keys) >= 5:
            for ri in range(len(s)):
                vals = [str(x) for x in s.iloc[ri].tolist()]
                label = " | ".join(vals[: max(1, min(3, len(vals)))])
                if not match_sgd_band(label, target):
                    continue
                rr = validate_sgd_vector(
                    {header_keys[ci]: rate_pct_sgd(vals[ci]) for ci in range(len(header_keys)) if header_keys[ci] and ci < len(vals) and rate_pct_sgd(vals[ci]) is not None}
                )
                if len(rr) >= 5 and (best is None or len(rr) > len(best["rates"])):
                    best = {"rates": rr, "tier": label[:180]}

        for hr in range(min(5, len(s))):
            keys = [tenor_key(x) for x in s.iloc[hr].tolist()]
            if sum(k is not None for k in keys) < 5:
                continue
            for ri in range(hr + 1, len(s)):
                vals = [str(x) for x in s.iloc[ri].tolist()]
                label = " | ".join(vals[: max(1, min(3, len(vals)))])
                if not match_sgd_band(label, target):
                    continue
                rr = validate_sgd_vector(
                    {keys[ci]: rate_pct_sgd(vals[ci]) for ci in range(len(keys)) if keys[ci] and ci < len(vals) and rate_pct_sgd(vals[ci]) is not None}
                )
                if len(rr) >= 5 and (best is None or len(rr) > len(best["rates"])):
                    best = {"rates": rr, "tier": label[:180]}

        if s.shape[1] >= 2:
            first = [tenor_key(x) for x in s.iloc[:, 0].tolist()]
            if sum(x is not None for x in first) >= 5:
                for ci in range(1, s.shape[1]):
                    col_label = headers[ci] if ci < len(headers) else ""
                    col_blob = col_label + " " + " ".join(str(x) for x in s.iloc[: min(2, len(s)), ci].tolist())
                    if not match_sgd_band(col_blob, target):
                        continue
                    rr = validate_sgd_vector(
                        {first[ri]: rate_pct_sgd(s.iloc[ri, ci]) for ri in range(len(first)) if first[ri] and rate_pct_sgd(s.iloc[ri, ci]) is not None}
                    )
                    if len(rr) >= 5 and (best is None or len(rr) > len(best["rates"])):
                        best = {"rates": rr, "tier": col_blob[:180]}
    return best


def parse_cimb_sg_sgd_promo(h: str) -> Dict[str, float]:
    """Parse CIMB SG SGD online promo rates, preferring Preferred Banking (S$10,000+)."""
    preferred: Dict[str, float] = {}
    fallback: Dict[str, float] = {}

    for tbl in tables_from_html(h, displayed_only=False):
        s = tbl.astype(str).fillna("").reset_index(drop=True)
        hdr_rows: List[List[str]] = []
        if isinstance(tbl.columns, pd.MultiIndex):
            for lvl in range(tbl.columns.nlevels):
                hdr_rows.append([tidy_text(x) for x in tbl.columns.get_level_values(lvl)])
        else:
            hdr_rows.append([tidy_text(x) for x in tbl.columns])
        for hr in range(min(4, len(s))):
            hdr_rows.append([tidy_text(x) for x in s.iloc[hr].tolist()])

        pref_col = None
        for hrow in hdr_rows:
            pref_col = next((i for i, hd in enumerate(hrow) if re.search(r"preferred", hd, re.I)), None)
            if pref_col is not None:
                break

        start_ri = 0
        for hr in range(min(4, len(s))):
            if any(re.search(r"tenor|preferred|personal|private\s+wealth", tidy_text(x), re.I) for x in s.iloc[hr].tolist()):
                start_ri = max(start_ri, hr + 1)

        for ri in range(start_ri, len(s)):
            vals = [tidy_text(x) for x in s.iloc[ri].tolist()]
            if not vals:
                continue
            tk = tenor_key(vals[0])
            if not tk:
                continue
            if pref_col is not None and pref_col < len(vals):
                rt = rate_pct_sgd(vals[pref_col])
                if rt is not None:
                    preferred[tk] = rt
            nums = [rate_pct_sgd(v) for v in vals[1:] if rate_pct_sgd(v) is not None]
            if nums:
                fallback[tk] = nums[1] if len(nums) >= 2 else nums[0]

    clean_pref = clean_sgd(preferred)
    if len(clean_pref) >= 2:
        return clean_pref
    return clean_sgd(fallback)


# ========================= CIMB MY FCFD PARSER =========================
_CIMB_MY_CCY_CODES = {"USD", "EUR", "GBP", "AUD", "NZD", "SGD", "HKD", "CNH", "CNY", "JPY", "CHF", "CAD"}


def _extract_cimb_my_ccy_code(cell_text: str) -> Optional[str]:
    cleaned = tidy_text(cell_text).upper()
    if not cleaned:
        return None
    for tok in re.findall(r"\b[A-Z]{3}\b", cleaned):
        if tok in _CIMB_MY_CCY_CODES:
            return tok
    return None


def _expand_tr_cells(tr: Tag) -> List[str]:
    expanded: List[str] = []
    for cell in tr.find_all(["th", "td"]):
        txt = tidy_text(cell.get_text(" ", strip=True))
        try:
            span = max(1, int(cell.get("colspan", 1)))
        except Exception:
            span = 1
        expanded.extend([txt] * span)
    return expanded


def parse_cimb_my_fcfd_html(h: str) -> Tuple[Dict[str, float], Dict[str, float], Optional[dt.date], str]:
    """Parse both USD and SGD board rates (% p.a.) and Effective Date from CIMB MY FCFD HTML."""
    soup = BeautifulSoup(h, "lxml")
    full_txt = tidy_text(soup.get_text(" ", strip=True))

    # Extract published effective date (preferring text near Foreign Currency Fixed Deposit)
    m_fcfd = re.search(r"foreign\s+currency\s+fixed\s+deposit", full_txt, re.I)
    search_scopes = [full_txt[m_fcfd.start() : m_fcfd.start() + 4500], full_txt] if m_fcfd else [full_txt]
    eff_date: Optional[dt.date] = None
    eff_raw = ""
    for scope in search_scopes:
        for pat in (
            r"effective\s+(?:date\s*:?\s*)?(\d{1,2}\s+[A-Za-z]{3,9}\s+20\d{2})",
            r"effective\s+(?:date\s*:?\s*)?(\d{1,2}[-/]\d{1,2}[-/]20\d{2})",
            r"as\s+(?:at|of)\s+(\d{1,2}\s+[A-Za-z]{3,9}\s+20\d{2})",
        ):
            em = re.search(pat, scope, re.I)
            if em:
                d_try = parse_any_date(em.group(1))
                if d_try:
                    eff_date = d_try
                    eff_raw = em.group(1)
                    break
        if eff_date:
            break

    usd_rates_pct: Dict[str, float] = {}
    sgd_rates_pct: Dict[str, float] = {}

    # Tier 1: Direct BeautifulSoup DOM <table> inspection (colspan-aware)
    for tbl in soup.find_all("table"):
        rows = [_expand_tr_cells(tr) for tr in tbl.find_all("tr")]
        rows = [r for r in rows if any(c for c in r)]
        if len(rows) < 3:
            continue
        hdr_idx = None
        ccy_map: Dict[str, int] = {}
        for ri in range(min(6, len(rows))):
            found_map: Dict[str, int] = {}
            for ci, cell in enumerate(rows[ri]):
                code = _extract_cimb_my_ccy_code(cell)
                if code and code not in found_map:
                    found_map[code] = ci
            if len(found_map) >= 3 and ("USD" in found_map or "SGD" in found_map):
                hdr_idx = ri
                ccy_map = found_map
                break
        if hdr_idx is None:
            continue

        u_cand: Dict[str, float] = {}
        s_cand: Dict[str, float] = {}
        for ri in range(hdr_idx + 1, len(rows)):
            r = rows[ri]
            tk = next((tenor_key(c) for c in r[:2] if tenor_key(c)), None)
            if not tk:
                continue
            if "USD" in ccy_map and ccy_map["USD"] < len(r):
                dec = num_dec(r[ccy_map["USD"]])
                if dec is not None:
                    u_cand[tk] = round(dec * 100.0, 4)
            if "SGD" in ccy_map and ccy_map["SGD"] < len(r):
                rt = rate_pct_sgd(r[ccy_map["SGD"]])
                if rt is not None:
                    s_cand[tk] = rt

        u_clean = {k: v * 100.0 for k, v in clean_usd({k: v / 100.0 for k, v in u_cand.items()}).items()}
        s_clean = clean_sgd(s_cand)
        if len(u_clean) > len(usd_rates_pct):
            usd_rates_pct = u_clean
        if len(s_clean) > len(sgd_rates_pct):
            sgd_rates_pct = s_clean

    # Tier 2: pandas.read_html fallback (checks MultiIndex/single columns + top rows)
    if len(usd_rates_pct) < 6 or len(sgd_rates_pct) < 3:
        for tbl in tables_from_html(h, displayed_only=False):
            s = tbl.astype(str).fillna("").reset_index(drop=True)
            hdr_candidates: List[Tuple[List[str], int]] = []
            if isinstance(tbl.columns, pd.MultiIndex):
                for lvl in range(tbl.columns.nlevels):
                    hdr_candidates.append(([tidy_text(x) for x in tbl.columns.get_level_values(lvl)], 0))
            else:
                hdr_candidates.append(([tidy_text(x) for x in tbl.columns], 0))
            for hr in range(min(6, len(s))):
                hdr_candidates.append(([tidy_text(x) for x in s.iloc[hr].tolist()], hr + 1))

            for hrow, data_start in hdr_candidates:
                found_map = {}
                for ci, cell in enumerate(hrow):
                    code = _extract_cimb_my_ccy_code(cell)
                    if code and code not in found_map:
                        found_map[code] = ci
                if len(found_map) < 3 or ("USD" not in found_map and "SGD" not in found_map):
                    continue

                u_cand = {}
                s_cand = {}
                for ri in range(data_start, len(s)):
                    vals = [tidy_text(x) for x in s.iloc[ri].tolist()]
                    tk = next((tenor_key(c) for c in vals[:2] if tenor_key(c)), None)
                    if not tk:
                        continue
                    if "USD" in found_map and found_map["USD"] < len(vals):
                        dec = num_dec(vals[found_map["USD"]])
                        if dec is not None:
                            u_cand[tk] = round(dec * 100.0, 4)
                    if "SGD" in found_map and found_map["SGD"] < len(vals):
                        rt = rate_pct_sgd(vals[found_map["SGD"]])
                        if rt is not None:
                            s_cand[tk] = rt

                u_clean = {k: v * 100.0 for k, v in clean_usd({k: v / 100.0 for k, v in u_cand.items()}).items()}
                s_clean = clean_sgd(s_cand)
                if len(u_clean) > len(usd_rates_pct):
                    usd_rates_pct = u_clean
                if len(s_clean) > len(sgd_rates_pct):
                    sgd_rates_pct = s_clean

    # Tier 3: Case-insensitive rendered text fallback
    if len(usd_rates_pct) < 6 or len(sgd_rates_pct) < 3:
        seg = full_txt[m_fcfd.start() : m_fcfd.start() + 5000] if m_fcfd else full_txt
        hdr_m = re.search(r"((?:[A-Z]{3}\s*[#*]?[\s,|]+){2,}[A-Z]{3}\s*[#*]?)", seg)
        if hdr_m:
            ccys = [c for c in re.findall(r"\b[A-Z]{3}\b", hdr_m.group(1)) if c in _CIMB_MY_CCY_CODES]
            if len(ccys) >= 3:
                after_hdr = seg[hdr_m.end() :]
                row_matches = list(
                    re.finditer(r"(?<![A-Za-z0-9])((?:\d+\s*)?(?:Day|Week|Month|Year)s?)\s*[#*]?", after_hdr, re.I)
                )
                u_cand = {}
                s_cand = {}
                for idx_m, rm in enumerate(row_matches):
                    tk = tenor_key(rm.group(1))
                    if not tk:
                        continue
                    end_pos = row_matches[idx_m + 1].start() if idx_m + 1 < len(row_matches) else min(len(after_hdr), rm.end() + 220)
                    chunk = after_hdr[rm.end() : end_pos]
                    cells = re.findall(r"\d+\.\d+|\d+|(?<!\w)-(?!\w)|n/?a", chunk, re.I)
                    if "USD" in ccys and len(usd_rates_pct) < 6:
                        ui = ccys.index("USD")
                        if ui < len(cells):
                            dec = num_dec(cells[ui])
                            if dec is not None:
                                u_cand[tk] = round(dec * 100.0, 4)
                    if "SGD" in ccys and len(sgd_rates_pct) < 3:
                        si = ccys.index("SGD")
                        if si < len(cells):
                            rt = rate_pct_sgd(cells[si])
                            if rt is not None:
                                s_cand[tk] = rt
                if len(usd_rates_pct) < 6:
                    u_clean = {k: v * 100.0 for k, v in clean_usd({k: v / 100.0 for k, v in u_cand.items()}).items()}
                    if len(u_clean) > len(usd_rates_pct):
                        usd_rates_pct = u_clean
                if len(sgd_rates_pct) < 3:
                    s_clean = clean_sgd(s_cand)
                    if len(s_clean) > len(sgd_rates_pct):
                        sgd_rates_pct = s_clean

    return usd_rates_pct, sgd_rates_pct, eff_date, eff_raw


# ========================= ASYNC PLAYWRIGHT SCRAPER =========================
async def scrape_all(mode: str, today: dt.date, query_date_str: str) -> List[Dict[str, str]]:
    collected: List[Dict[str, str]] = []

    async with async_playwright() as pw:
        br = await pw.chromium.launch(
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--disable-http2",
            ]
        )
        ctx = await br.new_context(
            user_agent=UA,
            locale="en-SG",
            viewport={"width": 1440, "height": 2200},
            extra_http_headers={"Accept-Language": "en-SG,en;q=0.9"},
        )
        await ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")

        async def page_html(
            url: str,
            wait: int = 7000,
            wait_for: Optional[str] = None,
            capture_json: bool = False,
            include_frames: bool = False,
        ):
            p = await ctx.new_page()
            captured: List[dict] = []
            if capture_json:
                async def on_response(resp):
                    ct = (resp.headers or {}).get("content-type", "")
                    if "json" in ct.lower():
                        try:
                            payload = await resp.json()
                            captured.append({"url": resp.url, "json": payload})
                        except Exception:
                            pass
                p.on("response", on_response)
            try:
                await p.goto(url, wait_until="domcontentloaded", timeout=90000)
                if wait_for:
                    try:
                        await p.wait_for_selector(wait_for, timeout=20000)
                    except Exception:
                        pass
                await p.wait_for_timeout(wait)
                html_out = await p.content()
                if include_frames:
                    frames_html: List[str] = [html_out]
                    for fr in p.frames:
                        try:
                            f_html = await fr.content()
                            if f_html and f_html not in frames_html:
                                frames_html.append(f_html)
                        except Exception:
                            pass
                    return frames_html
                return (html_out, captured) if capture_json else html_out
            finally:
                await p.close()

        async def fetch_json_in_page(page_url: str, api_url: str) -> Optional[dict]:
            p = await ctx.new_page()
            try:
                await p.goto(page_url, wait_until="domcontentloaded", timeout=90000)
                await p.wait_for_timeout(4000)
                return await p.evaluate(
                    """async (u) => {
                        const r = await fetch(u, {credentials:'include'});
                        try { return await r.json(); } catch(e) { return null; }
                    }""",
                    api_url,
                )
            finally:
                await p.close()

        cimb_my_cache: Optional[Tuple[Dict[str, float], Dict[str, float], Optional[dt.date], str, str]] = None

        async def get_cimb_my_fcfd() -> Tuple[Dict[str, float], Dict[str, float], Optional[dt.date], str, str]:
            nonlocal cimb_my_cache
            if cimb_my_cache is not None:
                return cimb_my_cache

            cimb_urls = [
                "https://www.cimb.com.my/en/personal/help-support/rates-charges/interest-rates-charges/interest-rates/fixed-deposit-account.html",
                "https://www.cimb.com.my/en/business/help-support/rates-charges/interest-rates-charges/interest-rates/fixed-deposit-account.html",
            ]
            best_usd: Dict[str, float] = {}
            best_sgd: Dict[str, float] = {}
            best_eff: Optional[dt.date] = None
            best_eff_raw = ""
            diag_parts: List[str] = []

            for u in cimb_urls:
                html_candidates: List[Tuple[str, str]] = []
                p = await ctx.new_page()
                try:
                    await p.goto(u, wait_until="domcontentloaded", timeout=90000)
                    await p.wait_for_timeout(5000)
                    # Scroll and expand any collapsed Foreign Currency / Fixed Deposit accordions
                    await p.evaluate(
                        """() => {
                            window.scrollTo(0, document.body.scrollHeight / 2);
                            const els = Array.from(document.querySelectorAll('button, [role="button"], a, summary, .accordion-header, .cmp-accordion__button'));
                            for (const el of els) {
                                const t = (el.innerText || el.textContent || '').toLowerCase();
                                if (t.includes('foreign currency') || t.includes('fixed deposit')) {
                                    const exp = el.getAttribute('aria-expanded');
                                    if (exp === 'false' || exp === null) {
                                        try { el.click(); } catch (e) {}
                                    }
                                }
                            }
                        }"""
                    )
                    await p.wait_for_timeout(4000)
                    html_candidates.append(("pw-main", await p.content()))
                    for fi, fr in enumerate(p.frames):
                        try:
                            fh = await fr.content()
                            if fh:
                                html_candidates.append((f"pw-frame{fi}", fh))
                        except Exception:
                            pass
                except Exception as e:
                    diag_parts.append(f"pw_err={type(e).__name__}")
                finally:
                    await p.close()

                try:
                    resp_http = http_get(u, timeout=30)
                    if resp_http.text:
                        html_candidates.append(("http", resp_http.text))
                except Exception as e:
                    diag_parts.append(f"http_err={type(e).__name__}")

                for src_tag, cand_h in html_candidates:
                    u_r, s_r, e_dt, e_raw = parse_cimb_my_fcfd_html(cand_h)
                    n_tbl = cand_h.lower().count("<table")
                    diag_parts.append(f"{src_tag}:len={len(cand_h)},tbl={n_tbl},u={len(u_r)},s={len(s_r)}")
                    if len(u_r) > len(best_usd):
                        best_usd = u_r
                    if len(s_r) > len(best_sgd):
                        best_sgd = s_r
                    if e_dt and not best_eff:
                        best_eff = e_dt
                        best_eff_raw = e_raw
                    if len(best_usd) >= 6 and len(best_sgd) >= 3 and best_eff:
                        break
                if len(best_usd) >= 6 and len(best_sgd) >= 3:
                    break

            cimb_my_cache = (best_usd, best_sgd, best_eff, best_eff_raw, "; ".join(diag_parts[:6]))
            return cimb_my_cache

        # ---------------- USD EXTRACTORS ----------------
        if mode in ("all", "usd"):
            print("Running USD automated extractors...")

            ocbc_usd = extract_ocbc_usd(today, query_date_str)
            if ocbc_usd:
                collected.append(ocbc_usd)
                print("  [USD OCBC SG] OK")

            try:
                j = await fetch_json_in_page(
                    "https://www.uobgroup.com/online-rates/foreign-currency-fixed-deposits.page",
                    "https://www.uobgroup.com/data-api-rates/data-api/fcfd?dcr=/online-rates/data/foreign-currency-fixed-deposits",
                )
                if j:
                    recs = [d for _, d in usd_dicts(j)]
                    if recs:
                        labs = [str(d.get("RATERANGE") or d.get("rateRange") or "") for d in recs]
                        i = pick_uob_band(labs)
                        d = recs[i]
                        out = clean_usd(coded_rates(d))
                        if len(out) >= 5:
                            eff_dt = parse_any_date(str(d.get("CURRENTDATE") or ""))
                            eff_note = f"; effective date {eff_dt.strftime('%d %b %Y')}" if eff_dt else ""
                            collected.append(
                                build_csv_row(
                                    query_date_str,
                                    "UOB SG",
                                    "USD",
                                    "Board rate",
                                    {k: v * 100.0 for k, v in out.items()},
                                    min_deposit="250000",
                                    notes=f"Online FCFD feed; band '{labs[i].strip()}'{eff_note}",
                                )
                            )
                            print("  [USD UOB SG] OK")
            except Exception as e:
                print(f"  [USD UOB SG] FAILED: {e}")

            try:
                h = await page_html("https://www.dbs.com.sg/personal/rates-online/foreign-currency-fixed-deposits.page", wait=9000)
                best = None
                for t in tables_from_html(h):
                    s = df_to_str_frame(t)
                    if not re.search(r"\bUSD\b|US ?Dollar", safe_join(" ", s.values.ravel()), re.I):
                        continue
                    for hr in range(min(3, len(s))):
                        row_hdr = [safe_str(x) for x in s.iloc[hr].tolist()]
                        keys = [tenor_key(x) for x in row_hdr]
                        if sum(k is not None for k in keys) < 3:
                            continue
                        cands = []
                        for r in range(hr + 1, len(s)):
                            row_vals = [safe_str(x) for x in s.iloc[r].tolist()]
                            lab = row_vals[0] if row_vals else ""
                            if not is_band_label(lab):
                                continue
                            out = clean_usd({k: num_dec(v) for k, v in zip(keys, row_vals) if k and num_dec(v)})
                            if len(out) >= 5:
                                cands.append((lab, out))
                        if len(cands) >= 2 and (best is None or len(cands) > len(best)):
                            best = cands
                if best:
                    idx = pick_col_band([l for l, _ in best])
                    lab, out = best[idx]
                    amts = deposit_bands(lab)
                    md = str(int(min(amts))) if amts else "250000"
                    collected.append(
                        build_csv_row(
                            query_date_str,
                            "DBS SG",
                            "USD",
                            "Board rate",
                            {k: v * 100.0 for k, v in out.items()},
                            min_deposit=md,
                            notes="FCFD board; Highest band taken, rate is INDICATIVE, confirm with the bank (date sourced from query/run date)",
                        )
                    )
                    print("  [USD DBS SG] OK")
            except Exception as e:
                print(f"  [USD DBS SG] FAILED: {e}")

            try:
                h = await page_html(
                    "https://www.hkbea.com.sg/html/en/beasg-rates-foreign-currency-fixed-deposit-rates.html",
                    wait=9000,
                    wait_for="table",
                )
                for t in tables_from_html(h):
                    s = t.astype(str)
                    if not re.search(r"\bUSD\b|US ?Dollar", " ".join(s.values.ravel()), re.I):
                        continue
                    hdrs = [str(x) for x in t.columns]
                    keys = [tenor_key(x) for x in hdrs]
                    if sum(k is not None for k in keys) < 4 and len(s) > 0:
                        keys = [tenor_key(x) for x in s.iloc[0].values]
                    if sum(k is not None for k in keys) < 4:
                        continue
                    for _, row in s.iterrows():
                        if re.search(r"\bUSD\b|US ?Dollar", " ".join(row.values), re.I):
                            out = clean_usd({k: num_dec(v) for k, v in zip(keys, row.values) if k and num_dec(v)})
                            if len(out) >= 4:
                                collected.append(
                                    build_csv_row(
                                        query_date_str,
                                        "Bank of East Asia",
                                        "USD",
                                        "Board rate",
                                        {k: v * 100.0 for k, v in out.items()},
                                        min_deposit="10000",
                                        notes="FCFD board; USD10K min (date sourced from query/run date)",
                                    )
                                )
                                print("  [USD Bank of East Asia] OK")
                                break
                    else:
                        continue
                    break
            except Exception as e:
                print(f"  [USD Bank of East Asia] FAILED: {e}")

            try:
                mb_url = "https://sslsecure.maybank.com.sg/cgi-bin/mbs/JSPscripts/mbb_rates/islamicFCTD_rate.jsp"
                try:
                    h = http_get(mb_url, verify=False).text
                except Exception:
                    h = await page_html(mb_url, wait=6000)
                seen = []
                for t in tables_from_html(h):
                    s = df_to_str_frame(t)
                    blob = safe_join(" ", s.values.ravel().tolist())
                    hit = s[s.apply(lambda c: c.str.contains("US Dollar", case=False, na=False)).any(axis=1)]
                    for _, rw in hit.iterrows():
                        rw_strs = [safe_str(x) for x in rw.tolist()]
                        vals = [x for x in rw_strs if re.fullmatch(r"\d\.\d{2,4}", x)]
                        if vals:
                            tm = re.search(r"tier\s*([123])", safe_join(" ", rw_strs) + " " + blob, re.I)
                            seen.append((int(tm.group(1)) if tm else None, vals))
                if seen:
                    pick = next((v for n, v in seen if n == MBSG_TIER), seen[-1][1])
                    out = clean_usd(dict(zip(["1M", "2M", "3M", "6M"], [num_dec(x) for x in pick])))
                    if len(out) >= 4:
                        collected.append(
                            build_csv_row(
                                query_date_str,
                                "Maybank SG",
                                "USD",
                                "Board rate",
                                {k: v * 100.0 for k, v in out.items()},
                                min_deposit=str(MBSG_MINDEP),
                                notes=f"FCY Term Deposit-i Tier {MBSG_TIER}; min USD {MBSG_MINDEP:,} (date sourced from query/run date)",
                            )
                        )
                        print("  [USD Maybank SG] OK")
            except Exception as e:
                print(f"  [USD Maybank SG] FAILED: {e}")

            try:
                h = await page_html(
                    "https://www.cimb.com.sg/en/personal/banking-with-us/accounts/fixed-deposit/cimb-foreign-currency-fixed-deposit-account.html"
                )
                txt = tidy_text(BeautifulSoup(h, "lxml").get_text(" ", strip=True))
                hdr = re.search(r"1\s*Month\s+3\s*Months\s+6\s*Months\s+12\s*Months", txt, re.I)
                area = txt[hdr.end() :] if hdr else txt
                m = re.search(r"\bUSD\b(.*?)(?=\bAUD\b|\bGBP\b|$)", area, re.I)
                if m:
                    vals = [float(x) for x in re.findall(r"\b\d+\.\d+\b", m.group(1)) if 1.5 <= float(x) <= 8.0]
                    if len(vals) >= 4:
                        collected.append(
                            build_csv_row(
                                query_date_str,
                                "CIMB SG",
                                "USD",
                                "Promo / special",
                                dict(zip(("1M", "3M", "6M", "1Y"), vals[:4])),
                                min_deposit="10000",
                                notes="Exclusive Online Promotion; min 10,000 units (date sourced from query/run date)",
                            )
                        )
                        print("  [USD CIMB SG] OK")
            except Exception as e:
                print(f"  [USD CIMB SG] FAILED: {e}")

            try:
                usd_cimb_my, _, eff_d, eff_raw, diag = await get_cimb_my_fcfd()
                if len(usd_cimb_my) >= 6:
                    eff_label = eff_d.strftime("%d %b %Y") if eff_d else eff_raw
                    collected.append(
                        build_csv_row(
                            query_date_str,
                            "CIMB MY",
                            "USD",
                            "Board rate",
                            usd_cimb_my,
                            notes=f"FCFD board{'; effective date ' + eff_label if eff_label else ''}",
                        )
                    )
                    print(f"  [USD CIMB MY] OK (quoted={query_date_str}, effective={eff_label or 'n/a'}, tenors={len(usd_cimb_my)})")
                else:
                    print(f"  [USD CIMB MY] NO QUALIFYING DATA ({diag})")
            except Exception as e:
                print(f"  [USD CIMB MY] FAILED: {e}")

            try:
                h = await page_html(
                    "https://www.citibank.com.sg/wealth-management/citigold/privilges-and-offers/promotions/",
                    wait=9000,
                    wait_for="table",
                )
                txt = tidy_text(BeautifulSoup(h, "lxml").get_text(" ", strip=True))
                done = False
                for t in tables_from_html(h):
                    s = t.astype(str).reset_index(drop=True)
                    mask = s.apply(lambda c: c.str.contains(r"\bUSD\b|US\$", case=False, na=False, regex=True)).any(axis=1)
                    for pr in [i for i, v in enumerate(mask.tolist()) if v]:
                        row = list(s.iloc[pr].values)
                        for hdrs in [list(s.columns)] + [list(s.iloc[x].values) for x in range(max(0, pr - 3), pr)]:
                            out = clean_usd({tenor_key(x): num_dec(v) for x, v in zip(map(str, hdrs), row) if tenor_key(x) and num_dec(v)})
                            if len(out) >= 2:
                                collected.append(
                                    build_csv_row(
                                        query_date_str,
                                        "Citibank SG",
                                        "USD",
                                        "Promo / special",
                                        {k: v * 100.0 for k, v in out.items()},
                                        min_deposit="5000",
                                        valid_until=promo_end(txt),
                                        notes="New funds only; USD TD promo; Citigold (date sourced from query/run date)",
                                    )
                                )
                                print("  [USD Citibank SG] OK")
                                done = True
                                break
                        if done:
                            break
                    if done:
                        break
            except Exception as e:
                print(f"  [USD Citibank SG] FAILED: {e}")

            try:
                h = await page_html("https://www.sc.com/sg/save/time-deposits/foreign-currency-time-deposits/", wait=8000)
                txt = tidy_text(BeautifulSoup(h, "lxml").get_text(" ", strip=True))
                tiers = re.findall(r"(Priority Private|Priority|Personal|Premium)\s*(?:Banking|Private Banking)?[^%]{0,18}?(\d{1,2}\.\d{1,2})\s*%", txt, re.I)
                d = {k.title(): float(v) for k, v in tiers if 1.5 <= float(v) <= 8.0}
                rt = d.get(USD_TIER) or d.get("Priority") or d.get("Personal")
                if rt is not None:
                    mt = re.search(r"(\d{1,2})\s*[- ]?month", txt, re.I)
                    tn = tenor_key(mt.group(0)) if mt else "1Y"
                    collected.append(
                        build_csv_row(
                            query_date_str,
                            "SC SG",
                            "USD",
                            "Promo / special",
                            {tn or "1Y": rt},
                            min_deposit=str(SC_USD_MINDEP),
                            valid_until=promo_end(txt),
                            notes=f"USD TD promo, fresh funds, {USD_TIER} tier (date sourced from query/run date)",
                        )
                    )
                    print("  [USD SC SG] OK")
            except Exception as e:
                print(f"  [USD SC SG] FAILED: {e}")

            try:
                h_idx = await page_html("https://www.bankofchina.com/sg/bocinfo/bi3/bi31/")
                pages = boc_newest_pages(h_idx)
                if pages:
                    pub_d, u = pages[0]
                    h2 = await page_html(u)
                    res = boc_usd_from_text(h2)
                    if res:
                        rates_pct, md = res
                        collected.append(
                            build_csv_row(
                                query_date_str,
                                "BOC SG",
                                "USD",
                                "Promo / special",
                                rates_pct,
                                min_deposit=str(md),
                                valid_until=promo_end(tidy_text(BeautifulSoup(h2, "lxml").get_text(" ", strip=True))),
                                notes=f"Promo board effective {pub_d:%d %b %Y}; {u}",
                            )
                        )
                        print("  [USD BOC SG] OK")
            except Exception as e:
                print(f"  [USD BOC SG] FAILED: {e}")

        # ---------------- SGD EXTRACTORS ----------------
        if mode in ("all", "sgd"):
            print("Running SGD automated extractors...")

            try:
                h, captured = await page_html(
                    "https://www.uob.com.sg/personal/save/fixed-deposits/singapore-dollar-fixed-deposit.page",
                    wait=9000,
                    capture_json=True,
                )
                uob_sgd_emitted = False
                json_rows: List[Tuple[str, Dict[str, float]]] = []
                for item in captured:
                    json_rows.extend(json_sgd_records(item.get("json")))
                if json_rows:
                    for label, rr in json_rows[:2]:
                        collected.append(
                            build_csv_row(
                                query_date_str,
                                "UOB SG",
                                "SGD",
                                "Board rate",
                                rr,
                                notes=f"UOB SGD XHR/JSON feed ({label}) (date sourced from query/run date)",
                            )
                        )
                        uob_sgd_emitted = True
                if not uob_sgd_emitted:
                    grids = parse_sgd_tenor_grid(h, allow_implicit_currency=True, min_tenors=3)
                    if grids:
                        best_grid = max(grids, key=lambda x: len(x["rates"]))
                        collected.append(
                            build_csv_row(
                                query_date_str,
                                "UOB SG",
                                "SGD",
                                "Board / promotion rate",
                                best_grid["rates"],
                                notes=f"UOB SGD page table '{best_grid['tier']}' (date sourced from query/run date)",
                            )
                        )
                        uob_sgd_emitted = True
                if not uob_sgd_emitted:
                    txt_sgd = tidy_text(BeautifulSoup(h, "lxml").get_text(" ", strip=True))
                    tx = parse_sgd_tenor_rate_pairs(txt_sgd)
                    if len(tx) >= 3:
                        collected.append(
                            build_csv_row(
                                query_date_str,
                                "UOB SG",
                                "SGD",
                                "Board / promotion rate",
                                tx,
                                notes="UOB SGD page rendered text (date sourced from query/run date)",
                            )
                        )
                        uob_sgd_emitted = True
                if uob_sgd_emitted:
                    print("  [SGD UOB SG] OK")
                else:
                    print("  [SGD UOB SG] NO QUALIFYING DATA")
            except Exception as e:
                print(f"  [SGD UOB SG] FAILED: {e}")

            try:
                h = await page_html(
                    "https://www.dbs.com.sg/personal/rates-online/fixed-deposit-rate-singapore-dollar.page",
                    wait=9000,
                    wait_for="table",
                )
                dbs_sgd = parse_dbs_sgd_exact_grid(h)
                if dbs_sgd:
                    collected.append(
                        build_csv_row(
                            query_date_str,
                            "DBS SG",
                            "SGD",
                            "Board rate",
                            dbs_sgd["rates"],
                            min_deposit="500000",
                            notes=f"DBS SGD exact tier '{dbs_sgd['tier']}' (date sourced from query/run date)",
                        )
                    )
                    print("  [SGD DBS SG] OK")
                else:
                    print("  [SGD DBS SG] NO QUALIFYING DATA")
            except Exception as e:
                print(f"  [SGD DBS SG] FAILED: {e}")

            try:
                try:
                    h = http_get("https://www.ocbc.com/personal-banking/deposits/fixed-deposit-account", timeout=30).text
                except Exception:
                    h = await page_html("https://www.ocbc.com/personal-banking/deposits/fixed-deposit-account", wait=7000)
                parsed = parse_ocbc_sgd_online(h)
                if parsed:
                    md = next((v[1] for v in parsed.values() if v[1]), "20000")
                    collected.append(
                        build_csv_row(
                            query_date_str,
                            "OCBC SG",
                            "SGD",
                            "Online promotion",
                            {k: v[0] for k, v in parsed.items()},
                            min_deposit=md,
                            notes="Official OCBC SGD Time Deposit promotion; Online channel only (date sourced from query/run date)",
                        )
                    )
                    print("  [SGD OCBC SG] OK")
                else:
                    print("  [SGD OCBC SG] NO QUALIFYING DATA")
            except Exception as e:
                print(f"  [SGD OCBC SG] FAILED: {e}")

            # 4. Bank of East Asia SGD (inspect all frames + candidate BEA URLs + DOM/DF/text parsing)
            try:
                bea_urls = [
                    "https://www.hkbea.com.sg/html/en/beasg-rates-sgd-fixed-deposit-rates-include.html",
                    "https://www.hkbea.com.sg/html/en/beasg-rates-sgd-fixed-deposit-rates.html",
                ]
                bea_candidates: List[str] = []
                for b_url in bea_urls:
                    try:
                        bea_candidates.extend(await page_html(b_url, wait=8000, wait_for="table", include_frames=True))
                    except Exception:
                        pass
                    try:
                        bea_candidates.append(http_get(b_url, timeout=30).text)
                    except Exception:
                        pass

                rates: Dict[str, float] = {}
                winning_html = ""
                for candidate_html in bea_candidates:
                    r_try = parse_bea_sgd_html(candidate_html)
                    if len(r_try) >= 4:
                        rates = r_try
                        winning_html = candidate_html
                        break

                if rates:
                    body = tidy_text(BeautifulSoup(winning_html, "lxml").get_text(" ", strip=True))
                    m_asat = re.search(r"\(As\s+at\s+(\d{1,2}-[A-Za-z]{3}-\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})", body, re.I)
                    ad = parse_any_date(m_asat.group(1)) if m_asat else None
                    eff_note = f"; effective date {ad.strftime('%d %b %Y')}" if ad else ""
                    collected.append(
                        build_csv_row(
                            query_date_str,
                            "Bank of East Asia",
                            "SGD",
                            "Board rate",
                            rates,
                            min_deposit="250000",
                            notes=f"Official BEA SGD FD rate table; S$250,000-S$499,999 tier{eff_note}",
                        )
                    )
                    print("  [SGD Bank of East Asia] OK")
                else:
                    print("  [SGD Bank of East Asia] NO QUALIFYING DATA")
            except Exception as e:
                print(f"  [SGD Bank of East Asia] FAILED: {e}")

            try:
                h_idx = await page_html("https://www.bankofchina.com/sg/bocinfo/bi3/bi31/")
                pages = boc_newest_pages(h_idx)
                boc_ok = False
                if pages:
                    pub_d, u = pages[0]
                    h2 = await page_html(u)
                    res = boc_sgd_from_html(h2)
                    if res:
                        rates_pct, md = res
                        collected.append(
                            build_csv_row(
                                query_date_str,
                                "BOC SG",
                                "SGD",
                                "Promotion / special",
                                rates_pct,
                                min_deposit=str(md),
                                valid_until=promo_end(tidy_text(BeautifulSoup(h2, "lxml").get_text(" ", strip=True))),
                                notes=f"Promo board effective {pub_d:%d %b %Y}; SGD table; {u}",
                            )
                        )
                        print("  [SGD BOC SG] OK")
                        boc_ok = True
                if not boc_ok:
                    print("  [SGD BOC SG] NO QUALIFYING DATA")
            except Exception as e:
                print(f"  [SGD BOC SG] FAILED: {e}")

            try:
                _, sgd_cimb_my, eff_d, eff_raw, diag = await get_cimb_my_fcfd()
                if len(sgd_cimb_my) >= 3:
                    eff_label = eff_d.strftime("%d %b %Y") if eff_d else eff_raw
                    collected.append(
                        build_csv_row(
                            query_date_str,
                            "CIMB MY",
                            "SGD",
                            "Board rate",
                            sgd_cimb_my,
                            notes=f"CIMB Malaysia FCFD board; SGD column only{'; effective date ' + eff_label if eff_label else ''}",
                        )
                    )
                    print(f"  [SGD CIMB MY] OK (quoted={query_date_str}, effective={eff_label or 'n/a'}, tenors={len(sgd_cimb_my)})")
                else:
                    print(f"  [SGD CIMB MY] NO QUALIFYING DATA ({diag})")
            except Exception as e:
                print(f"  [SGD CIMB MY] FAILED: {e}")

            try:
                h = await page_html(
                    "https://www.citibank.com.sg/wealth-management/citigold/privilges-and-offers/promotions/",
                    wait=9000,
                    wait_for="table",
                )
                txt = tidy_text(BeautifulSoup(h, "lxml").get_text(" ", strip=True))
                done = False
                for tbl in tables_from_html(h):
                    s = tbl.astype(str).reset_index(drop=True)
                    mask = s.apply(lambda c: c.str.contains(r"\bSGD\b|S\$|Singapore\s+Dollar", case=False, na=False, regex=True)).any(axis=1)
                    for pos in [i for i, v in enumerate(mask.tolist()) if v]:
                        row = list(s.iloc[pos].values)
                        for hdr in [list(s.columns)] + [list(s.iloc[x].values) for x in range(max(0, pos - 4), pos)]:
                            rr = clean_sgd({tenor_key(k): rate_pct_sgd(v) for k, v in zip(map(str, hdr), row) if tenor_key(k) and rate_pct_sgd(v) is not None})
                            if len(rr) >= 2:
                                collected.append(
                                    build_csv_row(
                                        query_date_str,
                                        "Citibank SG",
                                        "SGD",
                                        "Citigold promotion",
                                        rr,
                                        valid_until=promo_end(txt),
                                        notes="Citigold segment SGD promo (date sourced from query/run date)",
                                    )
                                )
                                print("  [SGD Citibank SG] OK")
                                done = True
                                break
                        if done:
                            break
                    if done:
                        break
                if not done:
                    print("  [SGD Citibank SG] NO QUALIFYING DATA")
            except Exception as e:
                print(f"  [SGD Citibank SG] FAILED: {e}")

            try:
                h = await page_html("https://www.sc.com/sg/save/time-deposits/singapore-dollar-time-deposit/", wait=7000)
                t = tidy_text(BeautifulSoup(h, "lxml").get_text(" ", strip=True))
                t = re.sub(r"[\u00B9\u00B2\u00B3\u2070-\u2079]", "", t)
                t = re.sub(r"(Fresh\s+Funds)\s*\d*\s+(Time\s+Deposit\s+Promotion)\s*\d*", r"\1 \2", t, flags=re.I)
                mk = re.search(r"Fresh\s+Funds\s+Time\s+Deposit\s+Promotion", t, re.I)
                sc_ok = False
                if mk:
                    reg = t[mk.start() : mk.start() + 4200]
                    dm = re.search(r"(\d{1,2}\s+[A-Za-z]+\s+20\d{2})\s*(?:-|–|—|to)\s*(\d{1,2}\s+[A-Za-z]+\s+20\d{2})", reg, re.I)
                    sd, ed = (parse_any_date(dm.group(1)), parse_any_date(dm.group(2))) if dm else (None, None)
                    if sd and ed and sd <= today <= ed:
                        rr = {}
                        for m in re.finditer(r"(\d{1,2}\s+months?)\s*[|]?\s*S\$\s*[\d,]+\s*[|]?(.{0,650}?)(?=\s*\d{1,2}\s+months?\s*[|]?\s*S\$|\s*Additional\s+info\b|$)", reg, re.I):
                            pm = re.search(r"Priority\s+Banking\s*:\s*(\d+(?:\.\d{1,3})?)\s*%\s*p\.?a\.?", m.group(2), re.I)
                            if pm and tenor_key(m.group(1)) and rate_pct_sgd(pm.group(1)) is not None:
                                rr[tenor_key(m.group(1))] = rate_pct_sgd(pm.group(1))
                        if rr:
                            collected.append(
                                build_csv_row(
                                    query_date_str,
                                    "SC SG",
                                    "SGD",
                                    "Priority Banking fresh-funds promotion",
                                    rr,
                                    min_deposit="25000",
                                    valid_until=ed.strftime("%d %b %Y"),
                                    notes=f"Priority Banking fresh-funds SGD promo; valid {sd:%d %b %Y} to {ed:%d %b %Y}",
                                )
                            )
                            print("  [SGD SC SG] OK")
                            sc_ok = True
                if not sc_ok:
                    print("  [SGD SC SG] NO QUALIFYING DATA")
            except Exception as e:
                print(f"  [SGD SC SG] FAILED: {e}")

            try:
                h = await page_html(
                    "https://www.cimb.com.sg/en/personal/help-support/rates-charges/rates/sgd-fixed-deposit-rates.html",
                    wait=9000,
                    wait_for="table",
                )
                rr = parse_cimb_sg_sgd_promo(h)
                if len(rr) >= 2:
                    collected.append(
                        build_csv_row(
                            query_date_str,
                            "CIMB SG",
                            "SGD",
                            "Preferred Banking online promo",
                            rr,
                            min_deposit="10000",
                            notes="CIMB SG Preferred Banking online promo; S$10,000+ (date sourced from query/run date)",
                        )
                    )
                    print("  [SGD CIMB SG] OK")
                else:
                    print("  [SGD CIMB SG] NO QUALIFYING DATA")
            except Exception as e:
                print(f"  [SGD CIMB SG] FAILED: {e}")

        await br.close()

    return collected


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch USD & SGD FD quotes into history CSV")
    parser.add_argument("--mode", choices=["all", "usd", "sgd"], default="all")
    parser.add_argument("--force", action="store_true", help="Bypass FOMC/Friday schedule gate")
    args = parser.parse_args()

    now_sgt = get_sgt_now()
    today_sgt = now_sgt.date()
    query_date_str = today_sgt.strftime("%d %b %Y")
    run_ts_sgt = now_sgt.strftime("%Y-%m-%d %H:%M SGT")

    print(f"Starting FD quote pipeline (mode={args.mode}, force={args.force}, run={run_ts_sgt})")
    print(f"Skipping automated cloud scrape for: {sorted(SKIP_AUTO_BANKS)}")

    merge_bootstrap_into_history(BOOTSTRAP_CSV, HISTORY_CSV)

    if not args.force:
        ok, reason = should_run_today(today_sgt, FOMC_CSV)
        print(f"Schedule gate: {'RUN' if ok else 'SKIP'} — {reason}")
        if not ok:
            return 0

    rows = asyncio.run(scrape_all(args.mode, today_sgt, query_date_str))
    added = append_unique_rows(HISTORY_CSV, rows)
    print(f"Completed. Scraped rows: {len(rows)} | New unique rows added to {HISTORY_CSV}: {added}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
