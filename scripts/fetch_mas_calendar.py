#!/usr/bin/env python3
"""Fetch upcoming Singapore T-bill (3M/6M/1Y) and SGS (MD) bond auctions from MAS.

Outputs:  data/current/mas_upcoming_auctions.csv (isolated from historical sg_auctions.csv)
Prunes:   Strictly read-only check against data/history/sg_auctions.csv + 14-day buffer
Env vars:
  WRITE         "true" to write CSV, anything else for DRY RUN (default: false)
  CALENDAR_CSV  target CSV path (default: data/current/mas_upcoming_auctions.csv)
  HISTORY_CSV   read-only priced history path (default: data/history/sg_auctions.csv)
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
from html.parser import HTMLParser
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urljoin, urlparse
from zoneinfo import ZoneInfo

import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
CALENDAR_CSV = os.environ.get("CALENDAR_CSV", "data/current/mas_upcoming_auctions.csv")
HISTORY_CSV = os.environ.get("HISTORY_CSV", "data/history/sg_auctions.csv")
WRITE = os.environ.get("WRITE", "false").strip().lower() == "true"

TIMEOUT_SECONDS = 45
MAX_ATTEMPTS = 2
PRUNE_BUFFER_DAYS = 14
MAX_ENDPOINT_PROBES = 8
MAX_JSON_OBJECTS_PER_PAGE = 40

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 pf-market-data"
)
HTML_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-SG,en;q=0.9",
}
PROBE_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json,text/csv,text/plain,*/*;q=0.8",
    "Accept-Language": "en-SG,en;q=0.9",
}

ALLOWED_HOSTS = {"www.mas.gov.sg", "mas.gov.sg", "eservices.mas.gov.sg"}

HEADER = [
    "Auction_Date",
    "Announcement_Date",
    "Issue_Date",
    "Maturity_Date",
    "Product_Type",
    "Tenor",
    "Issue_Code",
    "ISIN_Code",
    "Note",
    "Status",
    "Calendar_Year",
    "Source",
    "Last_Checked_SGT",
]

SEMANTIC_FIELDS = [
    "Auction_Date",
    "Announcement_Date",
    "Issue_Date",
    "Maturity_Date",
    "Product_Type",
    "Tenor",
    "Issue_Code",
    "ISIN_Code",
    "Note",
    "Status",
    "Calendar_Year",
]

EXISTING_ALIASES: Dict[str, Tuple[str, ...]] = {
    "Auction_Date": ("Auction_Date", "auction_date", "auctiondate"),
    "Announcement_Date": ("Announcement_Date", "announcement_date", "announcementdate"),
    "Issue_Date": ("Issue_Date", "issue_date", "issuedate"),
    "Maturity_Date": ("Maturity_Date", "maturity_date", "maturitydate"),
    "Product_Type": ("Product_Type", "product_type", "product"),
    "Tenor": ("Tenor", "tenor", "term", "term_label", "term_at_auction"),
    "Issue_Code": ("Issue_Code", "issue_code", "code"),
    "ISIN_Code": ("ISIN_Code", "isin_code", "isin"),
    "Note": ("Note", "note", "issue_type", "new_reopen", "details", "remarks"),
    "Status": ("Status", "status"),
    "Calendar_Year": ("Calendar_Year", "calendar_year", "year"),
    "Source": ("Source", "source", "source_url"),
    "Last_Checked_SGT": ("Last_Checked_SGT", "last_checked_sgt", "last_updated", "updated_at"),
}

EXCLUDED_PRODUCT_TERMS = (
    "infra",
    "infrastructure",
    "green sgs",
    "green ",
    "mas bill",
    "mas frn",
    "floating rate",
    "cmtb",
    "cash management",
    "savings bond",
    "ssb",
    "syndicat",
    "auction-mas-bill",
    "auction-cmtb",
    "auction-frn",
    "auction-sgs-infrastructure-bonds",
    "auction-green-sgs-infrastructure-bonds",
    "issuance-singapore-savings-bond",
)

SKIP_PROBE_SUBSTRINGS = (
    "averagedailyturnover",
    "outstandingsgs",
    "yieldcurve",
    "searchfromcomponent",
    "listauctionbondsandbills",
    "mas-bill",
    "cmtb",
    "frn",
    "savings-bond",
    "infrastructure",
    ".pdf",
    ".ics",
    ".png",
    ".jpg",
    ".jpeg",
    ".svg",
    ".css",
    ".js",
)

PROBE_INCLUDE_SUBSTRINGS = (
    "calendar",
    "issuance",
    "upcoming",
    "auction",
    "download",
    "export",
    "tbill",
    "t-bill",
    "sgs",
)

STATUS_RANK = {
    "": 0,
    "TBA": 1,
    "Upcoming": 2,
    "Open": 3,
    "Closed": 4,
    "Cancelled": 5,
}

DIAG_MARKERS = (
    "BS27100V",
    "BS27101A",
    "BY27100Z",
    "NX24100T",
    "N526100H",
    "Mini-auction",
)

ATTR_MARKERS = (
    "__NEXT_DATA__",
    'role="table"',
    'role="row"',
    "data-component",
    "data-endpoint",
    "data-url",
    "data-api",
    "data-props",
    "data-params",
    "data-label",
)

TBILL_CODE_RE = re.compile(r"\b(B[SQWY]\d{5}[A-Z])\b", re.IGNORECASE)
SGS_CODE_RE = re.compile(r"\b(N[A-Z0-9]\d{5}[A-Z])\b", re.IGNORECASE)
ISIN_RE = re.compile(r"\b(SG[A-Z0-9]{10})\b", re.IGNORECASE)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
YEAR_HEADER_RE = re.compile(r"Issuance\s+Calendar\s+(20\d{2})", re.IGNORECASE)
URL_YEAR_RE = re.compile(r"auction-and-issuance-calendar-(20\d{2})", re.IGNORECASE)

MONTHS_ALT = "Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
DMY_RE = re.compile(rf"\b(\d{{1,2}})\s+({MONTHS_ALT})\.?\s+(20\d{{2}})\b", re.IGNORECASE)
MDY_RE = re.compile(rf"\b({MONTHS_ALT})\.?\s+(\d{{1,2}}),?\s+(20\d{{2}})\b", re.IGNORECASE)
ISO_RE = re.compile(r"\b(20\d{2})-(\d{2})-(\d{2})\b")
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

URL_HINT_RE = re.compile(
    r"""(?:https?:)?//(?:www\.|eservices\.)?mas\.gov\.sg[^\s"'<>\\)]+|(?:/api/|/statistics/api/|/bonds-and-bills/auctions-and-issuance-calendar)[^\s"'<>\\)]+""",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def now_sgt() -> datetime:
    try:
        return datetime.now(ZoneInfo("Asia/Singapore"))
    except Exception:
        return datetime.now(timezone(timedelta(hours=8)))


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    s = html.unescape(str(value))
    s = s.replace("\xa0", " ").replace("\u200b", "")
    return re.sub(r"\s+", " ", s).strip()


