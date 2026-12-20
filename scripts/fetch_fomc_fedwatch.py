#!/usr/bin/env python3
"""Fetch FOMC meeting dates/decisions and CME FedWatch next-2-meeting probabilities.

Designed for GitHub Actions (no Colab or clipboard UI required).
Seeds data/history/<file> from data/bootstrap/<file> on first run and merges
FedWatch rows via scripts/store.py without losing stored history.
FOMC calendar maintenance marks stale future Pending + Scheduled/Non-Decision
dates Cancelled in place (never deleting rows), clears their rate/metric columns,
reinstates them if they reappear on an official Fed panel, marks strategy-only /
non-rate-decision future Pending meetings as Decision Type "Non-Decision" while
keeping Action "Pending", excludes them from FedWatch polling by default, and
logs all changes to data/history/_corrections_fomc_fedwatch.csv using store.py's
6-column schema.
"""

from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
from html.parser import HTMLParser
import importlib.util
import io
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import pandas as pd
import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import store  # noqa: E402

BOOTSTRAP_DIR = Path(os.environ.get("BOOTSTRAP_DIR", REPO_ROOT / "data" / "bootstrap"))
HISTORY_DIR = Path(os.environ.get("HISTORY_DIR", REPO_ROOT / "data" / "history"))

FOMC_FILE = "FOMC_Dates_Decisions.csv"
FEDWATCH_FILE = "FedWatch.csv"
CORRECTIONS_FILE = "_corrections_fomc_fedwatch.csv"
CORRECTIONS_HEADER = list(
    getattr(store, "CORRECTIONS_HEADER", ["File", "Date", "Column", "Old", "New", "Run_UTC"])
)

FOMC_HEADER = [
    "Announcement Date",
    "Decision Type",
    "Action",
    "Change (bps)",
    "Target Lower (%)",
    "Target Upper (%)",
    "Target Midpoint (%)",
    "Cycle ID",
    "Cycle Phase",
    "Days Since Prior Meeting",
    "Cumulative Move in Cycle (bps)",
    "Months at This Level",
    "Direction Streak",
    "Era",
    "Announced?",
]

FEDWATCH_HEADER = [
    "Snapshot Date",
    "FOMC Meeting Date",
    "Range Lower (bp)",
    "Range Upper (bp)",
    "Probability (%)",
    "Source",
    "Retrieved (SGT)",
    "Cum % in Group",
    "Group Check",
]

FEDWATCH_KEY_COLS = [
    "Snapshot Date",
    "FOMC Meeting Date",
    "Range Lower (bp)",
    "Range Upper (bp)",
]

# Last-resort fallback used only if neither history nor bootstrap CSV exists.
FOMC_DATES = [
    "2025-12-10", "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09", "2027-01-27",
    "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15",
    "2027-10-27", "2027-11-17", "2028-01-26",
]

CANCELLED_MARKERS = {"cancelled", "canceled"}
NON_DECISION_TYPE = "Non-Decision"
NON_DECISION_MARKERS = (
    "non-decision",
    "non decision",
    "non_decision",
    "strategy",
    "no rate decision",
    "no decision",
    "not anticipated",
)
# Known non-rate-decision (strategy-only) meetings in case a Fed calendar row
# puts its footnote outside the meeting <div>. Override with comma-separated
# YYYY-MM-DD values via NON_DECISION_DATES (or "" to clear).
DEFAULT_NON_DECISION_DATES = {"2027-10-27"}

# Minimum non-cancelled scheduled meetings in a fomccalendars.htm year panel
# before treating that year as authoritative enough to auto-cancel absent future
# Pending + Scheduled/Non-Decision rows. Partial years (e.g. 2028) remain add-only.
MIN_MEETINGS_FOR_FULL_YEAR = int(os.environ.get("FOMC_MIN_MEETINGS_PER_YEAR", "6"))
MAX_PRESS_RELEASES = int(os.environ.get("FOMC_MAX_PRESS_RELEASES", "6"))
EXCLUDE_STRATEGY_FROM_FEDWATCH = (
    os.environ.get("EXCLUDE_STRATEGY_FROM_FEDWATCH", "true").strip().lower()
    in {"1", "true", "yes"}
)

SUM_TOLERANCE = float(os.environ.get("FEDWATCH_SUM_TOLERANCE", "0.5"))
SOURCE_LABEL = "CME FedWatch"
PAUSE_SECONDS = float(os.environ.get("CME_PAUSE_SECONDS", "2"))
REQUEST_TIMEOUT = 60
MAX_RETRIES = 3

CME_TOOL_URL = "https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool"
CME_EXPORT_URL = (
    "https://cmegroup-tools.quikstrike.net/User/Export/FedWatch/MeetingExport.aspx"
    "?MeetingDate={yyyymmdd}"
)
FED_CALENDAR_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
FED_PRESS_BASE = "https://www.federalreserve.gov"

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
    ),
    "Accept": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,"
        "application/vnd.ms-excel,text/csv,text/html,*/*"
    ),
    "Referer": CME_TOOL_URL,
}

DATE_HEADERS = {
    "date", "as_of_date", "report_date", "trade_date", "observation_date", "snapshot_date"
}
RANGE_KEYS = [
    "rate_range", "target_range", "target_rate", "range_bps", "rate_bucket", "fed_funds_rate"
]
MONTH_MAP = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6,
    "july": 7, "jul": 7, "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9, "october": 10, "oct": 10,
    "november": 11, "nov": 11, "december": 12, "dec": 12,
}
CANCELLED_CLEAR_COLS = [
    "Change (bps)",
    "Target Lower (%)",
    "Target Upper (%)",
    "Target Midpoint (%)",
    "Days Since Prior Meeting",
    "Cumulative Move in Cycle (bps)",
    "Months at This Level",
    "Direction Streak",
]
CARRY_FORWARD_COLS = [
    "Target Lower (%)",
    "Target Upper (%)",
    "Target Midpoint (%)",
    "Cycle ID",
    "Cumulative Move in Cycle (bps)",
    "Direction Streak",
    "Era",
]


def ensure_package(import_name: str, package_name: Optional[str] = None) -> None:
    if importlib.util.find_spec(import_name) is None:
        subprocess.check_call(
            [sys.executable, "-m", "pip", "-q", "install", package_name or import_name]
        )


def now_sgt() -> dt.datetime:
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("Asia/Singapore"))
    except Exception:
        return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def now_utc_stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


