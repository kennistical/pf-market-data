#!/usr/bin/env python3
"""Fetch upcoming Singapore T-bill (3M/6M/1Y) and SGS (MD) bond auctions from MAS API.

Source:   MAS statistics issuance calendar API (public JSON, no key)
          https://eservices.mas.gov.sg/statistics/api/v1/bondsandbills/m/issuancecalendar
Outputs:  data/current/mas_upcoming_auctions.csv (isolated from historical sg_auctions.csv)
Prunes:   Strictly read-only check against data/history/sg_auctions.csv + 14-day buffer
Env vars:
  WRITE                 "true" to write CSV, anything else for DRY RUN (default: false)
  CALENDAR_CSV          target CSV path (default: data/current/mas_upcoming_auctions.csv)
  HISTORY_CSV           read-only priced history path (default: data/history/sg_auctions.csv)
  MAS_CALENDAR_API_URL  optional endpoint override
  CALENDAR_YEARS        optional comma-separated year override (e.g. "2026,2027")
"""

from __future__ import annotations

import csv
import html
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
API_URL = os.environ.get(
    "MAS_CALENDAR_API_URL",
    "https://eservices.mas.gov.sg/statistics/api/v1/bondsandbills/m/issuancecalendar",
).strip()
CALENDAR_CSV = os.environ.get("CALENDAR_CSV", "data/current/mas_upcoming_auctions.csv")
HISTORY_CSV = os.environ.get("HISTORY_CSV", "data/history/sg_auctions.csv")
WRITE = os.environ.get("WRITE", "false").strip().lower() == "true"

TIMEOUT_SECONDS = 45
MAX_ATTEMPTS = 3
PAGE_SIZE = 200
MAX_PAGES = 20
PRUNE_BUFFER_DAYS = 14

REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (pf-market-data)",
    "Accept": "application/json",
    "Accept-Language": "en-SG,en;q=0.9",
}

ALLOWED_RECORD_URL_PREFIXES = (
    "https://www.mas.gov.sg/",
    "https://mas.gov.sg/",
    "https://eservices.mas.gov.sg/",
)

# Exact 4 query groups captured from MAS Auctions & Issuance Calendar
ENDPOINT_GROUPS = (
    "tbill_1y",
    "tbill_6m",
    "tbill_3m",
    "sgs_bonds",
)

# Matches the live 16-column schema in data/current/mas_upcoming_auctions.csv
HEADER = [
    "Auction_Date",
    "Issue_Code",
    "Product_Type",
    "SGS_Type",
    "Tenor_Label",
    "Term_At_Auction",
    "New_Reopen",
    "Announcement_Date",
    "Size_Announcement_Date",
    "Issue_Date",
    "Maturity_Date",
    "ISIN_Code",
    "Status",
    "Source_Year",
    "Source_URL",
    "Last_Checked_UTC",
]

SEMANTIC_FIELDS = [
    "Auction_Date",
    "Issue_Code",
    "Product_Type",
    "SGS_Type",
    "Tenor_Label",
    "Term_At_Auction",
    "New_Reopen",
    "Announcement_Date",
    "Size_Announcement_Date",
    "Issue_Date",
    "Maturity_Date",
    "ISIN_Code",
    "Status",
    "Source_Year",
]

EXISTING_ALIASES: Dict[str, Tuple[str, ...]] = {
    "Auction_Date": ("Auction_Date", "auction_date", "auctiondate"),
    "Issue_Code": ("Issue_Code", "issue_code", "code"),
    "Product_Type": ("Product_Type", "product_type", "product"),
    "SGS_Type": ("SGS_Type", "sgs_type"),
    "Tenor_Label": ("Tenor_Label", "tenor_label", "Tenor", "tenor", "term_label"),
    "Term_At_Auction": ("Term_At_Auction", "term_at_auction", "term"),
    "New_Reopen": ("New_Reopen", "new_reopen", "Note", "note", "issue_type", "remarks"),
    "Announcement_Date": ("Announcement_Date", "announcement_date", "announcementdate"),
    "Size_Announcement_Date": ("Size_Announcement_Date", "size_announcement_date"),
    "Issue_Date": ("Issue_Date", "issue_date", "issuedate"),
    "Maturity_Date": ("Maturity_Date", "maturity_date", "maturitydate"),
    "ISIN_Code": ("ISIN_Code", "isin_code", "isin"),
    "Status": ("Status", "status"),
    "Source_Year": ("Source_Year", "source_year", "Calendar_Year", "calendar_year", "year"),
    "Source_URL": ("Source_URL", "source_url", "Source", "source"),
    "Last_Checked_UTC": ("Last_Checked_UTC", "last_checked_utc", "Last_Checked_SGT", "last_updated"),
}

EXCLUDED_TBILL_CATEGORIES = (
    "mas bill",
    "cmtb",
    "cash management",
    "frn",
    "floating rate",
    "savings bond",
    "ssb",
)