def truncate(text: str, limit: int = 160) -> str:
    s = clean_text(text)
    if len(s) <= limit:
        return s
    return s[: limit - 3] + "..."


def is_excluded_text(text: str) -> bool:
    low = clean_text(text).lower()
    if not low:
        return False
    return any(term in low for term in EXCLUDED_PRODUCT_TERMS)


def parse_date_iso(raw: Any, allow_range_end: bool = False) -> str:
    s = clean_text(raw)
    if not s:
        return ""
    low = s.lower()
    if low in {"-", "—", "–", "n/a", "na", "nil", "tba", "tbc"}:
        return ""

    # Strip footnote markers and parenthetical notes like "(by end of day)" / "(tentative)"
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"[*†‡#]+", " ", s)
    s = clean_text(s)

    # Check if range (e.g. "23 May - 27 May 2024" or "23 - 27 May 2024")
    if re.search(r"\d\s*[-–—]\s*\d", s) and not ISO_RE.search(s):
        if not allow_range_end:
            return ""
        parts = re.split(r"\s*[-–—]\s*|\s+to\s+", s, flags=re.IGNORECASE)
        if parts:
            return parse_date_iso(parts[-1], allow_range_end=False)

    m = ISO_RE.search(s)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return d.isoformat()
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
    if not low or low in {"-", "—", "–", "nil", "n/a", "na"}:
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


def normalize_tenor(raw: Any, product_type: str, context: str = "") -> str:
    s = clean_text(raw)
    low = s.lower()
    if low in {"tba", "tbc"}:
        return "TBA"

    ctx_low = f"{low} {clean_text(context).lower()}"

    if product_type == "T-bills":
        if re.search(r"\b(?:3\s*-?\s*(?:month|mo|m)|13\s*-?\s*week)\b", low):
            return "3M"
        if re.search(r"\b(?:6\s*-?\s*(?:month|mo|m)|26\s*-?\s*week)\b", low):
            return "6M"
        if re.search(r"\b(?:1\s*-?\s*(?:year|yr|y)|12\s*-?\s*(?:month|mo|m)|52\s*-?\s*week)\b", low):
            return "1Y"
        m_num = re.fullmatch(r"(\d{1,3})", low)
        if m_num:
            n = int(m_num.group(1))
            if 80 <= n <= 105:
                return "3M"
            if 165 <= n <= 200:
                return "6M"
            if 350 <= n <= 380:
                return "1Y"
            if "month" in ctx_low:
                return {3: "3M", 6: "6M", 12: "1Y"}.get(n, "")
        # Fallback to context (e.g., heading "6-Month T-bill") only if raw empty/generic
        if not low or low in {"-", "t-bill", "t-bills", "tbill"}:
            if re.search(r"\b(?:3\s*-?\s*(?:month|mo)|3m)\b", ctx_low):
                return "3M"
            if re.search(r"\b(?:6\s*-?\s*(?:month|mo)|6m)\b", ctx_low):
                return "6M"
            if re.search(r"\b(?:1\s*-?\s*(?:year|yr)|12\s*-?\s*(?:month|mo)|1y)\b", ctx_low):
                return "1Y"
        return ""

    if product_type == "SGS (MD)":
        m_y = re.search(r"\b(\d{1,2})\s*-?\s*(?:year|yr|y)\b", low)
        if m_y:
            return f"{int(m_y.group(1))}Y"
        m_num = re.fullmatch(r"(\d{1,2})", low)
        if m_num:
            return f"{int(m_num.group(1))}Y"
        m_ctx = re.search(r"\b(\d{1,2})\s*-?\s*(?:year|yr)\b", ctx_low)
        if m_ctx:
            return f"{int(m_ctx.group(1))}Y"
        return "TBA" if not low or low == "-" else ""

    return ""


def normalize_note(raw: Any, fallback: str = "-") -> str:
    s = clean_text(raw)
    low = s.lower()
    if not s or low in {"-", "—", "–", "nil", "n/a", "na"}:
        return fallback
    if "mini" in low and "auction" in low:
        return "Mini-auction"
    if "re-open" in low or "reopen" in low:
        return "Reopen"
    if low == "new" or "new issue" in low:
        return "New"
    return s


def build_sources(cur_year: int) -> List[Dict[str, Any]]:
    return [
        {
            "name": "calendar_default",
            "url": "https://www.mas.gov.sg/bonds-and-bills/auctions-and-issuance-calendar",
            "optional": False,
        },
        {
            "name": f"calendar_{cur_year}",
            "url": f"https://www.mas.gov.sg/bonds-and-bills/auctions-and-issuance-calendar/auction-and-issuance-calendar-{cur_year}",
            "optional": True,
        },
        {
            "name": f"calendar_{cur_year + 1}",
            "url": f"https://www.mas.gov.sg/bonds-and-bills/auctions-and-issuance-calendar/auction-and-issuance-calendar-{cur_year + 1}",
            "optional": True,
        },
        {
            "name": "tbills_individuals",
            "url": "https://www.mas.gov.sg/bonds-and-bills/singapore-government-t-bills-information-for-individuals",
            "optional": True,
        },
        {
            "name": "bonds_and_bills",
            "url": "https://www.mas.gov.sg/bonds-and-bills",
            "optional": True,
        },
    ]


def fetch_url(session: requests.Session, url: str, headers: Dict[str, str]) -> Optional[requests.Response]:
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            resp = session.get(url, headers=headers, timeout=TIMEOUT_SECONDS, allow_redirects=True)
            return resp
        except requests.RequestException as exc:
            if attempt == MAX_ATTEMPTS:
                print(f"    fetch error ({attempt}/{MAX_ATTEMPTS}) for {url}: {exc}")
                return None
            time.sleep(1.5)
    return None


def detect_year_from_html(raw_html: str, url: str) -> str:
    m = YEAR_HEADER_RE.search(raw_html)
    if m:
        return m.group(1)
    m_t = TITLE_RE.search(raw_html)
    if m_t:
        m_y = re.search(r"\b(20\d{2})\b", clean_text(m_t.group(1)))
        if m_y:
            return m_y.group(1)
    m_u = URL_YEAR_RE.search(url)
    if m_u:
        return m_u.group(1)
    return "unknown"


