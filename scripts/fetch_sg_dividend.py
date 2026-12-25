#!/usr/bin/env python3
"""Fetch MSCI Singapore IMI High Dividend Yield Index (709308, USD) daily levels
(NETR and STRD) from MSCI's public end-of-day graph endpoint into
data/history/Dividend.csv.

Strict 3-column schema (raw source series only; derived NETR/STRD excluded):
  Date,"Net Total Return level (NETR, USD)","Price Return level (STRD, USD)"

Seeds data/history/Dividend.csv from the 3-column data/bootstrap/Dividend.csv
on first run (leaving bootstrap untouched):
  - Normalizes encoding (cp1252 / UTF-8 BOM -> UTF-8 no BOM) and CRLF -> LF.
  - Converts D/M/YYYY (e.g., 16/12/2026, 2/6/2010) or YYYY-MM-DD seed dates to
    canonical ISO YYYY-MM-DD.
  - Strips thousands commas and restores uniform 2-decimal precision
    (e.g., 945.7 -> 945.70, 997 -> 997.00).
Daily runs merge via scripts/store.py without deleting stored history.

Outputs:
  data/history/Dividend.csv
  data/history/_corrections_sg_dividend.csv  (only when stored values change)

Schedule: Mon-Fri 23:17 UTC (Tue-Sat 07:17 SGT), see .github/workflows/fetch_sg_dividend.yml
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import sys
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import store  # noqa: E402

BOOTSTRAP_DIR = Path(os.environ.get("BOOTSTRAP_DIR", REPO_ROOT / "data" / "bootstrap"))
HISTORY_DIR = Path(os.environ.get("HISTORY_DIR", REPO_ROOT / "data" / "history"))

CSV_FILE = "Dividend.csv"
CORRECTIONS_FILE = "_corrections_sg_dividend.csv"

HEADER = [
    "Date",
    "Net Total Return level (NETR, USD)",
    "Price Return level (STRD, USD)",
]

MSCI_URL = "https://app2.msci.com/products/service/index/indexmaster/getLevelDataForGraph"
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.msci.com/",
}
INDEX_CODE = "709308"
CCY = "USD"
INCEPT_DATE = dt.date(2010, 5, 27)
DEFAULT_LOOKBACK_DAYS = 30
SGT = ZoneInfo("Asia/Singapore")


def decode_bytes_best(raw: bytes) -> tuple[str, str]:
    """Return (text, encoding_used); handles UTF-8 (with/without BOM) and legacy cp1252."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return raw.decode("cp1252"), "cp1252"


def parse_date(raw_date: str, allow_dmy: bool) -> str:
    """Return canonical ISO YYYY-MM-DD; allow day-first D/M/YYYY only when seeding."""
    s = (raw_date or "").strip()
    formats = ("%Y-%m-%d", "%d/%m/%Y") if allow_dmy else ("%Y-%m-%d",)
    for fmt in formats:
        try:
            return dt.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    expected = "YYYY-MM-DD or D/M/YYYY" if allow_dmy else "YYYY-MM-DD"
    raise ValueError(f"Invalid date {raw_date!r} (expected {expected})")


