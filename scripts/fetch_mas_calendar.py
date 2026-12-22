#!/usr/bin/env python3
# Keep the forward Singapore T-bill (3M/6M/1Y) and SGS (Market Development) bond
# issuance calendar up to date WITHOUT modifying historical sg_auctions.csv.
#
# Sources (public MAS web pages):
#   1. Main Issuance Calendar (active/next published year, e.g., 2027; rolls in Q4):
#      https://www.mas.gov.sg/bonds-and-bills/auctions-and-issuance-calendar
#   2. T-bills for Individuals (captures late-Q4 open rows like BS27100V after rollover):
#      https://www.mas.gov.sg/bonds-and-bills/singapore-government-t-bills-information-for-individuals
#   3. SGS Bonds for Individuals (captures any late-Q4 SGS bond updates after rollover):
#      https://www.mas.gov.sg/bonds-and-bills/singapore-government-bonds-information-for-individuals
#
# Output:   data/current/mas_upcoming_auctions.csv (chronological upcoming order)
# Read-only reference: data/history/sg_auctions.csv (used ONLY to prune past rows that
#                      are already priced in history; never modified here).
#
# Design notes:
#   - Standalone from store.py and fetch_mas_auctions.py (stdlib + requests only).
#   - Upsert-merges across calendar years so Q4 rollover (e.g., 2026->2027, 2027->2028)
#     never drops remaining current-year auctions.
#   - Excludes SGS (Infra), Green SGS (Infra), MAS Bills, MAS FRN, CMTBs, Savings Bonds.
#   - Only updates Last_Checked_UTC and rewrites the file when semantic data changes.
#   - Environment:
#       WRITE=true            writes CSV (anything else is a dry run)
#       CALENDAR_OUT_PATH     override output path
#       AUCTIONS_HISTORY_PATH override read-only history path
#       KEEP_PAST_DAYS        buffer days past Auction_Date before pruning (default: 14)

import csv
import html
import io
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin

import requests

CALENDAR_URL = os.environ.get(
    "MAS_CALENDAR_URL",
    "https://www.mas.gov.sg/bonds-and-bills/auctions-and-issuance-calendar",
)
TBILLS_URL = os.environ.get(
    "MAS_TBILLS_URL",
    "https://www.mas.gov.sg/bonds-and-bills/singapore-government-t-bills-information-for-individuals",
)
SGS_BONDS_URL = os.environ.get(
    "MAS_SGS_BONDS_URL",
    "https://www.mas.gov.sg/bonds-and-bills/singapore-government-bonds-information-for-individuals",
)
OUT_PATH = os.environ.get("CALENDAR_OUT_PATH", "data/current/mas_upcoming_auctions.csv")
HISTORY_PATH = os.environ.get("AUCTIONS_HISTORY_PATH", "data/history/sg_auctions.csv")
WRITE = os.environ.get("WRITE", "false").strip().lower() == "true"
KEEP_PAST_DAYS = int(os.environ.get("KEEP_PAST_DAYS", "14"))

SGT = timezone(timedelta(hours=8))
TIMEOUT_SECONDS = 45
MAX_ATTEMPTS = 3
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 pf-market-data"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-SG,en;q=0.9",
}