# ---------------------------------------------------------------------------
# Strategy A: Nested-safe HTML Table Parser (with preceding heading capture)
# ---------------------------------------------------------------------------
class MasTableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: List[Dict[str, Any]] = []
        self._stack: List[Dict[str, Any]] = []
        self._recent_heading_parts: List[str] = []
        self._in_heading = False
        self._last_headings: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_dict = {k.lower(): (v or "") for k, v in attrs}

        if t in {"h1", "h2", "h3", "h4", "h5", "caption"}:
            self._in_heading = True
            self._recent_heading_parts = []

        if t == "table":
            ctx = " | ".join(self._last_headings[-3:])
            self._stack.append({
                "attrs": attr_dict,
                "context": ctx,
                "rows": [],
                "section": "",
                "current_row": None,
                "in_cell": False,
                "cell_is_th": False,
                "cell_parts": [],
                "cell_links": [],
            })
            return

        if not self._stack:
            return

        top = self._stack[-1]
        if t in {"thead", "tbody", "tfoot"}:
            top["section"] = t
        elif t == "tr":
            if top["current_row"] is not None:
                self._flush_row(top)
            top["current_row"] = []
        elif t in {"th", "td"}:
            if top["current_row"] is None:
                top["current_row"] = []
            if top["in_cell"]:
                self._flush_cell(top)
            top["in_cell"] = True
            top["cell_is_th"] = (t == "th") or (top["section"] == "thead")
            top["cell_parts"] = []
            top["cell_links"] = []
        elif t == "a" and top["in_cell"]:
            href = attr_dict.get("href", "").strip()
            if href:
                top["cell_links"].append(href)
        elif t == "br" and top["in_cell"]:
            top["cell_parts"].append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()

        if t in {"h1", "h2", "h3", "h4", "h5", "caption"} and self._in_heading:
            self._in_heading = False
            heading = clean_text(" ".join(self._recent_heading_parts))
            if heading:
                self._last_headings.append(heading)
                if len(self._last_headings) > 6:
                    self._last_headings = self._last_headings[-6:]
            self._recent_heading_parts = []

        if not self._stack:
            return

        top = self._stack[-1]
        if t in {"th", "td"} and top["in_cell"]:
            self._flush_cell(top)
        elif t == "tr":
            if top["in_cell"]:
                self._flush_cell(top)
            self._flush_row(top)
        elif t in {"thead", "tbody", "tfoot"}:
            top["section"] = ""
        elif t == "table":
            if top["in_cell"]:
                self._flush_cell(top)
            self._flush_row(top)
            finished = self._stack.pop()
            self.tables.append({
                "attrs": finished["attrs"],
                "context": finished["context"],
                "rows": finished["rows"],
            })

    def handle_data(self, data: str) -> None:
        if self._in_heading:
            self._recent_heading_parts.append(data)
        if self._stack and self._stack[-1]["in_cell"]:
            self._stack[-1]["cell_parts"].append(data)

    def _flush_cell(self, top: Dict[str, Any]) -> None:
        text = clean_text("".join(top["cell_parts"]))
        if top["current_row"] is not None:
            top["current_row"].append({
                "text": text,
                "is_header": top["cell_is_th"],
                "links": list(top["cell_links"]),
            })
        top["in_cell"] = False
        top["cell_is_th"] = False
        top["cell_parts"] = []
        top["cell_links"] = []

    def _flush_row(self, top: Dict[str, Any]) -> None:
        row = top["current_row"]
        if row and any(c["text"] or c["links"] for c in row):
            top["rows"].append(row)
        top["current_row"] = None

    def finalize(self) -> None:
        while self._stack:
            top = self._stack[-1]
            if top["in_cell"]:
                self._flush_cell(top)
            self._flush_row(top)
            finished = self._stack.pop()
            self.tables.append({
                "attrs": finished["attrs"],
                "context": finished["context"],
                "rows": finished["rows"],
            })


def find_header_row(rows: List[List[Dict[str, Any]]]) -> Tuple[int, List[str]]:
    header_keywords = (
        "announcement", "auction", "issue date", "maturity", "tenor",
        "term", "issue code", "isin", "sgs type", "status", "reopen", "bond announcement",
    )
    for idx in range(min(3, len(rows))):
        texts = [c["text"].lower() for c in rows[idx]]
        th_count = sum(1 for c in rows[idx] if c["is_header"])
        kw_hits = sum(1 for t in texts if any(kw in t for kw in header_keywords))
        if kw_hits >= 2 or (th_count >= 3 and kw_hits >= 1):
            return idx, texts
    return -1, []


def map_columns(headers: List[str]) -> Dict[str, int]:
    cols: Dict[str, int] = {}
    for i, h in enumerate(headers):
        hl = clean_text(h).lower()
        if not hl:
            continue
        if "size announcement" in hl and "size_announcement" not in cols:
            cols["size_announcement"] = i
        elif "bond announcement" in hl and "announcement" not in cols:
            cols["announcement"] = i
        elif "announcement" in hl and "announcement" not in cols:
            cols["announcement"] = i
        elif "auction date" in hl and "auction" not in cols:
            cols["auction"] = i
        elif hl == "auction" and "auction" not in cols:
            cols["auction"] = i
        elif "issue date" in hl and "issue" not in cols:
            cols["issue"] = i
        elif "maturity" in hl and "maturity" not in cols:
            cols["maturity"] = i
        elif ("tenor" in hl or "term" in hl) and "tenor" not in cols:
            cols["tenor"] = i
        elif "sgs type" in hl or "security type" in hl or "bond type" in hl:
            cols["sgs_type"] = i
        elif ("new" in hl and "reopen" in hl) or hl in {"reopen", "new/reopen", "issue type"}:
            cols["reopen"] = i
        elif "issue code" in hl or hl == "code":
            cols["issue_code"] = i
        elif "isin" in hl and "isin" not in cols:
            cols["isin"] = i
        elif "status" in hl and "status" not in cols:
            cols["status"] = i
        elif "closing date" in hl:
            cols["closing"] = i
        elif "allotment" in hl:
            cols["allotment"] = i
    return cols


def extract_issue_code_from_links(links: Iterable[str]) -> str:
    for href in links:
        qs = parse_qs(urlparse(href).query)
        vals = qs.get("issue_code") or qs.get("issueCode") or []
        for v in vals:
            code = clean_text(v).upper()
            if TBILL_CODE_RE.fullmatch(code) or SGS_CODE_RE.fullmatch(code):
                return code
    return ""