def clean_level_2dp(raw: str) -> str:
    """Strip whitespace and thousands commas; normalize non-blank values to 2 dp."""
    s = (raw or "").strip().replace(",", "")
    if s == "":
        return ""
    try:
        return str(Decimal(s).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    except InvalidOperation as exc:
        raise ValueError(f"Non-numeric value {raw!r}") from exc


def normalize_and_seed_history() -> None:
    """Ensure data/history/Dividend.csv uses the clean 3-column UTF-8 (no BOM, LF) schema."""
    hist_path = HISTORY_DIR / CSV_FILE
    boot_path = BOOTSTRAP_DIR / CSV_FILE

    if not hist_path.exists():
        if not boot_path.exists():
            print(f"No seed file at {boot_path}; starting {hist_path} fresh from MSCI.")
            return
        source_path = boot_path
        seeding = True
    else:
        source_path = hist_path
        seeding = False

    raw = source_path.read_bytes()
    text, enc_used = decode_bytes_best(raw)
    lf_text = text.replace("\r\n", "\n").replace("\r", "\n")
    rows = list(csv.reader(lf_text.splitlines()))
    if not rows:
        raise RuntimeError(f"{source_path}: empty CSV file.")

    if rows[0] != HEADER:
        raise RuntimeError(
            f"{source_path}: header mismatch.\n"
            f"  got:      {rows[0]}\n"
            f"  expected: {HEADER}"
        )

    cleaned_rows: List[List[str]] = []
    seen_dates: set[str] = set()
    dirty = seeding or (enc_used != "utf-8") or (b"\r" in raw)

    for line_no, r in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in r):
            dirty = True
            continue
        if len(r) != len(HEADER):
            raise RuntimeError(
                f"{source_path} line {line_no}: expected {len(HEADER)} columns, got {len(r)} ({r!r})"
            )

        try:
            d_iso = parse_date(r[0], allow_dmy=seeding)
        except ValueError as exc:
            raise RuntimeError(f"{source_path} line {line_no}: {exc}") from exc

        if d_iso in seen_dates:
            raise RuntimeError(f"{source_path} line {line_no}: duplicate date {d_iso}")
        seen_dates.add(d_iso)

        net_raw, strd_raw = r[1], r[2]
        net_clean = clean_level_2dp(net_raw)
        strd_clean = clean_level_2dp(strd_raw)

        if d_iso != r[0] or net_clean != net_raw or strd_clean != strd_raw:
            dirty = True
        cleaned_rows.append([d_iso, net_clean, strd_clean])

    if not dirty:
        return

    body = sorted(cleaned_rows, key=lambda row: row[0], reverse=True)
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = hist_path.with_suffix(".csv.tmp")
    with tmp_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(HEADER)
        writer.writerows(body)
    os.replace(tmp_path, hist_path)

    action = f"Seeded from {boot_path}" if seeding else "Normalized existing"
    print(f"{action} -> {hist_path} ({len(body)} rows, source_enc={enc_used}, saved 3-col UTF-8 LF, ISO dates, 2 dp).")


def http_get_json(session: requests.Session, params: Dict[str, str], tries: int = 3) -> object:
    last_err = "unknown error"
    for i in range(1, tries + 1):
        try:
            resp = session.get(MSCI_URL, params=params, headers=HTTP_HEADERS, timeout=60)
            ctype = resp.headers.get("Content-Type", "")
            if resp.status_code == 200 and len(resp.content) > 20:
                try:
                    return resp.json()
                except Exception as exc:
                    snippet = resp.text[:240].replace("\n", " ")
                    last_err = f"JSONDecodeError ({ctype}): {snippet}"
            else:
                snippet = resp.text[:240].replace("\n", " ")
                last_err = f"HTTP {resp.status_code} ({ctype}), {len(resp.content)}B: {snippet}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        if i < tries:
            print(f"  MSCI request failed ({last_err}) - retry {i}/{tries - 1}")
            time.sleep(2 ** i)
    raise RuntimeError(f"MSCI request failed: {last_err}")


def find_rows(obj: object) -> Optional[List[dict]]:
    if isinstance(obj, list) and obj and isinstance(obj[0], dict):
        if any("date" in str(k).lower() for k in obj[0]):
            return obj
    if isinstance(obj, dict):
        for val in obj.values():
            found = find_rows(val)
            if found:
                return found
    elif isinstance(obj, list):
        for val in obj:
            found = find_rows(val)
            if found:
                return found
    return None


def _payload_summary(payload: object) -> str:
    if isinstance(payload, dict):
        keys = list(payload.keys())[:12]
        snippet = json.dumps(payload, default=str)[:300]
        return f"dict keys={keys} snippet={snippet}"
    if isinstance(payload, list):
        snippet = json.dumps(payload[:2], default=str)[:300]
        return f"list len={len(payload)} snippet={snippet}"
    return f"{type(payload).__name__}: {str(payload)[:200]}"