def parse_flexible_date(raw: str) -> Optional[dt.date]:
    if not raw:
        return None
    s = re.sub(r"\bSept\b", "Sep", str(raw).strip(), flags=re.IGNORECASE)
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _load_known_non_decision_dates() -> Set[dt.date]:
    raw = os.environ.get("NON_DECISION_DATES")
    tokens = (
        DEFAULT_NON_DECISION_DATES
        if raw is None
        else {tok.strip() for tok in raw.split(",") if tok.strip()}
    )
    out: Set[dt.date] = set()
    for tok in tokens:
        parsed = parse_flexible_date(tok)
        if parsed:
            out.add(parsed)
    return out


KNOWN_NON_DECISION_DATES: Set[dt.date] = _load_known_non_decision_dates()


def fmt_display_date(d: dt.date) -> str:
    return d.strftime("%d-%b-%Y")


def calc_months_between(anchor: dt.date, target: dt.date) -> str:
    """Whole calendar months + residual days / 30.4375, rounded to 1 decimal place."""
    if target <= anchor:
        return "0.0"
    months = (target.year - anchor.year) * 12 + (target.month - anchor.month)
    last_day = calendar.monthrange(target.year, target.month)[1]
    stepped = dt.date(target.year, target.month, min(anchor.day, last_day))
    if stepped > target:
        months -= 1
        prev_mo = target.month - 1 if target.month > 1 else 12
        prev_yr = target.year if target.month > 1 else target.year - 1
        prev_last = calendar.monthrange(prev_yr, prev_mo)[1]
        stepped = dt.date(prev_yr, prev_mo, min(anchor.day, prev_last))
    return f"{months + (target - stepped).days / 30.4375:.1f}"


def is_cancelled_row(row: dict) -> bool:
    for col in ("Action", "Cycle Phase", "Announced?", "Decision Type"):
        if (row.get(col) or "").strip().lower() in CANCELLED_MARKERS:
            return True
    return False


def is_non_decision_row(row: dict) -> bool:
    dt_low = (row.get("Decision Type") or "").strip().lower()
    return any(tok in dt_low for tok in NON_DECISION_MARKERS)


def append_corrections(rows: List[Tuple[str, str, str, str, str]]) -> None:
    if not rows:
        return
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    cpath = HISTORY_DIR / CORRECTIONS_FILE
    write_header = not cpath.exists()
    stamp = now_utc_stamp()
    with cpath.open("a", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        if write_header:
            writer.writerow(CORRECTIONS_HEADER)
        for rec in rows:
            writer.writerow(list(rec) + [stamp])


def seed_if_missing(filename: str) -> None:
    hist_path = HISTORY_DIR / filename
    boot_path = BOOTSTRAP_DIR / filename
    if not hist_path.exists() and boot_path.exists():
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        with boot_path.open("r", encoding="utf-8-sig", newline="") as src:
            content = src.read()
        tmp_path = hist_path.with_suffix(hist_path.suffix + ".tmp")
        with tmp_path.open("w", encoding="utf-8", newline="") as dst:
            dst.write(content)
        os.replace(tmp_path, hist_path)


def parse_flexible_datetime(raw: str) -> Optional[dt.datetime]:
    if not raw:
        return None
    s = re.sub(r"\bSept\b", "Sep", str(raw).strip(), flags=re.IGNORECASE)
    for fmt in (
        "%d-%b-%Y %H:%M:%S",
        "%d-%b-%Y %H:%M",
        "%d-%B-%Y %H:%M:%S",
        "%d-%B-%Y %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def normalize_fedwatch_history_dates() -> None:
    """Ensure FedWatch history uses LF/UTF-8 (no BOM), ISO dates, and unique keys.

    Normalizes both Snapshot Date and FOMC Meeting Date to YYYY-MM-DD (handling
    DD-Mon-YYYY including Sept) and deduplicates overlapping normalized keys by
    keeping the latest Retrieved (SGT) timestamp (breaking ties toward ISO
    FOMC Meeting Date, then ISO Snapshot Date) so re-seeding from immutable
    data/bootstrap/FedWatch.csv cannot reintroduce duplicate pairs.
    """
    hist_path = HISTORY_DIR / FEDWATCH_FILE
    if not hist_path.exists():
        return
    raw_bytes = hist_path.read_bytes()
    has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    has_crlf = b"\r\n" in raw_bytes
    with hist_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or FEDWATCH_HEADER
        rows = list(reader)

    iso_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    dates_normalized = 0
    deduped = 0
    changed = has_bom or has_crlf
    dedup_map: Dict[Tuple[str, str, str, str], Tuple[Tuple[dt.datetime, int, int], dict]] = {}
    unparsed_rows: List[dict] = []

    for r in rows:
        raw_snap_cell = r.get("Snapshot Date") or ""
        raw_mtg_cell = r.get("FOMC Meeting Date") or ""
        raw_snap = raw_snap_cell.strip()
        raw_mtg = raw_mtg_cell.strip()
        orig_snap_iso = bool(iso_re.fullmatch(raw_snap))
        orig_mtg_iso = bool(iso_re.fullmatch(raw_mtg))

        parsed_snap = parse_flexible_date(raw_snap)
        parsed_mtg = parse_flexible_date(raw_mtg)

        if parsed_snap:
            snap_iso = parsed_snap.isoformat()
            if raw_snap_cell != snap_iso:
                r["Snapshot Date"] = snap_iso
                dates_normalized += 1
                changed = True
        if parsed_mtg:
            mtg_iso = parsed_mtg.isoformat()
            if raw_mtg_cell != mtg_iso:
                r["FOMC Meeting Date"] = mtg_iso
                dates_normalized += 1
                changed = True

        lo_cell = r.get("Range Lower (bp)") or ""
        hi_cell = r.get("Range Upper (bp)") or ""
        lo = lo_cell.strip()
        hi = hi_cell.strip()
        if lo_cell != lo:
            r["Range Lower (bp)"] = lo
            changed = True
        if hi_cell != hi:
            r["Range Upper (bp)"] = hi
            changed = True

        if not (parsed_snap and parsed_mtg and lo and hi):
            unparsed_rows.append(r)
            continue

        key = (r["Snapshot Date"], r["FOMC Meeting Date"], lo, hi)
        ret_dt = parse_flexible_datetime((r.get("Retrieved (SGT)") or "").strip())
        rank = (
            ret_dt or dt.datetime.min,
            1 if orig_mtg_iso else 0,
            1 if orig_snap_iso else 0,
        )
        if key in dedup_map:
            deduped += 1
            changed = True
            prev_rank, _ = dedup_map[key]
            if rank > prev_rank:
                dedup_map[key] = (rank, r)
        else:
            dedup_map[key] = (rank, r)

    if changed:
        # Match store.merge_keyed() order: Snapshot Date desc, then remaining key cols asc.
        order = sorted(dedup_map, key=lambda k: tuple(k[1:]))
        order.sort(key=lambda k: k[0], reverse=True)
        out_rows = [dedup_map[k][1] for k in order] + unparsed_rows

        tmp_path = hist_path.with_suffix(".csv.tmp")
        with tmp_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, lineterminator="\n")
            writer.writeheader()
            writer.writerows(out_rows)
        os.replace(tmp_path, hist_path)
        print(
            f"FedWatch history normalized ({hist_path}): "
            f"dates_normalized={dates_normalized}, duplicates_removed={deduped}, "
            f"bom_stripped={has_bom}, crlf_normalized={has_crlf}, "
            f"rows={len(rows)}->{len(out_rows)}"
        )


def http_get(session: requests.Session, url: str, referer: Optional[str] = None) -> requests.Response:
    last_err = "Unknown retrieval error"
    hdrs = dict(HTTP_HEADERS)
    if referer:
        hdrs["Referer"] = referer
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.get(url, headers=hdrs, timeout=REQUEST_TIMEOUT, allow_redirects=True)
            if resp.status_code == 200 and len(resp.content) > 100:
                return resp
            last_err = (
                f"HTTP {resp.status_code}; bytes={len(resp.content)}; "
                f"content-type={resp.headers.get('Content-Type', '')}"
            )
            if resp.status_code not in (403, 404, 429) and resp.status_code < 500:
                break
        except requests.RequestException as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        if attempt < MAX_RETRIES:
            time.sleep(min(2 ** (attempt - 1), 8))
    raise RuntimeError(f"Failed to retrieve {url}: {last_err}")


def hnorm(x: object) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(x).strip().lower()).strip("_")