def make_record(
    *,
    auction_date: str,
    announcement_date: str = "",
    issue_date: str = "",
    maturity_date: str = "",
    product_type: str,
    tenor: str,
    issue_code: str,
    isin_code: str = "",
    note: str = "-",
    status: str = "",
    calendar_year: str = "",
    source: str,
    checked_sgt: str,
) -> Dict[str, str]:
    yr = calendar_year if re.fullmatch(r"20\d{2}", str(calendar_year)) else auction_date[:4]
    return {
        "Auction_Date": auction_date,
        "Announcement_Date": announcement_date,
        "Issue_Date": issue_date,
        "Maturity_Date": maturity_date,
        "Product_Type": product_type,
        "Tenor": tenor or "TBA",
        "Issue_Code": (issue_code or "TBA").upper() if (issue_code or "").upper() != "TBA" else "TBA",
        "ISIN_Code": isin_code.upper() if isin_code else "",
        "Note": normalize_note(note, "-"),
        "Status": status or "TBA",
        "Calendar_Year": yr,
        "Source": source,
        "Last_Checked_SGT": checked_sgt,
    }


def parse_tables(
    tables: List[Dict[str, Any]],
    source_name: str,
    source_url: str,
    detected_year: str,
    checked_sgt: str,
) -> Tuple[List[Dict[str, str]], List[str]]:
    records: List[Dict[str, str]] = []
    summaries: List[str] = []

    for idx, tbl in enumerate(tables):
        rows = tbl["rows"]
        ctx = tbl.get("context", "")
        hdr_idx, headers = find_header_row(rows)
        sample_idx = (hdr_idx + 1) if (hdr_idx >= 0 and hdr_idx + 1 < len(rows)) else (0 if rows else -1)
        sample_txt = " | ".join(c["text"] for c in rows[sample_idx]) if sample_idx >= 0 else ""
        summaries.append(
            f"table[{idx}]: rows={len(rows)}, ctx={truncate(ctx, 70)!r}, "
            f"headers={headers[:10]}, sample={truncate(sample_txt, 120)!r}"
        )

        if hdr_idx < 0 or len(rows) <= hdr_idx + 1:
            continue

        header_joined = " ".join(headers)
        cols = map_columns(headers)

        # Skip Savings Bonds, historical results, MAS Bills, FRN, CMTB tables
        if "closing" in cols and "allotment" in cols:
            continue
        if "cut-off yield" in header_joined or "amount applied" in header_joined:
            continue
        if "auction" not in cols:
            continue
        if any(x in header_joined for x in ("mas bill", "frn", "cmtb", "savings bond")):
            continue

        is_mini_table = ("size_announcement" in cols) or ("mini-auction" in ctx.lower()) or ("mini auction" in ctx.lower())
        is_tbill_table_hint = ("t-bill" in ctx.lower()) or ("tbill" in ctx.lower()) or ("t-bills" in ctx.lower())

        for data_row in rows[hdr_idx + 1:]:
            if len(data_row) < 3:
                continue

            def cell_text(key: str) -> str:
                ci = cols.get(key)
                if ci is None or ci >= len(data_row):
                    return ""
                return data_row[ci]["text"]

            row_texts = " ".join(c["text"] for c in data_row)
            row_links = [lk for c in data_row for lk in c["links"]]
            links_joined = " ".join(row_links)

            if is_excluded_text(row_texts) or is_excluded_text(links_joined):
                continue

            if "no auctions" in row_texts.lower() or "no mini-auction" in row_texts.lower():
                continue

            auction_date = parse_date_iso(cell_text("auction"), allow_range_end=True)
            if not auction_date:
                continue

            ann_date = parse_date_iso(cell_text("announcement"), allow_range_end=True)
            issue_date = parse_date_iso(cell_text("issue"), allow_range_end=True)
            maturity_date = parse_date_iso(cell_text("maturity"), allow_range_end=True)
            raw_status = normalize_status(cell_text("status"))
            if not raw_status:
                for tok in ("Open", "Upcoming", "Closed", "Cancelled", "TBA"):
                    if re.search(rf"\b{tok}\b", row_texts, re.IGNORECASE):
                        raw_status = tok
                        break

            # Mini-auction optional SGS (MD) row
            if is_mini_table or "mini-auction" in row_texts.lower() or "mini auction" in row_texts.lower():
                records.append(make_record(
                    auction_date=auction_date,
                    announcement_date=ann_date,
                    issue_date=issue_date,
                    maturity_date=maturity_date,
                    product_type="SGS (MD)",
                    tenor="TBA",
                    issue_code="TBA",
                    isin_code="",
                    note="Mini-auction",
                    status=raw_status or "TBA",
                    calendar_year=detected_year if detected_year.isdigit() else auction_date[:4],
                    source=f"{source_name}:{source_url}",
                    checked_sgt=checked_sgt,
                ))
                continue

            code_cell = cell_text("issue_code")
            link_code = extract_issue_code_from_links(row_links)
            isin_cell = cell_text("isin")
            m_isin = ISIN_RE.search(isin_cell) or ISIN_RE.search(row_texts)
            isin_code = m_isin.group(1).upper() if m_isin else ""

            m_tbill = TBILL_CODE_RE.search(code_cell) or TBILL_CODE_RE.search(link_code) or TBILL_CODE_RE.search(row_texts)
            m_sgs = SGS_CODE_RE.search(code_cell) or SGS_CODE_RE.search(link_code) or SGS_CODE_RE.search(row_texts)
            sgs_type_cell = cell_text("sgs_type")

            # Strict SGS (MD) branch
            if "sgs_type" in cols or (m_sgs and not m_tbill) or "auction-sgs-market-development-bonds" in links_joined.lower():
                type_check = f"{sgs_type_cell} {row_texts} {links_joined}".lower()
                is_md = (
                    "sgs (md)" in type_check
                    or "market development" in type_check
                    or "auction-sgs-market-development-bonds" in type_check
                )
                if not is_md:
                    # Fail safe: never let an untyped/Infra/Green bond slip in
                    continue
                tenor = normalize_tenor(cell_text("tenor"), "SGS (MD)", context=f"{ctx} {row_texts}")
                if not tenor:
                    continue
                issue_code = m_sgs.group(1).upper() if m_sgs else (clean_text(code_cell).upper() or "TBA")
                note = normalize_note(cell_text("reopen"), "-")
                records.append(make_record(
                    auction_date=auction_date,
                    announcement_date=ann_date,
                    issue_date=issue_date,
                    maturity_date=maturity_date,
                    product_type="SGS (MD)",
                    tenor=tenor,
                    issue_code=issue_code,
                    isin_code=isin_code,
                    note=note,
                    status=raw_status or "Upcoming",
                    calendar_year=detected_year if detected_year.isdigit() else auction_date[:4],
                    source=f"{source_name}:{source_url}",
                    checked_sgt=checked_sgt,
                ))
                continue

            # Strict T-bill branch (3M / 6M / 1Y)
            if m_tbill or is_tbill_table_hint or "auction-t-bill" in links_joined.lower() or "t-bill" in row_texts.lower():
                tenor = normalize_tenor(cell_text("tenor"), "T-bills", context=f"{ctx} {row_texts}")
                if tenor not in {"3M", "6M", "1Y"}:
                    continue
                issue_code = m_tbill.group(1).upper() if m_tbill else (clean_text(code_cell).upper() or "TBA")
                records.append(make_record(
                    auction_date=auction_date,
                    announcement_date=ann_date,
                    issue_date=issue_date,
                    maturity_date=maturity_date,
                    product_type="T-bills",
                    tenor=tenor,
                    issue_code=issue_code,
                    isin_code=isin_code,
                    note="-",
                    status=raw_status or "Upcoming",
                    calendar_year=detected_year if detected_year.isdigit() else auction_date[:4],
                    source=f"{source_name}:{source_url}",
                    checked_sgt=checked_sgt,
                ))

    return records, summaries