STATUS_RANK = {
    "": 0,
    "TBA": 1,
    "Upcoming": 2,
    "Open": 3,
    "Closed": 4,
    "Cancelled": 5,
}

EMPTY_MARKERS = {"", "-", "—", "–", "nil", "n/a", "na", "null", "none", "tba", "tbc"}

MONTHS_ALT = (
    "Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    "Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
)
ISO_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
DMY_RE = re.compile(rf"\b(\d{{1,2}})\s+({MONTHS_ALT})\.?\s+(20\d{{2}})\b", re.IGNORECASE)
MDY_RE = re.compile(rf"\b({MONTHS_ALT})\.?\s+(\d{{1,2}}),?\s+(20\d{{2}})\b", re.IGNORECASE)
SLASH_DMY_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b")

MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def now_sgt() -> datetime:
    try:
        return datetime.now(ZoneInfo("Asia/Singapore"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=8)))


def now_utc_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    s = html.unescape(str(value))
    s = s.replace("\xa0", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", s).strip()


def truncate(text: str, limit: int = 180) -> str:
    s = clean_text(text)
    if len(s) <= limit:
        return s
    return s[: limit - 3] + "..."


def parse_decimal(raw: Any) -> Optional[Decimal]:
    s = clean_text(raw)
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def parse_decimal_int(raw: Any) -> Optional[int]:
    d = parse_decimal(raw)
    if d is None:
        return None
    if d == d.to_integral_value():
        return int(d)
    return None


def parse_date_iso(raw: Any) -> str:
    s = clean_text(raw)
    if not s:
        return ""
    if s.lower() in EMPTY_MARKERS:
        return ""

    m = ISO_RE.search(s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return ""

    m = DMY_RE.search(s)
    if m:
        mo = MONTH_MAP.get(m.group(2).lower())
        if mo:
            try:
                return date(int(m.group(3)), mo, int(m.group(1))).isoformat()
            except ValueError:
                return ""

    m = MDY_RE.search(s)
    if m:
        mo = MONTH_MAP.get(m.group(1).lower())
        if mo:
            try:
                return date(int(m.group(3)), mo, int(m.group(2))).isoformat()
            except ValueError:
                return ""

    m = SLASH_DMY_RE.search(s)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
        except ValueError:
            return ""

    return ""


def normalize_status(raw: Any) -> str:
    low = clean_text(raw).lower()
    if not low or low in {"-", "—", "–", "nil", "n/a", "na", "null", "none"}:
        return ""
    if "cancel" in low:
        return "Cancelled"
    if "closed" in low or "completed" in low or "settled" in low or "allotted" in low:
        return "Closed"
    if "open" in low:
        return "Open"
    if "upcoming" in low or "scheduled" in low or "announced" in low:
        return "Upcoming"
    if "tba" in low or "tbc" in low or "to be announced" in low:
        return "TBA"
    return ""


def derive_status(
    ann_date: str,
    auction_date: str,
    issue_code: str,
    today_iso: str,
    raw_status: Any = "",
) -> str:
    explicit = normalize_status(raw_status)
    if explicit:
        return explicit
    if issue_code == "TBA":
        return "Closed" if auction_date < today_iso else "TBA"
    if auction_date < today_iso:
        return "Closed"
    if ann_date and ann_date <= today_iso <= auction_date:
        return "Open"
    return "Upcoming"


def normalize_new_reopen(raw: Any, is_mini: bool = False) -> str:
    s = clean_text(raw)
    low = s.lower()
    base = ""
    if s and low not in EMPTY_MARKERS:
        if "mini" in low and "auction" in low:
            return s
        if low == "r" or "re-open" in low or "reopen" in low:
            base = "Reopen"
        elif low == "n" or low == "new" or "new issue" in low:
            base = "New"
        else:
            base = s
    if is_mini:
        return f"Mini-auction ({base})" if base else "Mini-auction"
    return base


def normalize_tenor_pair(
    raw_tenor: Any,
    raw_term: Any,
    product_type: str,
    issue_date: str = "",
    maturity_date: str = "",
) -> Tuple[str, str]:
    """Normalize existing CSV tenor/term values into (Tenor_Label, Term_At_Auction)."""
    s = clean_text(raw_tenor)
    t_raw = clean_text(raw_term)
    low = s.lower()
    term_digits = t_raw if re.fullmatch(r"\d{1,3}", t_raw) else ""

    if product_type == "T-bills":
        if low in {"tba", "tbc"}:
            return "TBA", ""
        if re.search(r"\b(?:3\s*-?\s*(?:month|mo|m)|13\s*-?\s*week)\b", low):
            label = "3M"
        elif re.search(r"\b(?:6\s*-?\s*(?:month|mo|m)|26\s*-?\s*week)\b", low):
            label = "6M"
        elif re.search(r"\b(?:1\s*-?\s*(?:year|yr|y)|12\s*-?\s*(?:month|mo|m)|52\s*-?\s*week)\b", low):
            label = "1Y"
        elif re.fullmatch(r"\d{1,3}", low):
            n = int(low)
            if 80 <= n <= 105:
                label, term_digits = "3M", term_digits or str(n)
            elif 165 <= n <= 200:
                label, term_digits = "6M", term_digits or str(n)
            elif 350 <= n <= 380:
                label, term_digits = "1Y", term_digits or str(n)
            else:
                return "", ""
        elif not low or low == "-":
            n = int(term_digits) if term_digits else 0
            if 80 <= n <= 105:
                label = "3M"
            elif 165 <= n <= 200:
                label = "6M"
            elif 350 <= n <= 380:
                label = "1Y"
            else:
                return "", ""
        else:
            return "", ""

        if not term_digits and issue_date and maturity_date:
            try:
                days = (date.fromisoformat(maturity_date) - date.fromisoformat(issue_date)).days
                if (
                    (label == "3M" and 80 <= days <= 105)
                    or (label == "6M" and 165 <= days <= 200)
                    or (label == "1Y" and 350 <= days <= 380)
                ):
                    term_digits = str(days)
            except ValueError:
                pass
        return label, term_digits

    if product_type == "SGS (MD)":
        if low in {"tba", "tbc"}:
            return "TBA", ""
        m_y = re.search(r"\b(\d{1,2})\s*-?\s*(?:year|yr|y)\b", low)
        if m_y:
            n = int(m_y.group(1))
            return f"{n}Y", term_digits or str(n)
        if re.fullmatch(r"\d{1,2}", low):
            n = int(low)
            return f"{n}Y", term_digits or str(n)
        if term_digits and 1 <= int(term_digits) <= 50:
            n = int(term_digits)
            return f"{n}Y", str(n)
        return ("TBA", "") if (not low or low == "-") else ("", "")

    return "", ""


def parse_tbill_tenor_from_api(
    rec: Dict[str, Any],
    group: str,
    issue_date: str,
    maturity_date: str,
) -> Tuple[str, str]:
    """Map MAS API T-bill fields (auction_tenor in years, raw_tenor in days)."""
    label = ""
    auc_t = parse_decimal(rec.get("auction_tenor"))
    if auc_t is not None:
        if auc_t == Decimal("0.25"):
            label = "3M"
        elif auc_t == Decimal("0.5"):
            label = "6M"
        elif auc_t == Decimal("1"):
            label = "1Y"

    if not label:
        fmt = clean_text(rec.get("auction_tenor_formatted")).lower()
        if re.search(r"\b(?:3\s*-?\s*month|13\s*-?\s*week|3m)\b", fmt):
            label = "3M"
        elif re.search(r"\b(?:6\s*-?\s*month|26\s*-?\s*week|6m)\b", fmt):
            label = "6M"
        elif re.search(r"\b(?:1\s*-?\s*year|12\s*-?\s*month|52\s*-?\s*week|1y)\b", fmt):
            label = "1Y"

    raw_days = parse_decimal_int(rec.get("raw_tenor"))
    term_days = ""
    if raw_days is not None and 70 <= raw_days <= 400:
        term_days = str(raw_days)
        if not label:
            if 80 <= raw_days <= 105:
                label = "3M"
            elif 165 <= raw_days <= 200:
                label = "6M"
            elif 350 <= raw_days <= 380:
                label = "1Y"

    if not label:
        label = {"tbill_3m": "3M", "tbill_6m": "6M", "tbill_1y": "1Y"}.get(group, "")

    if label and not term_days and issue_date and maturity_date:
        try:
            days = (date.fromisoformat(maturity_date) - date.fromisoformat(issue_date)).days
            if (
                (label == "3M" and 80 <= days <= 105)
                or (label == "6M" and 165 <= days <= 200)
                or (label == "1Y" and 350 <= days <= 380)
            ):
                term_days = str(days)
        except ValueError:
            pass

    return label, term_days


def parse_sgs_tenor_from_api(rec: Dict[str, Any], issue_code: str) -> Tuple[str, str]:
    """Map MAS API SGS (MD) tenor fields into (e.g. '10Y', '10')."""
    yrs = parse_decimal_int(rec.get("auction_tenor"))
    if yrs is not None and 1 <= yrs <= 50:
        return f"{yrs}Y", str(yrs)

    fmt = clean_text(rec.get("auction_tenor_formatted")).lower()
    m_y = re.search(r"\b(\d{1,2})\s*-?\s*(?:year|yr|y)\b", fmt)
    if m_y:
        n = int(m_y.group(1))
        if 1 <= n <= 50:
            return f"{n}Y", str(n)

    raw_yrs = parse_decimal_int(rec.get("raw_tenor"))
    if raw_yrs is not None and 1 <= raw_yrs <= 50:
        return f"{raw_yrs}Y", str(raw_yrs)

    return ("TBA", "") if issue_code == "TBA" else ("", "")


def make_record(
    *,
    auction_date: str,
    issue_code: str = "TBA",
    product_type: str,
    sgs_type: str = "",
    tenor_label: str = "TBA",
    term_at_auction: str = "",
    new_reopen: str = "",
    announcement_date: str = "",
    size_announcement_date: str = "",
    issue_date: str = "",
    maturity_date: str = "",
    isin_code: str = "",
    status: str = "TBA",
    source_year: str = "",
    source_url: str,
    checked_utc: str,
) -> Dict[str, str]:
    code = (issue_code or "TBA").strip().upper()
    if code.lower() in EMPTY_MARKERS:
        code = "TBA"
    yr = source_year if re.fullmatch(r"20\d{2}", str(source_year)) else auction_date[:4]
    return {
        "Auction_Date": auction_date,
        "Issue_Code": code,
        "Product_Type": product_type,
        "SGS_Type": sgs_type if product_type == "SGS (MD)" else "",
        "Tenor_Label": tenor_label or "TBA",
        "Term_At_Auction": term_at_auction,
        "New_Reopen": new_reopen,
        "Announcement_Date": announcement_date,
        "Size_Announcement_Date": size_announcement_date,
        "Issue_Date": issue_date,
        "Maturity_Date": maturity_date,
        "ISIN_Code": isin_code.upper() if isin_code else "",
        "Status": status or "TBA",
        "Source_Year": yr,
        "Source_URL": source_url,
        "Last_Checked_UTC": checked_utc,
    }


# ---------------------------------------------------------------------------
# MAS Issuance Calendar API Client
# ---------------------------------------------------------------------------
def resolve_years_to_query(today_sgt: date) -> List[int]:
    override = os.environ.get("CALENDAR_YEARS", "").strip()
    if override:
        years: List[int] = []
        for token in override.split(","):
            t = token.strip()
            if re.fullmatch(r"20\d{2}", t):
                years.append(int(t))
        if years:
            return sorted(set(years))

    cur_year = today_sgt.year
    # Include previous year in January to catch late-December announcements from a cold start.
    years = [cur_year, cur_year + 1]
    if today_sgt.month == 1:
        years.insert(0, cur_year - 1)
    return years


def build_endpoint_url(group: str, year: int, page_size: int = PAGE_SIZE, extra_param: str = "") -> str:
    date_filter = f"ann_date:[{year}-01-01%20TO%20{year}-12-31]"
    if group == "tbill_1y":
        flt = f"issue_type:%22T%22%20AND%20auction_tenor:%221%22%20AND%20{date_filter}"
    elif group == "tbill_6m":
        flt = f"issue_type:%22T%22%20AND%20auction_tenor:%220.5%22%20AND%20{date_filter}"
    elif group == "tbill_3m":
        flt = f"issue_type:%22T%22%20AND%20auction_tenor:%220.25%22%20AND%20{date_filter}"
    elif group == "sgs_bonds":
        flt = f"issue_type:(%22B%22%20OR%20%22I%22%20OR%20%22G%22)%20AND%20{date_filter}"
    else:
        raise ValueError(f"Unknown endpoint group: {group}")

    url = f"{API_URL}?rows={page_size}&filters={flt}&sort=ann_date%20asc"
    if extra_param:
        url = f"{url}&{extra_param}"
    return url


def fetch_api_page(session: requests.Session, url: str) -> Tuple[Optional[List[Dict[str, Any]]], Optional[int], str]:
    last_err = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            r = session.get(url, headers=REQUEST_HEADERS, timeout=TIMEOUT_SECONDS)
            if r.status_code in (401, 403):
                return None, None, f"HTTP {r.status_code} (request refused by MAS API)"
            if r.status_code != 200:
                last_err = f"HTTP {r.status_code}"
                if 400 <= r.status_code < 500 and r.status_code != 429:
                    return None, None, last_err
                raise RuntimeError(last_err)

            payload = json.loads(r.text, parse_float=str)
            result = payload.get("result") if isinstance(payload, dict) else None
            if not isinstance(payload, dict) or payload.get("success") is not True or not isinstance(result, dict):
                return None, None, f"unexpected JSON shape: {truncate(r.text, 180)}"

            records = [x for x in (result.get("records") or []) if isinstance(x, dict)]
            raw_total = result.get("total")
            total = parse_decimal_int(raw_total)
            return records, total, ""
        except (requests.RequestException, ValueError, RuntimeError) as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt < MAX_ATTEMPTS:
                time.sleep(5 * attempt)
    return None, None, last_err


def record_sig(rec: Dict[str, Any]) -> Tuple[str, str, str, str]:
    return (
        clean_text(rec.get("ann_date")),
        clean_text(rec.get("auction_date")),
        clean_text(rec.get("issue_code")).upper(),
        clean_text(rec.get("issue_type")).upper(),
    )


def fetch_endpoint_all(
    session: requests.Session,
    group: str,
    year: int,
) -> Tuple[List[Dict[str, Any]], int, bool, str, str]:
    first_url = build_endpoint_url(group, year, page_size=PAGE_SIZE)
    first_recs, total, err = fetch_api_page(session, first_url)
    if first_recs is None:
        return [], 0, False, first_url, err

    expected = total if total is not None else len(first_recs)
    if len(first_recs) >= expected:
        return first_recs, expected, True, first_url, ""

    # Pagination fallback if a future year ever exceeds PAGE_SIZE
    first_sigs = {record_sig(x) for x in first_recs}
    working_param = ""
    second_recs: List[Dict[str, Any]] = []
    for name in ("start", "offset", "page"):
        extra = f"{name}=2" if name == "page" else f"{name}={len(first_recs)}"
        recs2, _, err2 = fetch_api_page(session, build_endpoint_url(group, year, page_size=PAGE_SIZE, extra_param=extra))
        if recs2 and {record_sig(x) for x in recs2} != first_sigs:
            working_param = name
            second_recs = recs2
            break

    if not working_param:
        return (
            first_recs,
            expected,
            False,
            first_url,
            f"received {len(first_recs)} of {expected} records and paging param (start/offset/page) did not advance",
        )

    collected = list(first_recs) + list(second_recs)
    seen_sigs = first_sigs | {record_sig(x) for x in second_recs}
    page_idx = 2
    while len(collected) < expected and page_idx < MAX_PAGES:
        extra = f"{working_param}={page_idx + 1}" if working_param == "page" else f"{working_param}={len(collected)}"
        recs_n, _, err_n = fetch_api_page(session, build_endpoint_url(group, year, page_size=PAGE_SIZE, extra_param=extra))
        if recs_n is None:
            return collected, expected, False, first_url, err_n
        if not recs_n:
            break
        new_recs = [x for x in recs_n if record_sig(x) not in seen_sigs]
        if not new_recs:
            break
        collected.extend(new_recs)
        seen_sigs.update(record_sig(x) for x in new_recs)
        page_idx += 1

    if len(collected) < expected:
        return collected, expected, False, first_url, f"incomplete pagination: got {len(collected)} of {expected}"
    return collected, expected, True, first_url, ""


def parse_api_records(
    records: List[Dict[str, Any]],
    group: str,
    query_year: int,
    source_url: str,
    checked_utc: str,
    today_iso: str,
) -> Tuple[List[Dict[str, str]], Dict[str, Any]]:
    rows: List[Dict[str, str]] = []
    stats: Dict[str, Any] = {
        "parsed": 0,
        "excluded_non_md": 0,
        "excluded_other": 0,
        "skipped_no_auction_date": 0,
        "excluded_codes": [],
        "keys_seen": set(),
    }

    for rec in records:
        stats["keys_seen"].update(rec.keys())
        issue_type = clean_text(rec.get("issue_type")).upper()
        sgs_type = clean_text(rec.get("sgs_type"))
        curr = clean_text(rec.get("curr")).upper()
        cats = clean_text(rec.get("agency_custom_categories")).lower()

        raw_code = clean_text(rec.get("issue_code")).upper()
        issue_code = raw_code if raw_code and raw_code.lower() not in EMPTY_MARKERS else "TBA"

        if curr and curr != "SGD":
            stats["excluded_other"] += 1
            continue

        auction_date = parse_date_iso(rec.get("auction_date"))
        if not auction_date:
            stats["skipped_no_auction_date"] += 1
            continue

        ann_date = parse_date_iso(rec.get("ann_date"))
        size_ann_date = parse_date_iso(rec.get("size_ann_date") or rec.get("size_announcement_date"))
        issue_date = parse_date_iso(rec.get("issue_date"))
        maturity_date = parse_date_iso(rec.get("maturity_date"))
        isin_code = clean_text(rec.get("isin_code")).upper()

        if group.startswith("tbill_"):
            if issue_type != "T" or any(term in cats for term in EXCLUDED_TBILL_CATEGORIES):
                stats["excluded_other"] += 1
                continue
            product_type = "T-bills"
            out_sgs_type = ""
            tenor_label, term_at_auction = parse_tbill_tenor_from_api(rec, group, issue_date, maturity_date)
            if not tenor_label:
                stats["excluded_other"] += 1
                continue
        else:
            # Filter strictly on issue_type == "B" and sgs_type == "SGS (MD)" (never url,
            # because SGS (Infra) and Green SGS (Infra) records share the MD URL path).
            if issue_type != "B" or sgs_type != "SGS (MD)":
                stats["excluded_non_md"] += 1
                label_info = f"{issue_code}:{sgs_type or issue_type}"
                stats["excluded_codes"].append(label_info)
                continue
            product_type = "SGS (MD)"
            out_sgs_type = "SGS (MD)"
            tenor_label, term_at_auction = parse_sgs_tenor_from_api(rec, issue_code)
            if not tenor_label:
                stats["excluded_other"] += 1
                continue

        new_reopen_fmt = clean_text(rec.get("new_reopen_formatted"))
        is_mini = ("mini" in new_reopen_fmt.lower()) or ("mini" in cats)
        new_reopen = normalize_new_reopen(new_reopen_fmt or rec.get("new_reopen"), is_mini=is_mini)
        status = derive_status(ann_date, auction_date, issue_code, today_iso, rec.get("status"))

        rec_url = clean_text(rec.get("url"))
        final_url = rec_url if rec_url.startswith(ALLOWED_RECORD_URL_PREFIXES) else source_url

        rows.append(make_record(
            auction_date=auction_date,
            issue_code=issue_code,
            product_type=product_type,
            sgs_type=out_sgs_type,
            tenor_label=tenor_label,
            term_at_auction=term_at_auction,
            new_reopen=new_reopen,
            announcement_date=ann_date,
            size_announcement_date=size_ann_date,
            issue_date=issue_date,
            maturity_date=maturity_date,
            isin_code=isin_code,
            status=status,
            source_year=str(query_year),
            source_url=final_url,
            checked_utc=checked_utc,
        ))
        stats["parsed"] += 1

    return rows, stats


# ---------------------------------------------------------------------------
# CSV Read / Write & Merge
# ---------------------------------------------------------------------------
def read_priced_keys(history_path: str) -> Set[Tuple[str, str]]:
    keys: Set[Tuple[str, str]] = set()
    if not os.path.exists(history_path):
        print(f"warning: {history_path} not found; priced-auction pruning skipped.")
        return keys
    with open(history_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            d = clean_text(row.get("Auction_Date"))
            c = clean_text(row.get("Issue_Code")).upper()
            if d and c:
                keys.add((d, c))
    return keys


def read_existing_calendar(path: str) -> Tuple[List[Dict[str, str]], bool]:
    if not os.path.exists(path):
        return [], True
    rows: List[Dict[str, str]] = []
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        header_matched = (fieldnames == HEADER)
        if not fieldnames:
            return [], True
        norm_field_map = {fn.strip().lower(): fn for fn in fieldnames}
        for raw_row in reader:
            mapped: Dict[str, str] = {}
            for canon, aliases in EXISTING_ALIASES.items():
                val = ""
                for al in aliases:
                    orig_col = norm_field_map.get(al.lower())
                    if orig_col is not None:
                        val = clean_text(raw_row.get(orig_col))
                        if val:
                            break
                mapped[canon] = val
            auc_date = parse_date_iso(mapped["Auction_Date"])
            if not auc_date:
                continue
            ptype = mapped["Product_Type"]
            if ptype not in {"T-bills", "SGS (MD)"}:
                if "bill" in ptype.lower():
                    ptype = "T-bills"
                elif "sgs" in ptype.lower():
                    ptype = "SGS (MD)"
                else:
                    continue
            issue_d = parse_date_iso(mapped["Issue_Date"])
            mat_d = parse_date_iso(mapped["Maturity_Date"])
            tl, tn = normalize_tenor_pair(
                mapped["Tenor_Label"], mapped["Term_At_Auction"], ptype, issue_d, mat_d
            )
            rows.append(make_record(
                auction_date=auc_date,
                issue_code=mapped["Issue_Code"] or "TBA",
                product_type=ptype,
                sgs_type=mapped["SGS_Type"] or ("SGS (MD)" if ptype == "SGS (MD)" else ""),
                tenor_label=tl or "TBA",
                term_at_auction=tn,
                new_reopen=mapped["New_Reopen"],
                announcement_date=parse_date_iso(mapped["Announcement_Date"]),
                size_announcement_date=parse_date_iso(mapped["Size_Announcement_Date"]),
                issue_date=issue_d,
                maturity_date=mat_d,
                isin_code=mapped["ISIN_Code"],
                status=normalize_status(mapped["Status"]) or "TBA",
                source_year=mapped["Source_Year"] if re.fullmatch(r"20\d{2}", mapped["Source_Year"]) else auc_date[:4],
                source_url=mapped["Source_URL"],
                checked_utc=mapped["Last_Checked_UTC"],
            ))
    return rows, header_matched


def record_key(row: Dict[str, str]) -> Tuple[str, ...]:
    if row["Issue_Code"] == "TBA":
        return (row["Product_Type"], "TBA", row["Auction_Date"], row["New_Reopen"])
    return (row["Product_Type"], row["Issue_Code"], row["Auction_Date"])


def semantic_tuple(row: Dict[str, str]) -> Tuple[str, ...]:
    return tuple(row.get(k, "") for k in SEMANTIC_FIELDS)


def merge_field_pair(base: Dict[str, str], incoming: Dict[str, str], prefer_incoming_status: bool) -> Dict[str, str]:
    merged = dict(base)
    for col in (
        "Announcement_Date",
        "Size_Announcement_Date",
        "Issue_Date",
        "Maturity_Date",
        "ISIN_Code",
        "Term_At_Auction",
        "SGS_Type",
    ):
        if incoming.get(col) and (not merged.get(col) or prefer_incoming_status):
            merged[col] = incoming[col]

    if incoming.get("Tenor_Label") and incoming["Tenor_Label"] not in {"", "-", "TBA"}:
        if merged.get("Tenor_Label") in {"", "-", "TBA"} or prefer_incoming_status:
            merged["Tenor_Label"] = incoming["Tenor_Label"]

    if incoming.get("New_Reopen") and (not merged.get("New_Reopen") or prefer_incoming_status):
        merged["New_Reopen"] = incoming["New_Reopen"]

    st_old = merged.get("Status", "")
    st_new = incoming.get("Status", "")
    if prefer_incoming_status:
        if st_new and st_new != "TBA":
            merged["Status"] = st_new
        elif not st_old:
            merged["Status"] = st_new or "TBA"
    else:
        if STATUS_RANK.get(st_new, 0) >= STATUS_RANK.get(st_old, 0):
            merged["Status"] = st_new or st_old

    if incoming.get("Source_Year") and not merged.get("Source_Year"):
        merged["Source_Year"] = incoming["Source_Year"]
    if incoming.get("Source_URL"):
        merged["Source_URL"] = incoming["Source_URL"]
    if incoming.get("Last_Checked_UTC"):
        merged["Last_Checked_UTC"] = incoming["Last_Checked_UTC"]
    return merged


def merge_calendar(
    existing_rows: List[Dict[str, str]],
    live_rows: List[Dict[str, str]],
    priced_keys: Set[Tuple[str, str]],
    today_sgt: date,
) -> Tuple[List[Dict[str, str]], Dict[str, int], bool]:
    cutoff_date = (today_sgt - timedelta(days=PRUNE_BUFFER_DAYS)).isoformat()

    live_map: Dict[Tuple[str, ...], Dict[str, str]] = {}
    for row in live_rows:
        k = record_key(row)
        if k in live_map:
            live_map[k] = merge_field_pair(live_map[k], row, prefer_incoming_status=False)
        else:
            live_map[k] = dict(row)

    merged_map: Dict[Tuple[str, ...], Dict[str, str]] = {record_key(r): dict(r) for r in existing_rows}

    added = 0
    updated = 0
    for k, live_row in live_map.items():
        if k in merged_map:
            before = semantic_tuple(merged_map[k])
            new_row = merge_field_pair(merged_map[k], live_row, prefer_incoming_status=True)
            if semantic_tuple(new_row) != before:
                updated += 1
            merged_map[k] = new_row
        else:
            merged_map[k] = dict(live_row)
            added += 1

    real_dates = {
        (r["Product_Type"], r["Auction_Date"])
        for r in merged_map.values()
        if r["Issue_Code"] != "TBA"
    }
    replaced_tba = 0
    after_tba: Dict[Tuple[str, ...], Dict[str, str]] = {}
    for k, r in merged_map.items():
        if r["Issue_Code"] == "TBA" and (r["Product_Type"], r["Auction_Date"]) in real_dates:
            replaced_tba += 1
            continue
        after_tba[k] = r

    pruned = 0
    final_rows: List[Dict[str, str]] = []
    for r in after_tba.values():
        auc_d = r["Auction_Date"]
        code = r["Issue_Code"]
        if code != "TBA" and (auc_d, code) in priced_keys:
            pruned += 1
            continue
        if auc_d < cutoff_date:
            pruned += 1
            continue
        final_rows.append(r)

    final_rows.sort(key=lambda r: (r["Auction_Date"], r["Product_Type"], r["Issue_Code"], r["New_Reopen"]))

    old_sem = sorted(semantic_tuple(r) for r in existing_rows)
    new_sem = sorted(semantic_tuple(r) for r in final_rows)
    semantic_changed = (old_sem != new_sem)

    return (
        final_rows,
        {"added": added, "updated": updated, "replaced_tba": replaced_tba, "pruned": pruned},
        semantic_changed,
    )


def write_calendar_atomic(path: str, rows: List[Dict[str, str]]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=HEADER)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in HEADER})
    os.replace(tmp_path, path)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    sgt_dt = now_sgt()
    today_sgt = sgt_dt.date()
    today_iso = today_sgt.isoformat()
    checked_utc = now_utc_str()
    years = resolve_years_to_query(today_sgt)
    mode = "WRITE" if WRITE else "DRY RUN (nothing written)"

    print(f"fetch_mas_calendar.py mode: {mode}")
    print(f"today_sgt={today_iso}, checked_utc={checked_utc}, years={years}")
    print(f"calendar_csv={CALENDAR_CSV}, history_csv={HISTORY_CSV}")

    existing_rows, header_matched = read_existing_calendar(CALENDAR_CSV)
    priced_keys = read_priced_keys(HISTORY_CSV)
    print(f"existing rows={len(existing_rows)} (header_matched={header_matched}); priced_keys={len(priced_keys):,}")

    live_rows: List[Dict[str, str]] = []
    tbill_keys_seen: Set[str] = set()
    sgs_keys_seen: Set[str] = set()
    failed_endpoints: List[str] = []

    with requests.Session() as session:
        for year in years:
            for group in ENDPOINT_GROUPS:
                recs, expected, ok, req_url, err = fetch_endpoint_all(session, group, year)
                if not ok:
                    print(f"[{year} {group}] ERROR: {err} | url={req_url}")
                    failed_endpoints.append(f"{year}:{group} ({err})")
                    continue
                parsed, st = parse_api_records(recs, group, year, req_url, checked_utc, today_iso)
                live_rows.extend(parsed)
                if group.startswith("tbill_"):
                    tbill_keys_seen.update(st["keys_seen"])
                else:
                    sgs_keys_seen.update(st["keys_seen"])
                excl_note = f", excluded_non_md={st['excluded_non_md']}" if st["excluded_non_md"] else ""
                if st["excluded_codes"]:
                    excl_note += f" {st['excluded_codes']}"
                other_note = f", excluded_other={st['excluded_other']}" if st["excluded_other"] else ""
                nodate_note = f", skipped_no_date={st['skipped_no_auction_date']}" if st["skipped_no_auction_date"] else ""
                print(
                    f"[{year} {group}] ok total={expected} fetched={len(recs)} parsed={st['parsed']}"
                    f"{excl_note}{other_note}{nodate_note}"
                )

    if tbill_keys_seen:
        print(f"schema_keys_tbills={sorted(tbill_keys_seen)}")
    if sgs_keys_seen:
        print(f"schema_keys_sgs={sorted(sgs_keys_seen)}")

    dedup_live = {record_key(r): r for r in live_rows}
    live_tbills_reg = sum(1 for r in dedup_live.values() if r["Product_Type"] == "T-bills" and r["Issue_Code"] != "TBA")
    live_sgs_reg = sum(1 for r in dedup_live.values() if r["Product_Type"] == "SGS (MD)" and r["Issue_Code"] != "TBA")
    live_sgs_tba = sum(1 for r in dedup_live.values() if r["Product_Type"] == "SGS (MD)" and r["Issue_Code"] == "TBA")
    print(
        f"live parsed unique: total={len(dedup_live)} "
        f"(T-bills regular={live_tbills_reg}, SGS (MD) regular={live_sgs_reg}, SGS (MD) TBA/mini={live_sgs_tba})"
    )

    merged_rows, stats, semantic_changed = merge_calendar(existing_rows, live_rows, priced_keys, today_sgt)
    prod_counts = Counter(r["Product_Type"] for r in merged_rows)
    status_counts = Counter(r["Status"] for r in merged_rows)
    years_covered = sorted({r["Source_Year"] for r in merged_rows if r["Source_Year"]})

    print(
        f"result: {len(merged_rows)} rows "
        f"(T-bills={prod_counts.get('T-bills', 0)}, SGS (MD)={prod_counts.get('SGS (MD)', 0)}); "
        f"added={stats['added']}, updated={stats['updated']}, "
        f"replaced_tba={stats['replaced_tba']}, pruned={stats['pruned']}"
    )
    print(f"statuses: {dict(status_counts)}; years_covered: {years_covered}")
    print(f"semantic change detected: {semantic_changed}")

    print(f"preview next {min(20, len(merged_rows))} upcoming rows:")
    for r in merged_rows[:20]:
        print(
            f"  {r['Auction_Date']}  {r['Product_Type']:<8}  {r['Tenor_Label']:<4}  "
            f"{r['Issue_Code']:<10}  {r['New_Reopen'] or '-':<12}  {r['Status']}"
        )

    if failed_endpoints:
        print(f"FAIL-CLOSED: {len(failed_endpoints)} endpoint(s) failed: {failed_endpoints}. Nothing written.")
        return 1
    if live_tbills_reg == 0 or live_sgs_reg == 0:
        print(
            f"FAIL-CLOSED: incomplete live parse "
            f"(live_tbills_reg={live_tbills_reg}, live_sgs_reg={live_sgs_reg}). Nothing written."
        )
        return 1
    if existing_rows and not merged_rows:
        print("FAIL-CLOSED: merged result unexpectedly empty while existing CSV had rows. Nothing written.")
        return 1

    if not WRITE:
        print("DRY RUN finished: all checks passed, nothing written. Run again with 'write' ticked.")
        return 0

    if not os.path.exists(CALENDAR_CSV) or semantic_changed or not header_matched:
        write_calendar_atomic(CALENDAR_CSV, merged_rows)
        print(f"WRITE finished: wrote {len(merged_rows)} row(s) to {CALENDAR_CSV}.")
    else:
        print("WRITE finished: no semantic change; existing CSV kept unchanged.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