def parse_rate_range(value: object) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None, None, None
    label = str(value).strip()
    if not label or label.lower() in {"nan", "none"}:
        return None, None, None
    cleaned = label.replace(",", "").replace("%", "").replace("bps", "").replace("bp", "").strip()
    m = re.search(r"(-?\d+(?:\.\d+)?)\s*(?:-|–|—|to)\s*(-?\d+(?:\.\d+)?)", cleaned, flags=re.I)
    if not m:
        return label, None, None
    low, high = float(m.group(1)), float(m.group(2))
    if max(abs(low), abs(high)) <= 20:
        return label, round(low * 100), round(high * 100)
    return label, round(low), round(high)


def parse_date_cell(value: object) -> Optional[str]:
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if value is None:
        return None
    text = str(value).strip()
    if not text or re.fullmatch(r"\d+(?:\.0+)?", text):
        return None
    parsed = pd.to_datetime(text, errors="coerce")
    return None if pd.isna(parsed) else parsed.date().isoformat()


def parse_numeric(value: object) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip().replace(",", "")
        if not s or s in {"-", "—", "N/A", "n/a"}:
            return None
        if s.endswith("%"):
            s = s[:-1].strip()
        try:
            return float(s)
        except ValueError:
            return None
    try:
        v = float(value)
        return v if pd.notna(v) else None
    except Exception:
        return None


def probability_percentages(rows: List[dict]) -> List[dict]:
    by_date: Dict[str, List[dict]] = {}
    for row in rows:
        by_date.setdefault(row["snapshot_date"], []).append(row)
    for group in by_date.values():
        vals = [r["probability_raw"] for r in group if r["probability_raw"] is not None]
        total = sum(vals)
        if 0.95 <= total <= 1.05:
            factor = 100.0
        elif 95.0 <= total <= 105.0:
            factor = 1.0
        elif vals and max(vals) <= 1.000001:
            factor = 100.0
        else:
            factor = 1.0
        for r in group:
            r["probability_pct"] = (
                round(r["probability_raw"] * factor, 8) if r["probability_raw"] is not None else None
            )
    return rows


def make_record(
    snap: str,
    meeting_date: str,
    label: str,
    low: Optional[int],
    high: Optional[int],
    value: float,
    retrieved_at: str,
) -> dict:
    return {
        "snapshot_date": snap,
        "meeting_date": meeting_date,
        "target_range_original": label,
        "target_range_lower_bps": low,
        "target_range_upper_bps": high,
        "probability_raw": value,
        "retrieved_at_sg": retrieved_at,
    }


def table_to_observations(df: pd.DataFrame, meeting_date: str, retrieved_at: str) -> List[dict]:
    if df is None or df.empty:
        return []
    headers = [hnorm(c) for c in df.columns]
    date_idx = next((i for i, h in enumerate(headers) if h in DATE_HEADERS), None)
    range_idx = next((i for i, h in enumerate(headers) if any(k in h for k in RANGE_KEYS)), None)
    prob_idx = next((i for i, h in enumerate(headers) if "prob" in h or "likelihood" in h), None)

    recs: List[dict] = []
    if date_idx is not None and range_idx is not None and prob_idx is not None:
        for _, row in df.iterrows():
            snap = parse_date_cell(row.iloc[date_idx])
            label, low, high = parse_rate_range(row.iloc[range_idx])
            value = parse_numeric(row.iloc[prob_idx])
            if snap and label and value is not None:
                recs.append(make_record(snap, meeting_date, label, low, high, value, retrieved_at))
        if recs:
            return probability_percentages(recs)

    if date_idx is not None:
        cols = []
        for i, h in enumerate(df.columns):
            if i == date_idx:
                continue
            label, low, high = parse_rate_range(h)
            if label and low is not None:
                cols.append((i, label, low, high))
        if len(cols) >= 2:
            for _, row in df.iterrows():
                snap = parse_date_cell(row.iloc[date_idx])
                if not snap:
                    continue
                for i, label, low, high in cols:
                    value = parse_numeric(row.iloc[i])
                    if value is not None:
                        recs.append(make_record(snap, meeting_date, label, low, high, value, retrieved_at))
            if recs:
                return probability_percentages(recs)

    raw = df.copy()
    raw.columns = range(raw.shape[1])
    for hr in range(min(25, len(raw))):
        vals = [raw.iat[hr, c] for c in range(raw.shape[1])]
        dpos = [i for i, v in enumerate(vals) if hnorm(v) in DATE_HEADERS]
        cols = [(i,) + parse_rate_range(v) for i, v in enumerate(vals)]
        cols = [c for c in cols if c[1] and c[2] is not None]
        if dpos and len(cols) >= 2:
            for r in range(hr + 1, len(raw)):
                snap = parse_date_cell(raw.iat[r, dpos[0]])
                if not snap:
                    continue
                for i, label, low, high in cols:
                    value = parse_numeric(raw.iat[r, i])
                    if value is not None:
                        recs.append(make_record(snap, meeting_date, label, low, high, value, retrieved_at))
            if recs:
                return probability_percentages(recs)

    raise RuntimeError(f"Unsupported CME export layout; columns={list(df.columns)}")