# ---------------------------------------------------------------------------
# Strategy A2: Auction Updates list parser (catches BS27100V on Bonds & Bills / T-bills)
# ---------------------------------------------------------------------------
def html_to_lines(raw_html: str) -> List[str]:
    stripped = re.sub(r"<(script|style)[^>]*>.*?</\1>", "\n", raw_html, flags=re.IGNORECASE | re.DOTALL)
    stripped = re.sub(r"<(?:br\s*/?|/li|/p|/div|/tr|/h[1-6]|/dd|/dt)>", "\n", stripped, flags=re.IGNORECASE)
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    lines = [clean_text(ln) for ln in stripped.splitlines()]
    return [ln for ln in lines if ln]


def parse_update_lines(raw_html: str, source_name: str, source_url: str, checked_sgt: str) -> List[Dict[str, str]]:
    lines = html_to_lines(raw_html)
    records: List[Dict[str, str]] = []
    seen_local: Set[Tuple[str, str, str]] = set()

    for i in range(len(lines)):
        # Window covers either single-line ("30 Dec 2026 Open BS27100V 6-Month T-bill")
        # or split 3-line cards ("30 Dec 2026", "Open", "BS27100V 6-Month T-bill")
        ln = lines[i]
        if not (DMY_RE.search(ln) or ISO_RE.search(ln)):
            continue
        auc_date = parse_date_iso(ln)
        if not auc_date:
            continue

        window = " | ".join(lines[i : min(i + 4, len(lines))])
        if is_excluded_text(window):
            continue

        m_code = TBILL_CODE_RE.search(window)
        if not m_code:
            continue
        if "t-bill" not in window.lower() and "tbill" not in window.lower():
            continue

        status = ""
        m_st = re.search(r"\b(Open|Upcoming|Closed|Cancelled)\b", window, re.IGNORECASE)
        if m_st:
            status = normalize_status(m_st.group(1))
        if not status:
            continue

        tenor = normalize_tenor("", "T-bills", context=window)
        if tenor not in {"3M", "6M", "1Y"}:
            continue

        code = m_code.group(1).upper()
        key = (auc_date, code, status)
        if key in seen_local:
            continue
        seen_local.add(key)

        records.append(make_record(
            auction_date=auc_date,
            product_type="T-bills",
            tenor=tenor,
            issue_code=code,
            status=status,
            calendar_year=auc_date[:4],
            source=f"{source_name}:updates",
            checked_sgt=checked_sgt,
        ))
    return records


# ---------------------------------------------------------------------------
# Strategy B: Embedded JSON & API/CSV Payload Parser
# ---------------------------------------------------------------------------
def first_key(obj: Dict[str, Any], candidates: Tuple[str, ...]) -> Any:
    lower_map = {k.lower(): v for k, v in obj.items()}
    for c in candidates:
        if c.lower() in lower_map:
            return lower_map[c.lower()]
    return None


def walk_json_for_records(
    obj: Any,
    source_name: str,
    checked_sgt: str,
    out: List[Dict[str, str]],
    depth: int = 0,
) -> None:
    if depth > 12:
        return
    if isinstance(obj, list):
        for item in obj:
            walk_json_for_records(item, source_name, checked_sgt, out, depth + 1)
        return
    if not isinstance(obj, dict):
        return

    raw_auc = first_key(obj, ("auction_date", "auctionDate", "date_of_auction", "auction_dt"))
    if raw_auc is not None:
        auc_date = parse_date_iso(raw_auc, allow_range_end=True)
        if auc_date:
            issue_code_raw = clean_text(first_key(obj, ("issue_code", "issueCode", "code")) or "")
            isin_raw = clean_text(first_key(obj, ("isin_code", "isinCode", "isin")) or "")
            bill_bond_ind = clean_text(first_key(obj, ("bill_bond_ind", "billBondInd")) or "").lower()
            product_type_raw = clean_text(first_key(obj, ("product_type", "productType")) or "")
            sgs_type_raw = clean_text(first_key(obj, ("sgs_type", "sgsType", "security_type", "securityType")) or "")
            title_raw = clean_text(first_key(obj, ("title", "name", "description", "issue_type", "issueType")) or "")
            tenor_raw = first_key(obj, ("raw_tenor", "auction_tenor", "tenor", "term", "maturity_tenor"))
            ann_date = parse_date_iso(first_key(obj, ("ann_date", "announcement_date", "announcementDate")) or "")
            issue_date = parse_date_iso(first_key(obj, ("issue_date", "issueDate")) or "")
            maturity_date = parse_date_iso(first_key(obj, ("maturity_date", "maturityDate")) or "")
            status = normalize_status(first_key(obj, ("status", "auction_status", "auctionStatus")) or "")
            note_raw = first_key(obj, ("reopen_ind", "new_reopen", "newOrReopen", "note", "remarks")) or "-"

            combined = f"{product_type_raw} {sgs_type_raw} {title_raw} {note_raw}"
            if not is_excluded_text(combined):
                if bill_bond_ind == "bill" and product_type_raw.upper() == "B":
                    tenor = normalize_tenor(tenor_raw, "T-bills", context=combined)
                    if tenor in {"3M", "6M", "1Y"} and issue_code_raw:
                        out.append(make_record(
                            auction_date=auc_date, announcement_date=ann_date, issue_date=issue_date,
                            maturity_date=maturity_date, product_type="T-bills", tenor=tenor,
                            issue_code=issue_code_raw, isin_code=isin_raw, note="-",
                            status=status or "Upcoming", calendar_year=auc_date[:4],
                            source=source_name, checked_sgt=checked_sgt,
                        ))
                elif bill_bond_ind == "bond" and product_type_raw.upper() == "N" and "md" in sgs_type_raw.lower():
                    tenor = normalize_tenor(tenor_raw, "SGS (MD)", context=combined)
                    out.append(make_record(
                        auction_date=auc_date, announcement_date=ann_date, issue_date=issue_date,
                        maturity_date=maturity_date, product_type="SGS (MD)", tenor=tenor or "TBA",
                        issue_code=issue_code_raw or "TBA", isin_code=isin_raw, note=str(note_raw),
                        status=status or "Upcoming", calendar_year=auc_date[:4],
                        source=source_name, checked_sgt=checked_sgt,
                    ))
                elif not bill_bond_ind and TBILL_CODE_RE.fullmatch(issue_code_raw.upper()):
                    tenor = normalize_tenor(tenor_raw, "T-bills", context=combined)
                    if tenor in {"3M", "6M", "1Y"}:
                        out.append(make_record(
                            auction_date=auc_date, announcement_date=ann_date, issue_date=issue_date,
                            maturity_date=maturity_date, product_type="T-bills", tenor=tenor,
                            issue_code=issue_code_raw, isin_code=isin_raw, note="-",
                            status=status or "Upcoming", calendar_year=auc_date[:4],
                            source=source_name, checked_sgt=checked_sgt,
                        ))
                elif not bill_bond_ind and ("sgs (md)" in combined.lower() or "market development" in combined.lower()):
                    tenor = normalize_tenor(tenor_raw, "SGS (MD)", context=combined)
                    out.append(make_record(
                        auction_date=auction_date, announcement_date=ann_date, issue_date=issue_date,
                        maturity_date=maturity_date, product_type="SGS (MD)", tenor=tenor or "TBA",
                        issue_code=issue_code_raw or "TBA", isin_code=isin_raw, note=str(note_raw),
                        status=status or "Upcoming", calendar_year=auc_date[:4],
                        source=source_name, checked_sgt=checked_sgt,
                    ))
                elif not bill_bond_ind and ("mini-auction" in combined.lower() or "mini auction" in combined.lower()):
                    out.append(make_record(
                        auction_date=auc_date, announcement_date=ann_date, issue_date=issue_date,
                        maturity_date=maturity_date, product_type="SGS (MD)", tenor="TBA",
                        issue_code="TBA", isin_code="", note="Mini-auction",
                        status=status or "TBA", calendar_year=auc_date[:4],
                        source=source_name, checked_sgt=checked_sgt,
                    ))

    for v in obj.values():
        if isinstance(v, (dict, list)):
            walk_json_for_records(v, source_name, checked_sgt, out, depth + 1)


