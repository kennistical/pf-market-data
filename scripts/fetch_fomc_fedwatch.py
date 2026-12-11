#!/usr/bin/env python3
"""Fetch FOMC meeting dates/decisions and CME FedWatch next-2-meeting probabilities.

Designed for GitHub Actions (no Colab or clipboard UI required).
Seeds data/history/<file> from data/bootstrap/<file> on first run and merges
via scripts/store.py without losing stored history.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import importlib.util
import io
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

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

FOMC_DATES = [
    "2025-12-10", "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17",
    "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09", "2027-01-27",
    "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15",
    "2027-10-27", "2027-11-17", "2028-01-26",
]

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
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}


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


def fmt_display_date(d: dt.date) -> str:
    return d.strftime("%d-%b-%Y")


def seed_if_missing(filename: str) -> None:
    hist_path = HISTORY_DIR / filename
    boot_path = BOOTSTRAP_DIR / filename
    if not hist_path.exists() and boot_path.exists():
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        with boot_path.open("r", encoding="utf-8-sig", newline="") as src:
            content = src.read()
        with hist_path.open("w", encoding="utf-8", newline="") as dst:
            dst.write(content)


def normalize_fedwatch_history_dates() -> None:
    """Ensure existing FedWatch history uses ISO YYYY-MM-DD in Snapshot Date for store.py."""
    hist_path = HISTORY_DIR / FEDWATCH_FILE
    if not hist_path.exists():
        return
    with hist_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or FEDWATCH_HEADER
        rows = list(reader)

    changed = False
    for r in rows:
        raw_snap = (r.get("Snapshot Date") or "").strip()
        parsed_snap = parse_flexible_date(raw_snap)
        if parsed_snap and raw_snap != parsed_snap.isoformat():
            r["Snapshot Date"] = parsed_snap.isoformat()
            changed = True

    if changed:
        tmp_path = hist_path.with_suffix(".csv.tmp")
        with tmp_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        os.replace(tmp_path, hist_path)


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


def load_fomc_dates() -> List[dt.date]:
    dates: set[dt.date] = {pd.Timestamp(d).date() for d in FOMC_DATES}
    for path in (HISTORY_DIR / FOMC_FILE, BOOTSTRAP_DIR / FOMC_FILE):
        if path.exists():
            with path.open("r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    parsed = parse_flexible_date(row.get("Announcement Date", ""))
                    if parsed:
                        dates.add(parsed)
    return sorted(dates)


def next_two_strictly_after(snap: dt.date, fomc_sorted: List[dt.date]) -> Optional[Tuple[dt.date, dt.date]]:
    later = [m for m in fomc_sorted if m > snap]
    if len(later) < 2:
        return None
    return later[0], later[1]


def sync_fomc_dates(session: requests.Session) -> None:
    seed_if_missing(FOMC_FILE)
    fomc_path = HISTORY_DIR / FOMC_FILE
    existing_rows: List[dict] = []
    if fomc_path.exists():
        with fomc_path.open("r", encoding="utf-8-sig", newline="") as f:
            existing_rows = list(csv.DictReader(f))

    by_date: Dict[dt.date, dict] = {}
    for r in existing_rows:
        d = parse_flexible_date(r.get("Announcement Date", ""))
        if d:
            by_date[d] = {col: (r.get(col) or "").strip() for col in FOMC_HEADER}

    try:
        html = http_get(session, FED_CALENDAR_URL).text
        links = re.findall(r'href="([^"]*monetary\d+[a-z]*\.htm)"', html, flags=re.IGNORECASE)
        pages = [html]
        for lnk in sorted(set(links))[:4]:
            url = lnk if lnk.startswith("http") else f"{FED_PRESS_BASE}{lnk if lnk.startswith('/') else '/' + lnk}"
            try:
                pages.append(http_get(session, url).text)
            except Exception:
                continue

        pat = (
            r"\b(January|February|March|April|May|June|July|August|September|October|November|December)"
            r"\s+(\d{1,2})(?:\s*[-–]\s*(\d{1,2}))?,?\s+(\d{4})\b"
        )
        today = now_sgt().date()
        latest_row = next(
            (by_date[d] for d in sorted(by_date, reverse=True) if by_date[d].get("Target Lower (%)")),
            {},
        )
        for pg in pages:
            plain = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", pg))
            for m_name, d1, d2, yr in re.findall(pat, plain, flags=re.IGNORECASE):
                mo = MONTH_MAP.get(m_name.lower())
                if not mo:
                    continue
                day_num = int(d2) if d2 else int(d1)
                try:
                    cand = dt.date(int(yr), mo, day_num)
                except ValueError:
                    continue
                if cand >= today and cand not in by_date:
                    by_date[cand] = {
                        "Announcement Date": fmt_display_date(cand),
                        "Decision Type": "Scheduled",
                        "Action": "Pending",
                        "Change (bps)": "",
                        "Target Lower (%)": latest_row.get("Target Lower (%)", ""),
                        "Target Upper (%)": latest_row.get("Target Upper (%)", ""),
                        "Target Midpoint (%)": latest_row.get("Target Midpoint (%)", ""),
                        "Cycle ID": latest_row.get("Cycle ID", ""),
                        "Cycle Phase": "Pending",
                        "Days Since Prior Meeting": "",
                        "Cumulative Move in Cycle (bps)": "",
                        "Months at This Level": "",
                        "Direction Streak": "",
                        "Era": latest_row.get("Era", "Target range"),
                        "Announced?": "Not announced",
                    }
    except Exception as exc:
        print(f"WARN: FOMC calendar discovery skipped ({exc}); keeping existing rows.")

    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    with fomc_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FOMC_HEADER)
        writer.writeheader()
        for d in sorted(by_date, reverse=True):
            row = by_date[d]
            row["Announcement Date"] = fmt_display_date(d)
            writer.writerow({c: row.get(c, "") for c in FOMC_HEADER})
    print(f"FOMC file ready: {len(by_date)} rows in {fomc_path}")


def sync_fedwatch(session: requests.Session) -> None:
    seed_if_missing(FEDWATCH_FILE)
    normalize_fedwatch_history_dates()
    fomc_sorted = load_fomc_dates()
    today_sgt = now_sgt().date()
    retrieved_stamp = now_sgt().strftime("%d-%b-%Y %H:%M")

    anchor = today_sgt - dt.timedelta(days=1)
    pair_anchor = next_two_strictly_after(anchor, fomc_sorted) or next_two_strictly_after(today_sgt, fomc_sorted)
    if not pair_anchor:
        raise RuntimeError("FOMC_DATES does not contain 2 future meetings to query.")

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
                    "Probability (%)": f"{prob_val:.1f}" if prob_val * 10 % 1 == 0 else str(prob_val),
                    "Source": SOURCE_LABEL,
                    "Retrieved (SGT)": retrieved_stamp,
                    "Cum % in Group": f"{cum:.1f}",
                    "Group Check": "OK" if abs(cum - 100.0) <= 0.25 else "",
                }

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
    args = parser.parse_args()

    session = requests.Session()
    if args.mode in ("all", "fomc"):
        sync_fomc_dates(session)
    if args.mode in ("all", "fedwatch"):
        sync_fedwatch(session)


if __name__ == "__main__":
    main()