def parse_export_payload(raw: bytes, meeting_date: str, retrieved_at: str) -> List[dict]:
    frames: List[Tuple[str, pd.DataFrame]] = []
    if raw[:4] == b"PK\x03\x04":
        ensure_package("openpyxl")
        wb = pd.ExcelFile(io.BytesIO(raw), engine="openpyxl")
        for sh in wb.sheet_names:
            frames.append((sh, wb.parse(sh, dtype=object)))
            frames.append((sh, wb.parse(sh, header=None, dtype=object)))
    elif raw[:8] == bytes.fromhex("D0CF11E0A1B11AE1"):
        ensure_package("xlrd")
        wb = pd.ExcelFile(io.BytesIO(raw), engine="xlrd")
        for sh in wb.sheet_names:
            frames.append((sh, wb.parse(sh, dtype=object)))
            frames.append((sh, wb.parse(sh, header=None, dtype=object)))

    text = raw.decode("utf-8-sig", errors="replace")
    if "<table" in text.lower():
        ensure_package("lxml")
        for idx, tbl in enumerate(pd.read_html(io.StringIO(text))):
            frames.append((f"HTML_{idx + 1}", tbl))
    if "," in text[:4096] and not text.lstrip().startswith("<"):
        frames.append(("CSV", pd.read_csv(io.StringIO(text), dtype=object)))

    errors: List[str] = []
    for _, df in frames:
        try:
            recs = table_to_observations(df, meeting_date, retrieved_at)
            if recs:
                return recs
        except RuntimeError as exc:
            errors.append(str(exc)[:180])
    raise RuntimeError(f"Unrecognised export for {meeting_date}: {errors}")