CSV_HEADER = [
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

# Columns compared to decide whether the file meaningfully changed (excludes Last_Checked_UTC).
COMPARE_COLS = [c for c in CSV_HEADER if c != "Last_Checked_UTC"]
MERGE_COLS = [c for c in CSV_HEADER if c != "Last_Checked_UTC"]

ALLOWED_TBILL_TENORS = {"3M", "6M", "1Y"}
TBILL_DEFAULT_DAYS = {"3M": "91", "6M": "182", "1Y": "364"}
TBILL_CODE_PREFIXES = ("BS", "BY", "BT", "BZ")
IGNORED_SECTION_TOKENS = (
    "savings bond",
    "ssb",
    "mas bill",
    "mas frn",
    "floating rate",
    "cmtb",
    "cash management",
    "auction updates",
    "syndication updates",
)
DATE_FORMATS = ("%d %b %Y", "%d %B %Y", "%Y-%m-%d", "%d/%m/%Y")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
YEAR_RE = re.compile(r"\b(20\d{2})\b")
CAL_YEAR_RE = re.compile(r"issuance\s+calendar\s+(20\d{2})", re.I)
HINT_RE = re.compile(
    r"(/api/[A-Za-z0-9_/\-.?=&%]+|/bonds-and-bills/[A-Za-z0-9_/\-.?=&%]*?"
    r"(?:download|csv|json|export|calendar|auction)[A-Za-z0-9_/\-.?=&%]*)",
    re.I,
)


class CalendarError(Exception):
    pass


# ---------------------------------------------------------------- helpers
def clean_text(s):
    if s is None:
        return ""
    s = html.unescape(str(s)).replace("\xa0", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def norm_header(s):
    return re.sub(r"[^a-z0-9]+", "", clean_text(s).lower())


def is_iso_date(s):
    if not s or not ISO_RE.match(s):
        return False
    try:
        date.fromisoformat(s)
        return True
    except ValueError:
        return False


def parse_mas_date(raw):
    s = clean_text(raw).rstrip("*").strip()
    low = s.lower()
    if low in ("", "-", "–", "—", "na", "n/a", "nil"):
        return ""
    if low in ("tba", "tbc", "to be announced", "to be confirmed"):
        return "TBA"
    # Strip trailing day-of-week or note marker
    s_try = re.sub(r"\s*\([^)]*\)\s*$", "", s).strip()
    s_try = re.sub(r"^(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+", "", s_try, flags=re.I)
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s_try, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    # Keep ranges (e.g. "23 May - 27 May 2024") intact without fabricating a single date
    return s


def clean_code(raw):
    s = clean_text(raw).rstrip("*").strip().upper()
    if s in ("", "-", "–", "—", "NA", "N/A", "NIL"):
        return ""
    if s in ("TBA", "TBC", "TO BE ANNOUNCED"):
        return "TBA"
    m = re.match(r"^([A-Z0-9]{6,14})\b", s)
    return m.group(1) if m else s


def clean_status(raw):
    s = clean_text(raw)
    s = re.sub(r"\s*view\s+details\s*$", "", s, flags=re.I)
    s = s.rstrip("*").strip()
    if s in ("", "-", "–", "—"):
        return ""
    low = s.lower()
    if "no mini" in low:
        return "No mini-auction"
    if "cancel" in low:
        return "Cancelled"
    if low.startswith("open"):
        return "Open"
    if low.startswith("upcoming"):
        return "Upcoming"
    if low.startswith("closed"):
        return "Closed"
    return s


def clean_new_reopen(raw, is_mini=False):
    s = clean_text(raw).rstrip("*").strip()
    low = s.lower()
    if low in ("", "-", "–", "—", "na", "n/a"):
        return "Mini-auction" if is_mini else ""
    if "reopen" in low or "re-open" in low:
        return "Mini-auction (Reopen)" if is_mini else "Reopen"
    if "new" in low:
        return "Mini-auction (New)" if is_mini else "New"
    return f"Mini-auction ({s})" if is_mini else s


def normalize_tbill_tenor(raw_tenor, context_text, issue_date, maturity_date):
    src = f"{clean_text(raw_tenor)} {clean_text(context_text)}".lower()
    # Explicitly reject MAS Bills (4/12/36 week)
    if "week" in src and not ("month" in clean_text(raw_tenor).lower() or "year" in clean_text(raw_tenor).lower()):
        return None, None
    label = None
    low_raw = clean_text(raw_tenor).lower()
    for probe in (low_raw, src):
        if "week" in probe and probe is low_raw:
            return None, None
        m_mon = re.search(r"\b(\d+)\s*-?\s*months?\b", probe)
        if m_mon:
            n = int(m_mon.group(1))
            if n == 12:
                label = "1Y"
            else:
                label = f"{n}M"
            break
        m_yr = re.search(r"\b(\d+)\s*-?\s*years?\b", probe)
        if m_yr:
            label = f"{int(m_yr.group(1))}Y"
            break
    if label not in ALLOWED_TBILL_TENORS:
        return None, None
    term_days = TBILL_DEFAULT_DAYS[label]
    if is_iso_date(issue_date) and is_iso_date(maturity_date):
        delta = (date.fromisoformat(maturity_date) - date.fromisoformat(issue_date)).days
        if 60 <= delta <= 400:
            term_days = str(delta)
    return label, term_days


def normalize_sgs_tenor(raw_tenor):
    s = clean_text(raw_tenor).rstrip("*").strip()
    low = s.lower()
    if low in ("", "-", "–", "—", "na", "n/a"):
        return "", ""
    if low in ("tba", "tbc", "to be announced"):
        return "TBA", ""
    m_yr = re.search(r"\b(\d+)\s*-?\s*years?\b", low)
    if m_yr:
        n = int(m_yr.group(1))
        return f"{n}Y", str(n)
    m_num = re.match(r"^(\d+)\s*y$", low)
    if m_num:
        n = int(m_num.group(1))
        return f"{n}Y", str(n)
    return s, ""


def is_sgs_md_allowed(sgs_type_raw, is_mini=False, status=""):
    s = clean_text(sgs_type_raw).rstrip("*").strip()
    low = s.lower()
    if "infra" in low or "green" in low:
        return False, ""
    if "md" in low or "market development" in low:
        return True, "SGS (MD)"
    # Optional mini-auctions sometimes omit SGS Type before bond announcement (or show "No mini-auction").
    if is_mini and (low in ("", "-", "–", "na", "n/a", "tba", "tbc") or status == "No mini-auction"):
        return True, ""
    return False, ""


# ---------------------------------------------------------------- HTML table parser
class TableExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.heading_tag = None
        self.heading_buf = []
        self.recent_headings = []
        self.table_stack = []
        self.tables = []
        self.title_in = False
        self.title_buf = []
        self.page_title = ""
        self.visible_buf = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("script", "style", "noscript", "svg"):
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        attrs_d = dict(attrs)
        if tag == "title":
            self.title_in = True
            self.title_buf = []
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.heading_tag = tag
            self.heading_buf = []
        elif tag == "table":
            self.table_stack.append({
                "headings": list(self.recent_headings[-4:]),
                "caption": "",
                "in_caption": False,
                "caption_buf": [],
                "rows": [],
                "cur_row": None,
                "cur_cell": None,
            })
        elif self.table_stack:
            tbl = self.table_stack[-1]
            if tag == "caption":
                tbl["in_caption"] = True
                tbl["caption_buf"] = []
            elif tag == "tr":
                tbl["cur_row"] = []
            elif tag in ("th", "td") and tbl["cur_row"] is not None:
                try:
                    colspan = max(1, int(attrs_d.get("colspan") or 1))
                except ValueError:
                    colspan = 1
                tbl["cur_cell"] = {"is_th": tag == "th", "colspan": colspan, "buf": []}
            elif tag == "br" and tbl["cur_cell"] is not None:
                tbl["cur_cell"]["buf"].append(" ")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style", "noscript", "svg"):
            if self.skip_depth:
                self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        if tag == "title" and self.title_in:
            self.title_in = False
            self.page_title = clean_text("".join(self.title_buf))
        elif tag == self.heading_tag:
            htxt = clean_text("".join(self.heading_buf))
            if htxt:
                self.recent_headings.append(htxt)
                if len(self.recent_headings) > 12:
                    self.recent_headings.pop(0)
            self.heading_tag = None
            self.heading_buf = []
        elif self.table_stack:
            tbl = self.table_stack[-1]
            if tag == "caption" and tbl["in_caption"]:
                tbl["in_caption"] = False
                tbl["caption"] = clean_text("".join(tbl["caption_buf"]))
            elif tag in ("th", "td") and tbl["cur_cell"] is not None:
                txt = clean_text("".join(tbl["cur_cell"]["buf"]))
                cell = {"text": txt, "is_th": tbl["cur_cell"]["is_th"]}
                tbl["cur_row"].append(cell)
                for _ in range(tbl["cur_cell"]["colspan"] - 1):
                    tbl["cur_row"].append({"text": "", "is_th": cell["is_th"]})
                tbl["cur_cell"] = None
            elif tag == "tr" and tbl["cur_row"] is not None:
                if any(c["text"] for c in tbl["cur_row"]):
                    tbl["rows"].append(tbl["cur_row"])
                tbl["cur_row"] = None
            elif tag == "table":
                finished = self.table_stack.pop()
                self.tables.append(finished)

    def handle_data(self, data):
        if self.skip_depth:
            return
        if self.title_in:
            self.title_buf.append(data)
            return
        self.visible_buf.append(data)
        if self.heading_tag is not None:
            self.heading_buf.append(data)
        if self.table_stack:
            tbl = self.table_stack[-1]
            if tbl["in_caption"]:
                tbl["caption_buf"].append(data)
            elif tbl["cur_cell"] is not None:
                tbl["cur_cell"]["buf"].append(data)


def detect_source_year(extractor, url, rows):
    for text_src in [extractor.page_title, " ".join(extractor.recent_headings), " ".join(extractor.visible_buf[:400])]:
        m = CAL_YEAR_RE.search(text_src)
        if m:
            return m.group(1)
    m_url = YEAR_RE.search(url)
    if m_url:
        return m_url.group(1)
    yrs = [r["Auction_Date"][:4] for r in rows if is_iso_date(r.get("Auction_Date", ""))]
    if yrs:
        return Counter(yrs).most_common(1)[0][0]
    return ""


def find_col(col_map, candidates):
    for cand in candidates:
        if cand in col_map:
            return col_map[cand]
    for cand in candidates:
        for k, idx in col_map.items():
            if cand in k:
                return idx
    return None


def get_cell(row_texts, idx):
    if idx is None or idx >= len(row_texts):
        return ""
    return row_texts[idx]


def parse_html_tables(body, url, stamp_utc):
    parser = TableExtractor()
    parser.feed(body)
    rows_out = []
    header_samples = []

    for tbl in parser.tables:
        if len(tbl["rows"]) < 2:
            continue
        # Locate header row (first row containing auctiondate or bondannouncementdate)
        hdr_idx = None
        col_map = {}
        for i, r in enumerate(tbl["rows"][:3]):
            normed = [norm_header(c["text"]) for c in r]
            if any("auctiondate" in h for h in normed) and any(
                k in h for h in normed for k in ("issuecode", "sgstype", "tenor", "bondannouncement")
            ):
                hdr_idx = i
                for idx, h in enumerate(normed):
                    if h and h not in col_map:
                        col_map[h] = idx
                break
        if hdr_idx is None:
            continue

        raw_hdr_texts = [c["text"] for c in tbl["rows"][hdr_idx]]
        header_samples.append(" | ".join(raw_hdr_texts))
        ctx_text = " ".join(tbl["headings"] + ([tbl["caption"]] if tbl["caption"] else []))
        ctx_low = ctx_text.lower()
        hdr_joined = " ".join(col_map.keys())

        # Skip unrelated tables (SSB, MAS Bills, MAS FRN, CMTBs, etc.)
        if "closingdate" in hdr_joined and "allotmentdate" in hdr_joined:
            continue
        if any(tok in ctx_low for tok in ("savings bond", "mas bill", "mas frn", "floating rate", "cmtb", "cash management")):
            # Guard in case a shared page heading mentions unrelated products above a valid table
            if not ("sgs type" in " ".join(raw_hdr_texts).lower() or "t-bill" in ctx_low.split()[-3:]):
                if "sgstype" not in hdr_joined and "newreopen" not in hdr_joined:
                    continue

        is_mini = (
            "mini-auction" in ctx_low
            or "mini auction" in ctx_low
            or "bondannouncementdate" in hdr_joined
            or "sizeannouncementdate" in hdr_joined
        )
        is_sgs = (
            is_mini
            or "sgstype" in hdr_joined
            or "newreopen" in hdr_joined
            or ("sgs" in ctx_low and "t-bill" not in ctx_low)
        )
        is_tbill = (not is_sgs) and (
            "t-bill" in ctx_low
            or "tbill" in ctx_low
            or "tenor" in hdr_joined
        )

        idx_ann = find_col(col_map, ["bondannouncementdate", "announcementdate"])
        idx_size_ann = find_col(col_map, ["sizeannouncementdate"])
        idx_auc = find_col(col_map, ["auctiondate"])
        idx_iss = find_col(col_map, ["issuedate"])
        idx_mat = find_col(col_map, ["maturitydate"])
        idx_tenor = find_col(col_map, ["tenor"])
        idx_new_reopen = find_col(col_map, ["newreopen", "issuetype"])
        idx_code = find_col(col_map, ["issuecode"])
        idx_isin = find_col(col_map, ["isincode", "isin"])
        idx_sgs_type = find_col(col_map, ["sgstype"])
        idx_status = find_col(col_map, ["status"])

        for raw_row in tbl["rows"][hdr_idx + 1:]:
            cells = [c["text"] for c in raw_row]
            if not any(cells):
                continue
            ann_date = parse_mas_date(get_cell(cells, idx_ann))
            size_ann_date = parse_mas_date(get_cell(cells, idx_size_ann))
            auc_date = parse_mas_date(get_cell(cells, idx_auc))
            iss_date = parse_mas_date(get_cell(cells, idx_iss))
            mat_date = parse_mas_date(get_cell(cells, idx_mat))
            raw_tenor = get_cell(cells, idx_tenor)
            issue_code = clean_code(get_cell(cells, idx_code))
            isin_code = clean_code(get_cell(cells, idx_isin))
            status = clean_status(get_cell(cells, idx_status))

            if not (auc_date or iss_date or issue_code):
                continue

            if is_sgs:
                sgs_type_raw = get_cell(cells, idx_sgs_type)
                allowed, sgs_type_norm = is_sgs_md_allowed(sgs_type_raw, is_mini=is_mini, status=status)
                if not allowed:
                    continue
                tenor_label, term_val = normalize_sgs_tenor(raw_tenor)
                new_reopen = clean_new_reopen(get_cell(cells, idx_new_reopen), is_mini=is_mini)
                if not issue_code:
                    issue_code = "TBA" if (is_mini or status != "No mini-auction") else ""
                if not issue_code and status == "No mini-auction":
                    issue_code = "TBA"
                rows_out.append({
                    "Auction_Date": auc_date or ("TBA" if is_mini else ""),
                    "Issue_Code": issue_code,
                    "Product_Type": "SGS (MD)",
                    "SGS_Type": sgs_type_norm,
                    "Tenor_Label": tenor_label,
                    "Term_At_Auction": term_val,
                    "New_Reopen": new_reopen,
                    "Announcement_Date": ann_date,
                    "Size_Announcement_Date": size_ann_date,
                    "Issue_Date": iss_date,
                    "Maturity_Date": mat_date,
                    "ISIN_Code": isin_code,
                    "Status": status,
                    "Source_Year": "",
                    "Source_URL": url,
                    "Last_Checked_UTC": stamp_utc,
                })
            elif is_tbill:
                # Reject non-T-bill codes (e.g. MAS Bills ML/MA/MD, SGS bonds N/NX/NY/NZ)
                if issue_code and issue_code != "TBA" and not issue_code.startswith(TBILL_CODE_PREFIXES):
                    continue
                tenor_label, term_days = normalize_tbill_tenor(raw_tenor, ctx_text, iss_date, mat_date)
                if not tenor_label:
                    continue
                if not issue_code:
                    continue
                rows_out.append({
                    "Auction_Date": auc_date,
                    "Issue_Code": issue_code,
                    "Product_Type": "T-bills",
                    "SGS_Type": "",
                    "Tenor_Label": tenor_label,
                    "Term_At_Auction": term_days,
                    "New_Reopen": "",
                    "Announcement_Date": ann_date,
                    "Size_Announcement_Date": "",
                    "Issue_Date": iss_date,
                    "Maturity_Date": mat_date,
                    "ISIN_Code": isin_code,
                    "Status": status,
                    "Source_Year": "",
                    "Source_URL": url,
                    "Last_Checked_UTC": stamp_utc,
                })

    source_year = detect_source_year(parser, url, rows_out)
    for r in rows_out:
        r["Source_Year"] = r["Auction_Date"][:4] if is_iso_date(r["Auction_Date"]) else source_year
    return rows_out, {
        "title": parser.page_title,
        "table_count": len(parser.tables),
        "header_samples": header_samples,
        "source_year": source_year,
    }


# ---------------------------------------------------------------- JSON fallback parser
def _walk_json_candidates(obj, out):
    if isinstance(obj, dict):
        keys_low = {re.sub(r"[^a-z0-9]", "", k.lower()): v for k, v in obj.items()}
        has_auc = any(k in keys_low for k in ("auctiondate", "aucdate"))
        has_code = any(k in keys_low for k in ("issuecode", "code"))
        if has_auc and has_code:
            out.append(keys_low)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _walk_json_candidates(v, out)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _walk_json_candidates(item, out)


def parse_script_json(body, url, stamp_utc):
    candidates = []
    for m in re.finditer(r"<script[^>]*>(.*?)</script>", body, flags=re.S | re.I):
        raw = m.group(1).strip()
        if not raw or ("auction" not in raw.lower()):
            continue
        blob = None
        if raw.startswith("{") or raw.startswith("["):
            blob = raw
        elif "__NEXT_DATA__" in m.group(0):
            blob = raw
        else:
            m_assign = re.search(r"=\s*(\{.*\}|\[.*\])\s*;?\s*$", raw, flags=re.S)
            if m_assign:
                blob = m_assign.group(1)
        if not blob:
            continue
        try:
            data = json.loads(blob)
        except (ValueError, json.JSONDecodeError):
            continue
        _walk_json_candidates(data, candidates)

    rows_out = []
    for d in candidates:
        code = clean_code(d.get("issuecode") or d.get("code") or "")
        auc_date = parse_mas_date(d.get("auctiondate") or d.get("aucdate") or "")
        iss_date = parse_mas_date(d.get("issuedate") or "")
        mat_date = parse_mas_date(d.get("maturitydate") or "")
        ann_date = parse_mas_date(d.get("bondannouncementdate") or d.get("announcementdate") or "")
        size_ann = parse_mas_date(d.get("sizeannouncementdate") or "")
        isin = clean_code(d.get("isincode") or d.get("isin") or "")
        status = clean_status(d.get("status") or "")
        raw_tenor = clean_text(d.get("tenor") or "")
        sgs_type_raw = clean_text(d.get("sgstype") or "")
        ptype_raw = clean_text(d.get("producttype") or "").lower()
        new_reopen_raw = clean_text(d.get("newreopen") or "")
        if not auc_date or not code:
            continue
        if sgs_type_raw or "sgs" in ptype_raw or code.startswith(("N", "S")):
            if code.startswith("S"):
                continue  # skip SSB / unrelated
            allowed, sgs_type_norm = is_sgs_md_allowed(sgs_type_raw, is_mini="mini" in ptype_raw, status=status)
            if not allowed:
                continue
            tenor_label, term_val = normalize_sgs_tenor(raw_tenor)
            rows_out.append({
                "Auction_Date": auc_date,
                "Issue_Code": code,
                "Product_Type": "SGS (MD)",
                "SGS_Type": sgs_type_norm,
                "Tenor_Label": tenor_label,
                "Term_At_Auction": term_val,
                "New_Reopen": clean_new_reopen(new_reopen_raw, is_mini="mini" in ptype_raw),
                "Announcement_Date": ann_date,
                "Size_Announcement_Date": size_ann,
                "Issue_Date": iss_date,
                "Maturity_Date": mat_date,
                "ISIN_Code": isin,
                "Status": status,
                "Source_Year": auc_date[:4] if is_iso_date(auc_date) else "",
                "Source_URL": url,
                "Last_Checked_UTC": stamp_utc,
            })
        elif code.startswith(TBILL_CODE_PREFIXES) or "t-bill" in ptype_raw or "tbill" in ptype_raw:
            tenor_label, term_days = normalize_tbill_tenor(raw_tenor, ptype_raw, iss_date, mat_date)
            if not tenor_label:
                continue
            rows_out.append({
                "Auction_Date": auc_date,
                "Issue_Code": code,
                "Product_Type": "T-bills",
                "SGS_Type": "",
                "Tenor_Label": tenor_label,
                "Term_At_Auction": term_days,
                "New_Reopen": "",
                "Announcement_Date": ann_date,
                "Size_Announcement_Date": "",
                "Issue_Date": iss_date,
                "Maturity_Date": mat_date,
                "ISIN_Code": isin,
                "Status": status,
                "Source_Year": auc_date[:4] if is_iso_date(auc_date) else "",
                "Source_URL": url,
                "Last_Checked_UTC": stamp_utc,
            })
    return rows_out


# ---------------------------------------------------------------- HTTP + diagnostics
def fetch_html(url):
    last_err = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT_SECONDS)
            if resp.status_code != 200:
                raise CalendarError(f"HTTP {resp.status_code} from {url}")
            return resp.status_code, resp.headers.get("Content-Type", ""), resp.text
        except (requests.RequestException, CalendarError) as e:
            last_err = e
            if attempt < MAX_ATTEMPTS:
                time.sleep(2 * attempt)
    raise CalendarError(f"Failed to fetch {url} after {MAX_ATTEMPTS} attempts: {last_err}")


def print_diagnostics(label, url, status, content_type, body, meta):
    hints = sorted(set(HINT_RE.findall(body)))[:15]
    print(f"  [{label}] HTTP {status}, type={content_type}, bytes={len(body):,}, title={meta['title']!r}")
    print(f"  [{label}] tables={meta['table_count']}, detected_year={meta['source_year'] or 'unknown'}")
    if meta["header_samples"]:
        print(f"  [{label}] matched table headers ({len(meta['header_samples'])}):")
        for h in meta["header_samples"][:6]:
            print(f"    - {h}")
    if hints:
        print(f"  [{label}] endpoint/download hints found in markup:")
        for u in hints:
            print(f"    - {urljoin(url, u)}")


# ---------------------------------------------------------------- storage + merge
def read_existing_calendar(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        rd = csv.DictReader(f)
        cols = rd.fieldnames or []
        lost = [c for c in cols if c not in CSV_HEADER]
        if lost:
            raise CalendarError(f"{path}: unexpected existing columns {lost}; refusing to drop them")
        return [{c: clean_text(r.get(c, "")) for c in CSV_HEADER} for r in rd]


def read_priced_history_keys(path):
    keys = set()
    if not os.path.exists(path):
        return keys
    with open(path, newline="", encoding="utf-8") as f:
        rd = csv.DictReader(f)
        for r in rd:
            ad = (r.get("Auction_Date") or "").strip()
            ic = (r.get("Issue_Code") or "").strip().upper()
            if ad and ic:
                keys.add((ad, ic))
    return keys


def row_key(r):
    pt = r["Product_Type"]
    ic = r["Issue_Code"] or "TBA"
    iss = r["Issue_Date"]
    auc = r["Auction_Date"] or "TBA"
    if ic != "TBA" and is_iso_date(iss):
        return (pt, ic, iss)
    return (pt, ic, auc)


def row_sort_key(r):
    ad = r["Auction_Date"]
    if is_iso_date(ad):
        return (0, ad, r["Product_Type"], r["Tenor_Label"], r["Issue_Code"])
    iss = r["Issue_Date"] if is_iso_date(r["Issue_Date"]) else "9999-99-99"
    return (1, iss, r["Product_Type"], r["Tenor_Label"], r["Issue_Code"])


def semantic_snapshot(rows):
    return [{c: r.get(c, "") for c in COMPARE_COLS} for r in rows]


def merge_and_prune(existing, incoming, priced_keys, today_sgt, stamp_utc):
    merged = {}
    for r in existing:
        merged[row_key(r)] = dict(r)

    added, updated, replaced_tba = 0, 0, 0
    for nr in incoming:
        # If a previously TBA mini-auction gets a real Issue_Code for the same auction date, replace placeholder.
        if nr["Issue_Code"] not in ("", "TBA") and is_iso_date(nr["Auction_Date"]):
            tba_keys = [
                k for k, old in merged.items()
                if old["Product_Type"] == nr["Product_Type"]
                and old["Issue_Code"] == "TBA"
                and old["Auction_Date"] == nr["Auction_Date"]
                and "mini" in old.get("New_Reopen", "").lower()
            ]
            for tk in tba_keys:
                del merged[tk]
                replaced_tba += 1

        k = row_key(nr)
        cur = merged.get(k)
        if cur is None:
            row_new = dict(nr)
            row_new["Last_Checked_UTC"] = stamp_utc
            merged[k] = row_new
            added += 1
            continue

        row_changed = False
        for c in MERGE_COLS:
            nv = nr.get(c, "")
            if nv == "":
                continue
            ov = cur.get(c, "")
            # Never replace a concrete value with TBA
            if nv == "TBA" and ov not in ("", "TBA"):
                continue
            if nv != ov:
                cur[c] = nv
                row_changed = True
        if row_changed:
            cur["Last_Checked_UTC"] = stamp_utc
            updated += 1

    # Prune stale past rows (keep recent 14-day buffer unless already priced & closed/past).
    today_iso = today_sgt.isoformat()
    cutoff_iso = (today_sgt - timedelta(days=KEEP_PAST_DAYS)).isoformat()
    kept = []
    pruned = 0
    for r in merged.values():
        ad = r["Auction_Date"]
        iss = r["Issue_Date"]
        ic = r["Issue_Code"]
        if is_iso_date(ad):
            if ad < cutoff_iso:
                pruned += 1
                continue
            if ad < today_iso and (ad, ic) in priced_keys:
                pruned += 1
                continue
        elif is_iso_date(iss) and iss < cutoff_iso:
            pruned += 1
            continue
        kept.append(r)

    kept.sort(key=row_sort_key)
    return kept, {"added": added, "updated": updated, "replaced_tba": replaced_tba, "pruned": pruned}


def render_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_HEADER)
    for r in rows:
        w.writerow([r.get(c, "") for c in CSV_HEADER])
    return buf.getvalue()


# ---------------------------------------------------------------- main flow
def run():
    now_utc = datetime.now(timezone.utc)
    today_sgt = now_utc.astimezone(SGT).date()
    stamp_utc = now_utc.strftime("%Y-%m-%dT%H:%MZ")
    print(f"mode: {'WRITE' if WRITE else 'DRY RUN (nothing written)'}; today_sgt={today_sgt.isoformat()}")

    existing = read_existing_calendar(OUT_PATH)
    priced_keys = read_priced_history_keys(HISTORY_PATH)
    print(f"existing calendar rows: {len(existing)}; priced history keys loaded: {len(priced_keys):,}")

    sources = [
        ("calendar", CALENDAR_URL, True),
        ("tbills", TBILLS_URL, False),
        ("sgs_bonds", SGS_BONDS_URL, False),
    ]

    all_incoming = []
    primary_ok = False
    for label, url, required in sources:
        try:
            status, ctype, body = fetch_html(url)
            rows, meta = parse_html_tables(body, url, stamp_utc)
            if not rows:
                json_rows = parse_script_json(body, url, stamp_utc)
                if json_rows:
                    print(f"  [{label}] HTML table parser found 0 rows; JSON script fallback found {len(json_rows)} rows.")
                    rows = json_rows
            print_diagnostics(label, url, status, ctype, body, meta)
            print(f"  [{label}] parsed {len(rows)} T-bill / SGS (MD) row(s)")

            if label == "calendar":
                det_yr = meta["source_year"]
                if det_yr and int(det_yr) < today_sgt.year:
                    raise CalendarError(
                        f"Main calendar page reports stale year {det_yr} (< {today_sgt.year})"
                    )
                if not rows:
                    raise CalendarError(
                        "Main MAS calendar page returned 0 parseable T-bill/SGS (MD) rows "
                        "(check diagnostics above; MAS may render tables via XHR/API)."
                    )
                primary_ok = True

            all_incoming.extend(rows)
        except CalendarError as e:
            if required:
                raise
            print(f"  WARNING [{label}] skipped: {e}")

    if not primary_ok or not all_incoming:
        raise CalendarError("No valid rows parsed from primary MAS calendar source.")

    # De-duplicate across sources, preferring the main calendar page first then specific product pages.
    dedup = {}
    for r in all_incoming:
        k = row_key(r)
        if k not in dedup:
            dedup[k] = r
        else:
            cur = dedup[k]
            for c in MERGE_COLS:
                if r.get(c, "") and not cur.get(c, ""):
                    cur[c] = r[c]
            # Let Open/Closed/Cancelled/No mini-auction override Upcoming across overlapping pages.
            if r.get("Status") and r["Status"] != cur.get("Status") and r["Status"] != "Upcoming":
                cur["Status"] = r["Status"]
    incoming_dedup = list(dedup.values())

    merged, stats = merge_and_prune(existing, incoming_dedup, priced_keys, today_sgt, stamp_utc)
    by_prod = Counter(r["Product_Type"] for r in merged)
    by_status = Counter(r["Status"] or "(blank)" for r in merged)
    print(
        f"result: {len(merged)} rows "
        f"(T-bills={by_prod.get('T-bills', 0)}, SGS (MD)={by_prod.get('SGS (MD)', 0)}); "
        f"added={stats['added']}, updated={stats['updated']}, "
        f"replaced_tba={stats['replaced_tba']}, pruned={stats['pruned']}"
    )
    print(f"statuses: {dict(by_status)}")

    upcoming_preview = [r for r in merged if r["Auction_Date"] >= today_sgt.isoformat() or r["Auction_Date"] == "TBA"]
    print(f"preview next {min(12, len(upcoming_preview))} upcoming rows:")
    for r in upcoming_preview[:12]:
        print(
            f"  {r['Auction_Date'] or '-':10s}  {r['Product_Type']:8s}  {r['Tenor_Label'] or '-':4s}  "
            f"{r['Issue_Code'] or '-':9s}  {r['New_Reopen'] or '-':13s}  {r['Status'] or '-'}"
        )

    existing_sorted = sorted(existing, key=row_sort_key)
    changed = (not os.path.exists(OUT_PATH)) or (semantic_snapshot(existing_sorted) != semantic_snapshot(merged))
    print(f"semantic change detected: {changed}")

    if not WRITE:
        print("DRY RUN finished: all checks passed, nothing written. Run again with 'write' ticked.")
        return

    if not changed:
        print(f"OK   {OUT_PATH}: no semantic changes; file left untouched.")
        return

    os.makedirs(os.path.dirname(OUT_PATH) or ".", exist_ok=True)
    text = render_csv(merged)
    tmp = OUT_PATH + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, OUT_PATH)
    print(f"OK   {OUT_PATH}: wrote {len(merged)} rows.")


def main():
    try:
        run()
    except (CalendarError, OSError, ValueError) as e:
        print(f"FAIL {e}  (nothing written)")
        sys.exit(1)


if __name__ == "__main__":
    main()