def extract_embedded_json(raw_html: str) -> List[Any]:
    objs: List[Any] = []
    decoder = json.JSONDecoder()

    # 1) <script type="application/json"> or __NEXT_DATA__
    for m in re.finditer(r"<script([^>]*)>(.*?)</script>", raw_html, re.IGNORECASE | re.DOTALL):
        attrs, body = m.group(1), m.group(2).strip()
        if not body:
            continue
        low_body = body.lower()
        if "application/json" in attrs.lower() or "__next_data__" in attrs.lower():
            try:
                objs.append(json.loads(body))
            except json.JSONDecodeError:
                pass
        elif any(k in low_body for k in ("auction_date", "auctiondate", "issue_code", "issuecode")):
            # Bounded raw_decode scan around assignments
            for am in re.finditer(r"=\s*([\[{])", body):
                if len(objs) >= MAX_JSON_OBJECTS_PER_PAGE:
                    break
                start = am.start(1)
                try:
                    parsed, _ = decoder.raw_decode(body[start:])
                    if isinstance(parsed, (dict, list)):
                        objs.append(parsed)
                except (json.JSONDecodeError, ValueError):
                    continue
        if len(objs) >= MAX_JSON_OBJECTS_PER_PAGE:
            break

    # 2) HTML data-* JSON attributes
    for m in re.finditer(
        r"""data-(?:props|params|json|state|config|items|rows|data|model|component|table)\s*=\s*(["'])(.*?)\1""",
        raw_html,
        re.IGNORECASE | re.DOTALL,
    ):
        if len(objs) >= MAX_JSON_OBJECTS_PER_PAGE:
            break
        val = html.unescape(m.group(2)).strip()
        if not val or val[0] not in "[{":
            continue
        if any(k in val.lower() for k in ("auction", "issue", "calendar", "tbill", "sgs")):
            try:
                objs.append(json.loads(val))
            except json.JSONDecodeError:
                continue

    return objs


def parse_csv_payload(csv_text: str, source_name: str, checked_sgt: str) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    lines = csv_text.splitlines()
    if len(lines) < 2:
        return out
    try:
        reader = csv.DictReader(lines)
        if not reader.fieldnames:
            return out
        for row in reader:
            walk_json_for_records(row, source_name, checked_sgt, out)
    except Exception:
        return out
    return out


# ---------------------------------------------------------------------------
# Strategy C: Diagnostics & Endpoint Discovery
# ---------------------------------------------------------------------------
def discover_hints(raw_html: str, base_url: str) -> Tuple[List[str], List[str], List[str]]:
    normalized = html.unescape(raw_html).replace(r"\/", "/")
    all_urls: Set[str] = set()
    pdf_hints: Set[str] = set()

    for m in URL_HINT_RE.finditer(normalized):
        cand = m.group(0).strip().rstrip(".,;\"'")
        if cand.startswith("//"):
            cand = "https:" + cand
        elif cand.startswith("/"):
            cand = urljoin(base_url, cand)
        cand = cand.split("#", 1)[0]
        if len(cand) > 260:
            continue
        parsed = urlparse(cand)
        if parsed.scheme not in {"http", "https"}:
            continue
        if parsed.netloc.lower() not in ALLOWED_HOSTS:
            continue
        if ".pdf" in parsed.path.lower() and any(
            k in parsed.path.lower() for k in ("calendar", "issuance", "sgs", "t-bill")
        ):
            pdf_hints.add(cand)
        all_urls.add(cand)

    # Marker diagnostics
    marker_hits: List[str] = []
    for mk in DIAG_MARKERS:
        pos = normalized.lower().find(mk.lower())
        if pos >= 0:
            lo = max(0, pos - 60)
            hi = min(len(normalized), pos + len(mk) + 120)
            snippet = truncate(normalized[lo:hi], 180)
            marker_hits.append(f"{mk}=FOUND ({snippet!r})")
        else:
            marker_hits.append(f"{mk}=no")

    attr_hits = [am for am in ATTR_MARKERS if am.lower() in raw_html.lower()]
    if attr_hits:
        marker_hits.append(f"markup_hints={attr_hits}")

    probe_candidates: List[str] = []
    for u in sorted(all_urls):
        ul = u.lower()
        if any(sk in ul for sk in SKIP_PROBE_SUBSTRINGS):
            continue
        is_api_or_data = (
            "/api/" in ul
            or "download" in ul
            or "export" in ul
            or ul.endswith((".json", ".csv"))
        )
        if is_api_or_data and any(inc in ul for inc in PROBE_INCLUDE_SUBSTRINGS):
            probe_candidates.append(u)

    return sorted(all_urls), sorted(pdf_hints), probe_candidates


