#!/usr/bin/env python3
"""Automated USD & SGD Fixed Deposit quote retrieval and archival script."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import shutil
from pathlib import Path
from typing import Dict, List
from zoneinfo import ZoneInfo

BOOTSTRAP_CSV = Path(os.environ.get("BOOTSTRAP_CSV", "data/bootstrap/FD_Quotes.csv"))
HISTORY_CSV = Path(os.environ.get("HISTORY_CSV", "data/history/FD_Quotes.csv"))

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

# Banks intentionally skipped in automated GitHub cloud scraping
SKIP_AUTO_BANKS = {"Maybank MY"}


def get_sgt_now() -> dt.datetime:
    try:
        return dt.datetime.now(ZoneInfo("Asia/Singapore"))
    except Exception:
        return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def resolve_quote_date(stated_date: str | None, query_date_str: str) -> tuple[str, bool]:
    """Return (Date Quoted string, used_query_date_fallback)."""
    cleaned = (stated_date or "").strip()
    if cleaned:
        return cleaned, False
    return query_date_str, True


def ensure_history_seed(bootstrap_path: Path, history_path: Path) -> None:
    history_path.parent.mkdir(parents=True, exist_ok=True)
    if not history_path.exists() or history_path.stat().st_size == 0:
        if bootstrap_path.exists() and bootstrap_path.stat().st_size > 0:
            shutil.copyfile(bootstrap_path, history_path)
            print(f"Seeded {history_path} from {bootstrap_path}")
        else:
            with history_path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
                writer.writeheader()
            print(f"Created new {history_path} with standard header")


def fetch_automated_bank_rows(
    mode: str,
    query_date_str: str,
    run_ts_sgt: str,
) -> List[Dict[str, str]]:
    """
    Plug your working SG and MY (excluding Maybank MY) FD bank scrapers here.
    If a bank does not state a quote date, use resolve_quote_date(None, query_date_str).
    """
    _ = (mode, query_date_str, run_ts_sgt)
    rows: List[Dict[str, str]] = []
    # TODO: Add extracted FD rows from your SG and MY bank scrapers here.
    # Example when a bank omits its quote date:
    # date_quoted, used_fallback = resolve_quote_date(extracted_date, query_date_str)
    # Never add Maybank MY rows here; Maybank MY is ingested manually via PDF OCR.
    return [r for r in rows if r.get("Bank") not in SKIP_AUTO_BANKS]


def append_unique_rows(history_path: Path, new_rows: List[Dict[str, str]]) -> int:
    if not new_rows:
        return 0

    existing_rows: List[Dict[str, str]] = []
    fieldnames = list(CSV_COLUMNS)

    with history_path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames:
            fieldnames = list(reader.fieldnames)
        for r in reader:
            existing_rows.append({col: (r.get(col) or "") for col in fieldnames})

    seen_keys = {
        (
            r.get("Date Quoted", "").strip(),
            r.get("Bank", "").strip(),
            r.get("Ccy", "").strip(),
            r.get("Type", "").strip(),
        )
        for r in existing_rows
    }

    added = 0
    for nr in new_rows:
        key = (
            nr.get("Date Quoted", "").strip(),
            nr.get("Bank", "").strip(),
            nr.get("Ccy", "").strip(),
            nr.get("Type", "").strip(),
        )
        if key in seen_keys:
            continue
        existing_rows.append({col: nr.get(col, "") for col in fieldnames})
        seen_keys.add(key)
        added += 1

    if added > 0:
        with history_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(existing_rows)

    return added


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch USD & SGD FD quotes into history CSV")
    parser.add_argument("--mode", choices=["all", "usd", "sgd"], default="all")
    args = parser.parse_args()

    now_sgt = get_sgt_now()
    query_date_str = now_sgt.strftime("%d %b %Y")
    run_ts_sgt = now_sgt.strftime("%Y-%m-%d %H:%M SGT")

    print(f"Starting FD quote retrieval (mode={args.mode}, query_date={query_date_str}, run={run_ts_sgt})")
    print(f"Skipping automated cloud scrape for: {sorted(SKIP_AUTO_BANKS)}")

    ensure_history_seed(BOOTSTRAP_CSV, HISTORY_CSV)
    rows = fetch_automated_bank_rows(args.mode, query_date_str, run_ts_sgt)
    added = append_unique_rows(HISTORY_CSV, rows)
    print(f"Completed. New rows added to {HISTORY_CSV}: {added}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