def fetch_variant(
    session: requests.Session,
    variant: str,
    start: dt.date,
    end: dt.date,
) -> Dict[dt.date, Decimal]:
    payload = http_get_json(
        session,
        {
            "currency_symbol": CCY,
            "index_variant": variant,
            "start_date": start.strftime("%Y%m%d"),
            "end_date": end.strftime("%Y%m%d"),
            "data_frequency": "DAILY",
            "index_codes": INDEX_CODE,
        },
    )
    rows = find_rows(payload)
    if not rows:
        print(f"::error::MSCI {variant} payload mismatch: {_payload_summary(payload)}")
        raise RuntimeError(f"No level rows found in MSCI response for {variant}")

    first = rows[0]
    dcol = next(k for k in first if "date" in str(k).lower())
    lvl_cols = [k for k in first if "level" in str(k).lower()]
    if lvl_cols:
        vcol = lvl_cols[0]
    else:
        vcol = next(k for k in first if k != dcol and isinstance(first[k], (int, float)))

    series: Dict[dt.date, Decimal] = {}
    for row in rows:
        raw_d = row.get(dcol)
        raw_v = row.get(vcol)
        if raw_d is None or raw_v is None:
            continue
        digits = "".join(ch for ch in str(raw_d) if ch.isdigit())[:8]
        if len(digits) != 8:
            continue
        obs_date = dt.datetime.strptime(digits, "%Y%m%d").date()
        val_str = str(raw_v).strip().replace(",", "")
        if not val_str:
            continue
        val_dec = Decimal(val_str).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if obs_date not in series:
            series[obs_date] = val_dec
    if not series:
        print(f"::error::MSCI {variant} parsed 0 rows from sample: {str(rows[:2])[:300]}")
        raise RuntimeError(f"Parsed zero valid observations for {variant}")
    return series


def parse_args() -> argparse.Namespace:
    env_lb = os.environ.get("SG_DIV_LOOKBACK_DAYS", str(DEFAULT_LOOKBACK_DAYS)).strip()
    default_lb = int(env_lb) if env_lb.isdigit() and int(env_lb) >= 1 else DEFAULT_LOOKBACK_DAYS
    parser = argparse.ArgumentParser(description="Fetch MSCI 709308 daily USD index levels.")
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=default_lb,
        help="Calendar days to look back from today in SGT (default: 30).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.lookback_days < 1:
        raise SystemExit("--lookback-days must be >= 1")

    now_sgt = dt.datetime.now(SGT)
    end_date = now_sgt.date()
    start_date = max(INCEPT_DATE, end_date - dt.timedelta(days=args.lookback_days))

    print(f"Run time SGT : {now_sgt.strftime('%a %d %b %Y %H:%M')}")
    print(f"Fetching     : MSCI {INDEX_CODE} ({CCY}) NETR + STRD {start_date.isoformat()} -> {end_date.isoformat()}")

    normalize_and_seed_history()

    with requests.Session() as session:
        netr = fetch_variant(session, "NETR", start_date, end_date)
        strd = fetch_variant(session, "STRD", start_date, end_date)

    only_one = sorted(set(netr) ^ set(strd))
    if only_one:
        print(f"::warning::Dates present in only one MSCI series (skipped): {[d.isoformat() for d in only_one]}")

    joint_dates = sorted(
        (d for d in (set(netr) & set(strd)) if d.weekday() < 5 and d <= end_date),
        reverse=True,
    )
    if not joint_dates:
        print("::warning::No overlapping weekday MSCI levels returned in window.")
        return 0

    new_rows: Dict[str, Dict[str, str]] = {}
    for d in joint_dates:
        new_rows[d.isoformat()] = {
            HEADER[1]: str(netr[d]),
            HEADER[2]: str(strd[d]),
        }

    summary = store.merge_master(
        str(HISTORY_DIR),
        CSV_FILE,
        HEADER,
        new_rows,
        CORRECTIONS_FILE,
    )

    print(
        f"Merged {CSV_FILE}: created={summary['created']}, total={summary['total']}, "
        f"added={summary['added']}, filled={summary['filled']}, "
        f"corrected={summary['corrected']}, changed={summary['changed']}, "
        f"range={summary['oldest']}..{summary['newest']}"
    )

    cursor = min(joint_dates)
    newest_d = max(joint_dates)
    present = set(joint_dates)
    missing_wdays = []
    while cursor <= newest_d:
        if cursor.weekday() < 5 and cursor not in present:
            missing_wdays.append(cursor.isoformat())
        cursor += dt.timedelta(days=1)
    if missing_wdays:
        print(f"Weekdays with no MSCI level in window (left blank/absent): {', '.join(missing_wdays)}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