# ---------------------------------------------------------------------------
# Existing CSV & Read-Only Historical Pricing Loaders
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
            mapped["Auction_Date"] = auc_date
            mapped["Announcement_Date"] = parse_date_iso(mapped["Announcement_Date"])
            mapped["Issue_Date"] = parse_date_iso(mapped["Issue_Date"])
            mapped["Maturity_Date"] = parse_date_iso(mapped["Maturity_Date"])
            mapped["Issue_Code"] = (mapped["Issue_Code"] or "TBA").upper() if mapped["Issue_Code"].upper() != "TBA" else "TBA"
            mapped["ISIN_Code"] = mapped["ISIN_Code"].upper()
            mapped["Note"] = normalize_note(mapped["Note"], "-")
            mapped["Status"] = normalize_status(mapped["Status"]) or "TBA"
            mapped["Calendar_Year"] = mapped["Calendar_Year"] if re.fullmatch(r"20\d{2}", mapped["Calendar_Year"]) else auc_date[:4]
            if mapped["Product_Type"] not in {"T-bills", "SGS (MD)"}:
                if "bill" in mapped["Product_Type"].lower():
                    mapped["Product_Type"] = "T-bills"
                elif "sgs" in mapped["Product_Type"].lower():
                    mapped["Product_Type"] = "SGS (MD)"
                else:
                    continue
            if mapped["Tenor"] in {"", "-"}:
                mapped["Tenor"] = "TBA"
            rows.append(mapped)
    return rows, header_matched


# ---------------------------------------------------------------------------
# Upsert-Merge, TBA Replacement, and Pruning
# ---------------------------------------------------------------------------
def record_key(row: Dict[str, str]) -> Tuple[str, ...]:
    if row["Issue_Code"] == "TBA":
        return (row["Product_Type"], "TBA", row["Auction_Date"], row["Note"])
    return (row["Product_Type"], row["Issue_Code"], row["Auction_Date"])


def semantic_tuple(row: Dict[str, str]) -> Tuple[str, ...]:
    return tuple(row.get(k, "") for k in SEMANTIC_FIELDS)


def merge_field_pair(base: Dict[str, str], incoming: Dict[str, str], prefer_incoming_status: bool) -> Dict[str, str]:
    merged = dict(base)
    for col in ("Announcement_Date", "Issue_Date", "Maturity_Date", "ISIN_Code"):
        if incoming.get(col) and not merged.get(col):
            merged[col] = incoming[col]
        elif incoming.get(col) and merged.get(col) and prefer_incoming_status:
            merged[col] = incoming[col]

    if incoming.get("Tenor") and incoming["Tenor"] not in {"", "-", "TBA"}:
        if merged.get("Tenor") in {"", "-", "TBA"} or prefer_incoming_status:
            merged["Tenor"] = incoming["Tenor"]

    if incoming.get("Note") and incoming["Note"] not in {"", "-"}:
        if merged.get("Note") in {"", "-"} or prefer_incoming_status:
            merged["Note"] = incoming["Note"]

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

    if incoming.get("Calendar_Year") and not merged.get("Calendar_Year"):
        merged["Calendar_Year"] = incoming["Calendar_Year"]
    if incoming.get("Source"):
        merged["Source"] = incoming["Source"]
    if incoming.get("Last_Checked_SGT"):
        merged["Last_Checked_SGT"] = incoming["Last_Checked_SGT"]
    return merged