class FomcCalendarHTMLParser(HTMLParser):
    """Structured stdlib parser for Federal Reserve fomccalendars.htm year panels."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.panel_depth: Optional[int] = None
        self.heading_depth: Optional[int] = None
        self.heading_parts: List[str] = []
        self.current_year: Optional[int] = None

        self.row_depth: Optional[int] = None
        self.row_parts: List[str] = []
        self.cell_kind: Optional[str] = None
        self.cell_depth: Optional[int] = None
        self.month_parts: List[str] = []
        self.date_parts: List[str] = []

        self.rows: List[dict] = []
        self.panel_years: List[int] = []

    def _finish_row(self) -> None:
        if self.current_year is not None:
            m_txt = re.sub(r"\s+", " ", "".join(self.month_parts)).strip()
            d_txt = re.sub(r"\s+", " ", "".join(self.date_parts)).strip()
            r_txt = re.sub(r"\s+", " ", "".join(self.row_parts)).strip()
            if m_txt and d_txt:
                self.rows.append({
                    "panel_year": self.current_year,
                    "month_text": m_txt,
                    "date_text": d_txt,
                    "row_text": r_txt,
                })
        self.row_depth = None
        self.row_parts = []
        self.cell_kind = None
        self.cell_depth = None
        self.month_parts = []
        self.date_parts = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())
        if tag in ("div", "section"):
            self.depth += 1
            if "panel" in classes and self.panel_depth is None:
                self.panel_depth = self.depth
                self.current_year = None
            if self.panel_depth is not None and "panel-heading" in classes and self.heading_depth is None:
                self.heading_depth = self.depth
                self.heading_parts = []
            if self.panel_depth is not None and "fomc-meeting" in classes and self.row_depth is None:
                self.row_depth = self.depth
                self.row_parts = []
                self.month_parts = []
                self.date_parts = []
            if self.row_depth is not None and self.cell_depth is None:
                if "fomc-meeting__month" in classes:
                    self.cell_kind = "month"
                    self.cell_depth = self.depth
                elif "fomc-meeting__date" in classes:
                    self.cell_kind = "date"
                    self.cell_depth = self.depth

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("div", "section"):
            if self.cell_depth is not None and self.depth == self.cell_depth:
                self.cell_kind = None
                self.cell_depth = None
            if self.row_depth is not None and self.depth == self.row_depth:
                self._finish_row()
            if self.heading_depth is not None and self.depth == self.heading_depth:
                htxt = re.sub(r"\s+", " ", "".join(self.heading_parts)).strip()
                m = re.search(r"\b(19\d{2}|20\d{2})\s+FOMC\s+Meetings?\b", htxt, flags=re.IGNORECASE)
                if m:
                    yr = int(m.group(1))
                    self.current_year = yr
                    if yr not in self.panel_years:
                        self.panel_years.append(yr)
                self.heading_depth = None
                self.heading_parts = []
            if self.panel_depth is not None and self.depth == self.panel_depth:
                if self.row_depth is not None:
                    self._finish_row()
                self.panel_depth = None
                self.current_year = None
            self.depth = max(0, self.depth - 1)

    def handle_data(self, data: str) -> None:
        if self.heading_depth is not None:
            self.heading_parts.append(data)
        if self.row_depth is not None:
            self.row_parts.append(data)
            if self.cell_kind == "month":
                self.month_parts.append(data)
            elif self.cell_kind == "date":
                self.date_parts.append(data)


def resolve_meeting_row_date(panel_year: int, month_text: str, date_text: str) -> Optional[dt.date]:
    """Resolve announcement (final meeting) date from a Fed panel row."""
    month_alt = "|".join(sorted(MONTH_MAP.keys(), key=len, reverse=True))
    m_full = re.search(
        rf"\b({month_alt})\.?\s+\d{{1,2}}\s*[-–—]\s*({month_alt})\.?\s+(\d{{1,2}})\b",
        date_text,
        flags=re.IGNORECASE,
    )
    if m_full:
        m1 = MONTH_MAP[m_full.group(1).lower()]
        m2 = MONTH_MAP[m_full.group(2).lower()]
        d2 = int(m_full.group(3))
        end_yr = panel_year + 1 if m2 < m1 else panel_year
        try:
            return dt.date(end_yr, m2, d2)
        except ValueError:
            return None

    month_parts = [p.strip(" .").lower() for p in re.split(r"[/\-–—]", month_text) if p.strip()]
    months = [MONTH_MAP[p] for p in month_parts if p in MONTH_MAP]
    if not months:
        return None
    m_nums = re.search(r"(\d{1,2})(?:\s*[-–—]\s*(\d{1,2}))?", date_text)
    if not m_nums:
        return None
    d1 = int(m_nums.group(1))
    d2 = int(m_nums.group(2)) if m_nums.group(2) else d1

    if len(months) >= 2:
        start_mo, end_mo = months[0], months[-1]
        if d2 < d1:
            end_yr = panel_year + 1 if end_mo < start_mo else panel_year
            target_mo = end_mo
        else:
            end_yr = panel_year
            target_mo = start_mo
    else:
        target_mo = months[0]
        end_yr = panel_year
    try:
        return dt.date(end_yr, target_mo, d2)
    except ValueError:
        return None


def parse_fomc_calendar_panels(html_text: str) -> Tuple[Dict[dt.date, dict], Dict[int, int]]:
    """Return (meetings_by_date, meeting_count_by_year) from fomccalendars.htm panels."""
    parser = FomcCalendarHTMLParser()
    parser.feed(html_text)

    meetings: Dict[dt.date, dict] = {}
    counts_by_year: Dict[int, int] = {yr: 0 for yr in parser.panel_years}

    for row in parser.rows:
        d = resolve_meeting_row_date(row["panel_year"], row["month_text"], row["date_text"])
        if not d:
            continue
        txt_low = f"{row['date_text']} {row['row_text']}".lower()
        cancelled = ("cancelled" in txt_low) or ("canceled" in txt_low)
        tentative = "tentative" in txt_low
        strategy = any(tok in txt_low for tok in NON_DECISION_MARKERS)
        unscheduled = ("unscheduled" in txt_low) or ("notation vote" in txt_low)
        meetings[d] = {
            "source": FED_CALENDAR_URL,
            "panel_year": row["panel_year"],
            "cancelled": cancelled,
            "tentative": tentative,
            "strategy": strategy,
            "unscheduled": unscheduled,
            "raw_label": f"{row['month_text']} {row['date_text']}".strip(),
        }
        if not cancelled and not unscheduled:
            counts_by_year[d.year] = counts_by_year.get(d.year, 0) + 1

    return meetings, counts_by_year


def parse_press_release_candidates(session: requests.Session, calendar_html: str) -> Dict[dt.date, dict]:
    """Check newest schedule-related monetary*.htm press releases for newly added dates only."""
    matches = re.findall(r'href="([^"]*monetary(\d{8})[a-z]*\.htm)"', calendar_html, flags=re.IGNORECASE)
    ranked = sorted(set(matches), key=lambda item: (item[1], item[0]), reverse=True)

    month_alt = "|".join(sorted(MONTH_MAP.keys(), key=len, reverse=True))
    date_pat = re.compile(
        rf"\b({month_alt})\.?\s+(\d{{1,2}})(?:\s*[-–—]\s*(?:({month_alt})\.?\s+)?(\d{{1,2}}))?,?\s+(\d{{4}})\b",
        flags=re.IGNORECASE,
    )
    schedule_keywords = (
        "schedule of meetings",
        "meeting schedule",
        "tentative meeting",
        "revises its 20",
        "fomc meeting schedule",
    )
    ignore_line_tokens = (
        "last update",
        "for release at",
        "minutes",
        "press release",
        "effective ",
    )
    drop_context_tokens = (
        "cancelled",
        "canceled",
        "previously scheduled",
        "originally scheduled",
        "replaces ",
        "replaced ",
        "removed",
        "dropped",
        "rescheduled from",
    )

    found: Dict[dt.date, dict] = {}
    checked = 0
    for lnk, _ymd in ranked:
        if checked >= MAX_PRESS_RELEASES:
            break
        url = lnk if lnk.startswith("http") else f"{FED_PRESS_BASE}{lnk if lnk.startswith('/') else '/' + lnk}"
        try:
            pr_html = http_get(session, url).text
        except Exception as exc:
            print(f"WARN: Skipping press release {url}: {exc}")
            continue
        checked += 1

        plain_all = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", pr_html))
        if not any(kw in plain_all.lower() for kw in schedule_keywords):
            continue

        blocks = re.findall(r"<(li|p)\b[^>]*>(.*?)</\1>", pr_html, flags=re.IGNORECASE | re.DOTALL)
        for tag_name, blk in blocks:
            tag_low = tag_name.lower()
            txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", blk)).strip()
            low = txt.lower()
            if not txt or any(tok in low for tok in ignore_line_tokens):
                continue
            if any(tok in low for tok in drop_context_tokens):
                continue
            date_matches = list(date_pat.finditer(txt))
            if (
                tag_low == "p"
                and "meeting" not in low
                and "schedule" not in low
                and "tentative" not in low
                and len(date_matches) < 2
            ):
                continue
            for idx, m in enumerate(date_matches):
                m1_name, d1_s, m2_name, d2_s, yr_s = m.groups()
                m1 = MONTH_MAP.get(m1_name.lower())
                m2 = MONTH_MAP.get(m2_name.lower()) if m2_name else m1
                if not m1 or not m2:
                    continue
                day_num = int(d2_s) if d2_s else int(d1_s)
                yr_num = int(yr_s)
                try:
                    cand = dt.date(yr_num, m2, day_num)
                except ValueError:
                    continue
                if len(date_matches) == 1:
                    ctx_low = low
                else:
                    left_raw = (
                        txt[date_matches[idx - 1].end():m.start()]
                        if idx > 0
                        else txt[max(0, m.start() - 40):m.start()]
                    )
                    if idx > 0:
                        # Strip a parenthetical note belonging to the preceding date.
                        left_raw = re.sub(r"^\s*\([^)]*\)", "", left_raw)
                    right_raw = (
                        txt[m.end():date_matches[idx + 1].start()]
                        if idx + 1 < len(date_matches)
                        else txt[m.end():min(len(txt), m.end() + 80)]
                    )
                    right_raw = re.split(r"[;.]|\band\b", right_raw, maxsplit=1)[0]
                    ctx_low = f"{left_raw} {txt[m.start():m.end()]} {right_raw}".lower()
                is_strat = any(tok in ctx_low for tok in NON_DECISION_MARKERS)
                if cand not in found:
                    found[cand] = {
                        "source": url,
                        "panel_year": yr_num,
                        "cancelled": False,
                        "tentative": "tentative" in ctx_low,
                        "strategy": is_strat,
                        "unscheduled": False,
                        "raw_label": txt[:120],
                    }
                elif is_strat and not found[cand]["strategy"]:
                    found[cand]["strategy"] = True
    return found


def load_fomc_dates() -> List[dt.date]:
    """Load active (non-cancelled, and optionally decision-only) FOMC meeting dates.

    When data/history/FOMC_Dates_Decisions.csv exists, treat it as authoritative
    so cancelled rows are never resurrected from bootstrap CSV or FOMC_DATES.
    """
    hist_path = HISTORY_DIR / FOMC_FILE
    boot_path = BOOTSTRAP_DIR / FOMC_FILE
    source_path: Optional[Path] = None
    if hist_path.exists():
        source_path = hist_path
    elif boot_path.exists():
        source_path = boot_path

    if source_path is None:
        fallback = {pd.Timestamp(d).date() for d in FOMC_DATES}
        if EXCLUDE_STRATEGY_FROM_FEDWATCH:
            skipped = sorted(d for d in fallback if d in KNOWN_NON_DECISION_DATES)
            if skipped:
                print(
                    "INFO: Excluded non-decision meeting(s) from fallback FedWatch schedule: "
                    + ", ".join(fmt_display_date(d) for d in skipped)
                )
            fallback -= KNOWN_NON_DECISION_DATES
        return sorted(fallback)

    dates: Set[dt.date] = set()
    skipped_non_decision: Set[dt.date] = set()
    with source_path.open("r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            parsed = parse_flexible_date(row.get("Announcement Date", ""))
            if not parsed:
                continue
            if is_cancelled_row(row):
                continue
            if EXCLUDE_STRATEGY_FROM_FEDWATCH and (
                is_non_decision_row(row) or parsed in KNOWN_NON_DECISION_DATES
            ):
                skipped_non_decision.add(parsed)
                continue
            dates.add(parsed)

    if skipped_non_decision:
        print(
            f"INFO: Excluded {len(skipped_non_decision)} non-decision meeting(s) from FedWatch schedule: "
            + ", ".join(fmt_display_date(d) for d in sorted(skipped_non_decision))
        )
    return sorted(dates)


def next_two_strictly_after(snap: dt.date, fomc_sorted: List[dt.date]) -> Optional[Tuple[dt.date, dt.date]]:
    later = [m for m in fomc_sorted if m > snap]
    if len(later) < 2:
        return None
    return later[0], later[1]


def _find_reference_rows(by_date: Dict[dt.date, dict]) -> Tuple[dict, Optional[dt.date]]:
    """Return (latest_decided_row, last_rate_change_date) from non-cancelled history."""
    active_desc = [
        (d, by_date[d])
        for d in sorted(by_date, reverse=True)
        if not is_cancelled_row(by_date[d])
    ]
    latest_decided = next(
        (
            r for _, r in active_desc
            if (r.get("Action") or "").strip().lower() != "pending" and r.get("Target Lower (%)")
        ),
        None,
    )
    if latest_decided is None:
        latest_decided = next((r for _, r in active_desc if r.get("Target Lower (%)")), {})

    last_change_dt: Optional[dt.date] = None
    for d, r in active_desc:
        act = (r.get("Action") or "").strip().lower()
        if act == "pending":
            continue
        chg_raw = (r.get("Change (bps)") or "").replace("+", "").strip()
        try:
            chg_nonzero = chg_raw != "" and float(chg_raw) != 0.0
        except ValueError:
            chg_nonzero = False
        if act in {"hike", "cut"} or chg_nonzero:
            last_change_dt = d
            break

    return latest_decided, last_change_dt


def _mark_row_cancelled(
    row: dict,
    cand_label: str,
    audit_entries: List[Tuple[str, str, str, str, str]],
) -> None:
    """Mark a future Pending + Scheduled/Non-Decision row Cancelled in place and clear metrics."""
    updates = {
        "Action": "Cancelled",
        "Cycle Phase": "Cancelled",
        "Announced?": "Cancelled",
    }
    for col in CANCELLED_CLEAR_COLS:
        updates[col] = ""
    for col, new_val in updates.items():
        old_val = row.get(col, "")
        if old_val != new_val:
            audit_entries.append((FOMC_FILE, cand_label, col, old_val, new_val))
            row[col] = new_val


def _serialize_fomc(by_date: Dict[dt.date, dict]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=FOMC_HEADER, lineterminator="\n")
    writer.writeheader()
    for d in sorted(by_date, reverse=True):
        row = dict(by_date[d])
        row["Announcement Date"] = fmt_display_date(d)
        writer.writerow({c: row.get(c, "") for c in FOMC_HEADER})
    return buf.getvalue()


def sync_fomc_dates(session: requests.Session, dry_run: bool = False) -> None:
    hist_path = HISTORY_DIR / FOMC_FILE
    boot_path = BOOTSTRAP_DIR / FOMC_FILE

    if not dry_run:
        seed_if_missing(FOMC_FILE)
        source_path = hist_path
    else:
        source_path = hist_path if hist_path.exists() else boot_path

    existing_rows: List[dict] = []
    existing_norm_text: Optional[str] = None
    if source_path.exists():
        raw_text = source_path.read_text(encoding="utf-8-sig")
        existing_norm_text = raw_text.replace("\r\n", "\n")
        existing_rows = list(csv.DictReader(io.StringIO(raw_text)))

    by_date: Dict[dt.date, dict] = {}
    for idx, r in enumerate(existing_rows, start=2):
        raw_dt = (r.get("Announcement Date") or "").strip()
        if not raw_dt:
            continue
        d = parse_flexible_date(raw_dt)
        if not d:
            raise RuntimeError(
                f"{source_path} line {idx}: unparseable Announcement Date {raw_dt!r}; "
                "aborting to avoid dropping history."
            )
        if d in by_date:
            print(f"WARN: Duplicate Announcement Date {fmt_display_date(d)} in {source_path}; keeping last row.")
        by_date[d] = {col: (r.get(col) or "").strip() for col in FOMC_HEADER}

    html_text = http_get(session, FED_CALENDAR_URL).text
    panel_meetings, counts_by_year = parse_fomc_calendar_panels(html_text)
    if not panel_meetings:
        raise RuntimeError(
            f"Parsed 0 structured FOMC meeting rows from {FED_CALENDAR_URL}; "
            "refusing to reconcile calendar."
        )

    pr_meetings = parse_press_release_candidates(session, html_text)
    add_candidates: Dict[dt.date, dict] = dict(pr_meetings)
    add_candidates.update(panel_meetings)

    authoritative_years = {
        yr for yr, cnt in counts_by_year.items() if cnt >= MIN_MEETINGS_FOR_FULL_YEAR
    }
    print(
        f"Fed calendar parsed: {len(panel_meetings)} panel rows across "
        f"{sorted(counts_by_year.items())} | authoritative years (>={MIN_MEETINGS_FOR_FULL_YEAR} mtgs): "
        f"{sorted(authoritative_years)} | press release candidates: {len(pr_meetings)}"
    )

    today = now_sgt().date()
    latest_row, last_change_dt = _find_reference_rows(by_date)

    audit_entries: List[Tuple[str, str, str, str, str]] = []
    added_set: Set[dt.date] = set()
    added_dates: List[str] = []
    retyped_dates: List[str] = []
    cancelled_dates: List[str] = []
    reinstated_dates: List[str] = []
    strategy_notes: List[str] = []

    # 1. Process newly discovered, explicitly cancelled, reinstated, or non-decision future dates.
    for cand in sorted(add_candidates):
        if cand <= today:
            continue
        meta = add_candidates[cand]
        cand_label = fmt_display_date(cand)
        is_non_decision = bool(
            meta.get("strategy")
            or pr_meetings.get(cand, {}).get("strategy")
            or (cand in KNOWN_NON_DECISION_DATES)
        )

        if is_non_decision:
            source_note = meta["source"]
            if not meta.get("strategy") and cand in KNOWN_NON_DECISION_DATES:
                source_note = "DEFAULT_NON_DECISION_DATES/NON_DECISION_DATES"
            strategy_notes.append(f"{cand_label} ({source_note})")

        if cand not in by_date:
            if meta.get("cancelled"):
                continue
            announced_val = "Not announced" if meta.get("tentative") else "Announced"
            decision_type_val = NON_DECISION_TYPE if is_non_decision else "Scheduled"
            months_val = calc_months_between(last_change_dt, cand) if last_change_dt else ""
            by_date[cand] = {
                "Announcement Date": cand_label,
                "Decision Type": decision_type_val,
                "Action": "Pending",
                "Change (bps)": "",
                "Target Lower (%)": latest_row.get("Target Lower (%)", ""),
                "Target Upper (%)": latest_row.get("Target Upper (%)", ""),
                "Target Midpoint (%)": latest_row.get("Target Midpoint (%)", ""),
                "Cycle ID": latest_row.get("Cycle ID", ""),
                "Cycle Phase": "Pending",
                "Days Since Prior Meeting": "",
                "Cumulative Move in Cycle (bps)": latest_row.get("Cumulative Move in Cycle (bps)", ""),
                "Months at This Level": months_val,
                "Direction Streak": latest_row.get("Direction Streak", ""),
                "Era": latest_row.get("Era", "Target range"),
                "Announced?": announced_val,
            }
            audit_entries.append(
                (FOMC_FILE, cand_label, "Row", "", f"Added ({decision_type_val}; {announced_val}; {meta['source']})")
            )
            added_set.add(cand)
            added_dates.append(cand_label)
            continue

        row = by_date[cand]
        act_low = (row.get("Action") or "").strip().lower()
        dt_low = (row.get("Decision Type") or "").strip().lower()

        if meta.get("cancelled") and act_low == "pending" and dt_low in {"scheduled", "non-decision"}:
            _mark_row_cancelled(row, cand_label, audit_entries)
            cancelled_dates.append(cand_label)
        elif (
            not meta.get("cancelled")
            and is_cancelled_row(row)
            and meta.get("source") == FED_CALENDAR_URL
        ):
            announced_val = "Not announced" if meta.get("tentative") else "Announced"
            months_val = calc_months_between(last_change_dt, cand) if last_change_dt else ""
            restore = {
                "Action": "Pending",
                "Cycle Phase": "Pending",
                "Announced?": announced_val,
                "Months at This Level": months_val,
            }
            if is_non_decision:
                restore["Decision Type"] = NON_DECISION_TYPE
            for col in CARRY_FORWARD_COLS:
                default_val = "Target range" if col == "Era" else ""
                restore[col] = latest_row.get(col, default_val)
            for col, new_val in restore.items():
                old_val = row.get(col, "")
                if old_val != new_val:
                    audit_entries.append((FOMC_FILE, cand_label, col, old_val, new_val))
                    row[col] = new_val
            reinstated_dates.append(cand_label)
        elif (
            is_non_decision
            and not meta.get("cancelled")
            and not is_cancelled_row(row)
            and act_low == "pending"
            and dt_low in {"", "scheduled"}
        ):
            old_dt = row.get("Decision Type", "")
            if old_dt != NON_DECISION_TYPE:
                audit_entries.append((FOMC_FILE, cand_label, "Decision Type", old_dt, NON_DECISION_TYPE))
                row["Decision Type"] = NON_DECISION_TYPE
                retyped_dates.append(cand_label)

    # 2. Mark stale future Pending + Scheduled/Non-Decision rows absent from authoritative year panels.
    for d in sorted(by_date):
        if d <= today or d.year not in authoritative_years:
            continue
        row = by_date[d]
        act_low = (row.get("Action") or "").strip().lower()
        dt_low = (row.get("Decision Type") or "").strip().lower()
        if act_low == "pending" and dt_low in {"scheduled", "non-decision"} and d not in panel_meetings:
            cand_label = fmt_display_date(d)
            _mark_row_cancelled(row, cand_label, audit_entries)
            cancelled_dates.append(cand_label)

    # 3. Recompute Days Since Prior Meeting on active future Pending rows if schedule changed.
    if added_dates or cancelled_dates or reinstated_dates:
        prev_active: Optional[dt.date] = None
        for d in sorted(by_date):
            row = by_date[d]
            if is_cancelled_row(row):
                continue
            act_low = (row.get("Action") or "").strip().lower()
            dt_low = (row.get("Decision Type") or "").strip().lower()
            if (
                d > today
                and act_low == "pending"
                and dt_low in {"scheduled", "non-decision"}
                and prev_active is not None
            ):
                expected_days = str((d - prev_active).days)
                old_days = row.get("Days Since Prior Meeting", "")
                if old_days != expected_days:
                    row["Days Since Prior Meeting"] = expected_days
                    if d not in added_set:
                        audit_entries.append(
                            (FOMC_FILE, fmt_display_date(d), "Days Since Prior Meeting", old_days, expected_days)
                        )
            prev_active = d

    if strategy_notes:
        print(
            "INFO: Non-decision/strategy meeting(s) detected "
            f"(Decision Type='{NON_DECISION_TYPE}', Action remains 'Pending', "
            f"EXCLUDE_STRATEGY_FROM_FEDWATCH={EXCLUDE_STRATEGY_FROM_FEDWATCH}): "
            + ", ".join(strategy_notes)
        )

    print(
        f"FOMC reconciliation summary: added={len(added_dates)} {added_dates} | "
        f"non_decision_updated={len(retyped_dates)} {retyped_dates} | "
        f"cancelled={len(cancelled_dates)} {cancelled_dates} | "
        f"reinstated={len(reinstated_dates)} {reinstated_dates} | "
        f"audit_entries={len(audit_entries)}"
    )

    new_text = _serialize_fomc(by_date)
    changed = (existing_norm_text is None) or (existing_norm_text != new_text)

    if dry_run:
        print(f"DRY RUN: FOMC CSV would change={changed}; rows={len(by_date)}. No files written.")
        for entry in audit_entries:
            print("  DRY RUN AUDIT:", entry)
        return

    if changed:
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        tmp_path = hist_path.with_suffix(".csv.tmp")
        with tmp_path.open("w", encoding="utf-8", newline="") as f:
            f.write(new_text)
        os.replace(tmp_path, hist_path)
        print(f"FOMC file updated atomically: {len(by_date)} rows in {hist_path}")
    else:
        print(f"FOMC file unchanged (zero diff): {len(by_date)} rows in {hist_path}")

    if audit_entries:
        append_corrections(audit_entries)
        print(f"Appended {len(audit_entries)} audit row(s) to {HISTORY_DIR / CORRECTIONS_FILE}")


def sync_fedwatch(session: requests.Session, dry_run: bool = False) -> None:
    if not dry_run:
        seed_if_missing(FEDWATCH_FILE)
        normalize_fedwatch_history_dates()

    fomc_sorted = load_fomc_dates()
    today_sgt = now_sgt().date()
    retrieved_stamp = now_sgt().strftime("%d-%b-%Y %H:%M")

    # Query next 2 active decision meetings strictly after yesterday/today.
    anchor = today_sgt - dt.timedelta(days=1)
    pair_anchor = next_two_strictly_after(anchor, fomc_sorted) or next_two_strictly_after(today_sgt, fomc_sorted)
    if not pair_anchor:
        raise RuntimeError("FOMC calendar does not contain 2 active future meetings to query.")

    candidate_meetings = sorted(
        {m for m in fomc_sorted if pair_anchor[0] <= m <= pair_anchor[1]}
    )
    print("Querying CME FedWatch meetings:", ", ".join(m.isoformat() for m in candidate_meetings))

    frames: List[pd.DataFrame] = []
    for m in candidate_meetings:
        url = CME_EXPORT_URL.format(yyyymmdd=m.strftime("%Y%m%d"))
        try:
            resp = http_get(session, url, referer=CME_TOOL_URL)
            recs = parse_export_payload(resp.content, m.isoformat(), retrieved_stamp)
            frames.append(pd.DataFrame(recs))
            print(f"  Fetched {m}: {len(recs)} observation rows")
        except Exception as exc:
            print(f"  WARN: Failed meeting {m}: {exc}")
        time.sleep(PAUSE_SECONDS)

    if not frames:
        print("No new CME FedWatch frames fetched; existing history preserved.")
        return

    raw = pd.concat(frames, ignore_index=True)
    raw["snap_dt"] = pd.to_datetime(raw["snapshot_date"]).dt.date
    raw["meet_dt"] = pd.to_datetime(raw["meeting_date"]).dt.date
    raw["prob"] = pd.to_numeric(raw["probability_pct"], errors="coerce")

    new_keyed_rows: Dict[Tuple[str, str, str, str], dict] = {}
    for snap_d, g_snap in raw.groupby("snap_dt"):
        pair = next_two_strictly_after(snap_d, fomc_sorted)
        if not pair:
            continue
        for m in pair:
            sub = g_snap[g_snap["meet_dt"] == m].copy()
            if sub.empty or sub["prob"].isna().any():
                continue
            total_pct = float(sub["prob"].sum())
            if abs(total_pct - 100.0) > SUM_TOLERANCE:
                continue
            sub = sub[sub["prob"] > 0].sort_values("target_range_lower_bps")
            cum = 0.0
            for _, r in sub.iterrows():
                lo = str(int(r["target_range_lower_bps"]))
                hi = str(int(r["target_range_upper_bps"]))
                prob_val = round(float(r["prob"]), 6)
                cum += prob_val
                snap_iso = snap_d.isoformat()
                meet_iso = m.isoformat()
                new_keyed_rows[(snap_iso, meet_iso, lo, hi)] = {
                    "Probability (%)": f"{prob_val:.1f}" if round(prob_val * 10, 6) % 1 == 0 else str(prob_val),
                    "Source": SOURCE_LABEL,
                    "Retrieved (SGT)": retrieved_stamp,
                    "Cum % in Group": f"{cum:.1f}",
                    "Group Check": "OK" if abs(cum - 100.0) <= 0.25 else "",
                }

    if dry_run:
        dates = sorted({k[0] for k in new_keyed_rows})
        rng = f"{dates[0]}..{dates[-1]}" if dates else "none"
        print(f"DRY RUN: FedWatch prepared {len(new_keyed_rows)} row(s) across {rng}. No files written.")
        return

    summary = store.merge_keyed(
        str(HISTORY_DIR),
        FEDWATCH_FILE,
        FEDWATCH_HEADER,
        FEDWATCH_KEY_COLS,
        new_keyed_rows,
        CORRECTIONS_FILE,
    )
    print(
        f"FedWatch merged ({FEDWATCH_FILE}): total={summary['total']}, "
        f"added={summary['added']}, filled={summary['filled']}, "
        f"corrected={summary['corrected']}, changed={summary['changed']}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync FOMC decisions and FedWatch probabilities.")
    parser.add_argument(
        "--mode",
        choices=["all", "fomc", "fedwatch"],
        default=os.environ.get("FETCH_MODE", "all").lower(),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=os.environ.get("DRY_RUN", "false").strip().lower() in {"1", "true", "yes"},
        help="Preview changes without modifying history or corrections CSVs.",
    )
    args = parser.parse_args()

    session = requests.Session()
    if args.mode in ("all", "fomc"):
        sync_fomc_dates(session, dry_run=args.dry_run)
    if args.mode in ("all", "fedwatch"):
        sync_fedwatch(session, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