def merge_calendar(
    existing_rows: List[Dict[str, str]],
    live_rows: List[Dict[str, str]],
    priced_keys: Set[Tuple[str, str]],
    today_sgt: date,
) -> Tuple[List[Dict[str, str]], Dict[str, int], bool]:
    cutoff_date = (today_sgt - timedelta(days=PRUNE_BUFFER_DAYS)).isoformat()

    # 1) Deduplicate live rows against each other first (highest status rank wins)
    live_map: Dict[Tuple[str, ...], Dict[str, str]] = {}
    for row in live_rows:
        k = record_key(row)
        if k in live_map:
            live_map[k] = merge_field_pair(live_map[k], row, prefer_incoming_status=False)
        else:
            live_map[k] = dict(row)

    # 2) Seed map from existing rows
    existing_map: Dict[Tuple[str, ...], Dict[str, str]] = {record_key(r): dict(r) for r in existing_rows}
    merged_map: Dict[Tuple[str, ...], Dict[str, str]] = dict(existing_map)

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

    # 3) Replace TBA mini-auction placeholders when a real row exists for (Product_Type, Auction_Date)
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

    # 4) Prune priced rows and rows older than today_sgt - PRUNE_BUFFER_DAYS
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

    final_rows.sort(key=lambda r: (r["Auction_Date"], r["Product_Type"], r["Issue_Code"], r["Note"]))

    old_sem = sorted(semantic_tuple(r) for r in existing_rows)
    new_sem = sorted(semantic_tuple(r) for r in final_rows)
    semantic_changed = (old_sem != new_sem)

    stats = {
        "added": added,
        "updated": updated,
        "replaced_tba": replaced_tba,
        "pruned": pruned,
    }
    return final_rows, stats, semantic_changed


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
    checked_sgt = sgt_dt.strftime("%Y-%m-%d %H:%M SGT")
    mode = "WRITE" if WRITE else "DRY RUN (nothing written)"

    print(f"fetch_mas_calendar.py mode: {mode}; today_sgt={today_sgt.isoformat()}")

    priced_keys = read_priced_keys(HISTORY_CSV)
    existing_rows, header_matched = read_existing_calendar(CALENDAR_CSV)
    print(
        f"inputs: sg_auctions.csv priced_keys={len(priced_keys)}, "
        f"existing={len(existing_rows)} rows ({CALENDAR_CSV}, header_matched={header_matched})"
    )

    session = requests.Session()
    sources = build_sources(today_sgt.year)
    live_rows: List[Dict[str, str]] = []
    discovered_probes: List[str] = []
    seen_probes: Set[str] = set()
    all_pdf_hints: Set[str] = set()
    fetch_ok_primary = False

    for src in sources:
        name = src["name"]
        url = src["url"]
        resp = fetch_url(session, url, HTML_HEADERS)
        if resp is None:
            print(f"[{name}] FETCH FAILED: {url}")
            continue

        ctype = resp.headers.get("Content-Type", "unknown")
        raw_bytes = len(resp.content)
        title_m = TITLE_RE.search(resp.text)
        title = clean_text(title_m.group(1)) if title_m else ""
        print(f"[{name}] HTTP {resp.status_code}, type={ctype}, bytes={raw_bytes:,}, title={title!r}")

        if resp.status_code != 200:
            if not src["optional"]:
                print(f"[{name}] ERROR: non-200 on required source {url}")
            continue

        if not src["optional"]:
            fetch_ok_primary = True

        raw_html = resp.text
        det_year = detect_year_from_html(raw_html, resp.url)

        # Strategy A: HTML tables
        tp = MasTableParser()
        tp.feed(raw_html)
        tp.finalize()
        tbl_rows, tbl_summaries = parse_tables(tp.tables, name, resp.url, det_year, checked_sgt)

        # Strategy A2: Auction Updates card/list lines (primarily T-bill Open/Upcoming rollover)
        upd_rows = parse_update_lines(raw_html, name, resp.url, checked_sgt)

        # Strategy B: Embedded JSON
        json_objs = extract_embedded_json(raw_html)
        json_rows: List[Dict[str, str]] = []
        for jo in json_objs:
            walk_json_for_records(jo, f"{name}:json", checked_sgt, json_rows)

        # Strategy C: Hints + endpoint discovery
        _, pdf_hints, probe_cands = discover_hints(raw_html, resp.url)
        all_pdf_hints.update(pdf_hints)
        for pc in probe_cands:
            if pc not in seen_probes:
                seen_probes.add(pc)
                discovered_probes.append(pc)

        # Marker snippet summary (compact: full snippets only for primary + tbills/cur_year)
        norm_html = html.unescape(raw_html).replace(r"\/", "/")
        found_markers = []
        for mk in DIAG_MARKERS:
            pos = norm_html.lower().find(mk.lower())
            if pos >= 0:
                snippet = truncate(norm_html[max(0, pos - 40) : min(len(norm_html), pos + 120)], 130)
                found_markers.append(f"{mk}: {snippet!r}")
        attr_hits = [am for am in ATTR_MARKERS if am.lower() in raw_html.lower()]

        print(
            f"[{name}] tables={len(tp.tables)}, detected_year={det_year}, "
            f"json_blobs={len(json_objs)}, table_rows={len(tbl_rows)}, "
            f"update_rows={len(upd_rows)}, json_rows={len(json_rows)}"
        )
        for s in tbl_summaries[:12]:
            print(f"[{name}]   {s}")
        if found_markers:
            for fm in found_markers[:6]:
                print(f"[{name}]   marker {fm}")
        else:
            print(f"[{name}]   markers: none of {list(DIAG_MARKERS)} found in raw HTML")
        if attr_hits:
            print(f"[{name}]   markup_hints={attr_hits}")
        if probe_cands:
            print(f"[{name}]   endpoint_hints={probe_cands[:10]}")

        live_rows.extend(tbl_rows)
        live_rows.extend(upd_rows)
        live_rows.extend(json_rows)

    if all_pdf_hints:
        print(f"pdf_hints={sorted(all_pdf_hints)[:6]}")

    # Strategy C2: Read-only probe of discovered JSON/CSV calendar/download endpoints
    if discovered_probes:
        print(f"probing up to {MAX_ENDPOINT_PROBES} discovered endpoint(s) (of {len(discovered_probes)} candidate(s)):")
        for ep in discovered_probes[:MAX_ENDPOINT_PROBES]:
            pr = fetch_url(session, ep, PROBE_HEADERS)
            if pr is None:
                continue
            pctype = pr.headers.get("Content-Type", "unknown")
            print(f"[probe] HTTP {pr.status_code}, type={pctype}, bytes={len(pr.content):,}, url={ep}")
            if pr.status_code != 200:
                continue
            ep_rows: List[Dict[str, str]] = []
            if "json" in pctype.lower() or pr.text.lstrip().startswith(("{", "[")):
                try:
                    data = pr.json()
                    walk_json_for_records(data, f"probe:{ep}", checked_sgt, ep_rows)
                except ValueError:
                    pass
                print(f"[probe]   json parsed_rows={len(ep_rows)}, sample={truncate(pr.text, 180)!r}")
            elif "csv" in pctype.lower() or ("," in pr.text.splitlines()[0] if pr.text.splitlines() else False):
                ep_rows = parse_csv_payload(pr.text, f"probe:{ep}", checked_sgt)
                print(f"[probe]   csv parsed_rows={len(ep_rows)}, sample={truncate(pr.text, 180)!r}")
            else:
                print(f"[probe]   sample={truncate(pr.text, 160)!r}")
            live_rows.extend(ep_rows)

    # Summarize live parse (before merging with existing seed rows)
    live_dedup_keys = {record_key(r): r for r in live_rows}
    live_tbills_reg = sum(1 for r in live_dedup_keys.values() if r["Product_Type"] == "T-bills" and r["Issue_Code"] != "TBA")
    live_sgs_reg = sum(1 for r in live_dedup_keys.values() if r["Product_Type"] == "SGS (MD)" and r["Issue_Code"] != "TBA")
    live_sgs_tba = sum(1 for r in live_dedup_keys.values() if r["Product_Type"] == "SGS (MD)" and r["Issue_Code"] == "TBA")
    print(
        f"live parsed unique: total={len(live_dedup_keys)} "
        f"(T-bills regular={live_tbills_reg}, SGS (MD) regular={live_sgs_reg}, SGS (MD) TBA/mini={live_sgs_tba})"
    )

    merged_rows, stats, semantic_changed = merge_calendar(existing_rows, live_rows, priced_keys, today_sgt)
    prod_counts = Counter(r["Product_Type"] for r in merged_rows)
    status_counts = Counter(r["Status"] for r in merged_rows)
    years_covered = sorted({r["Calendar_Year"] for r in merged_rows if r["Calendar_Year"]})

    print(
        f"result: {len(merged_rows)} rows "
        f"(T-bills={prod_counts.get('T-bills', 0)}, SGS (MD)={prod_counts.get('SGS (MD)', 0)}); "
        f"added={stats['added']}, updated={stats['updated']}, "
        f"replaced_tba={stats['replaced_tba']}, pruned={stats['pruned']}"
    )
    print(f"statuses: {dict(status_counts)}; years_covered: {years_covered}")
    print(f"semantic change detected: {semantic_changed}")

    print(f"preview next {min(15, len(merged_rows))} upcoming rows:")
    for r in merged_rows[:15]:
        print(
            f"  {r['Auction_Date']}  {r['Product_Type']:<8}  {r['Tenor']:<4}  "
            f"{r['Issue_Code']:<10}  {r['Note']:<12}  {r['Status']}"
        )

    # Strict fail-closed check: never report green on a mini-auction-only or empty live parse
    if not fetch_ok_primary:
        print("FAIL-CLOSED: primary MAS calendar page did not return HTTP 200. Nothing written.")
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
