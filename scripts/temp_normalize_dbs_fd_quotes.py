#!/usr/bin/env python3
"""One-time migration script: standardize Bank == 'DBS' to 'DBS SG' in FD_Quotes.csv."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Dict, List

from fetch_FD_Quotes import (
    BOOTSTRAP_CSV,
    CSV_COLUMNS,
    HISTORY_CSV,
    canonical_key,
    read_csv_rows,
    sort_fd_rows,
    write_csv_rows,
)


def normalize_bank_name(bank: str) -> str:
    cleaned = " ".join((bank or "").strip().split())
    if cleaned.lower() == "dbs":
        return "DBS SG"
    return cleaned


def normalize_csv_file(path: Path, dry_run: bool = False) -> Dict[str, int]:
    if not path.exists() or path.stat().st_size == 0:
        return {"before": 0, "renamed": 0, "deduped": 0, "after": 0}

    fieldnames, rows = read_csv_rows(path)
    cols = fieldnames if fieldnames else list(CSV_COLUMNS)
    before_count = len(rows)
    renamed_count = 0

    transformed: List[Dict[str, str]] = []
    for r in rows:
        item = {c: (r.get(c) or "") for c in cols}
        orig_bank = " ".join(item.get("Bank", "").strip().split())
        new_bank = normalize_bank_name(orig_bank)
        if orig_bank.lower() == "dbs" and orig_bank != "DBS SG":
            item["Bank"] = new_bank
            renamed_count += 1
        elif new_bank:
            item["Bank"] = new_bank
        transformed.append(item)

    merged_by_key: Dict[tuple, Dict[str, str]] = {}
    deduped_count = 0
    for item in transformed:
        ck = canonical_key(item)
        if ck not in merged_by_key:
            merged_by_key[ck] = item
            continue
        deduped_count += 1
        existing = merged_by_key[ck]
        for c in cols:
            if not (existing.get(c) or "").strip() and (item.get(c) or "").strip():
                existing[c] = item[c]

    final_rows = sort_fd_rows(list(merged_by_key.values()))
    if not dry_run and (renamed_count > 0 or deduped_count > 0 or final_rows != rows):
        write_csv_rows(path, cols, final_rows)

    return {
        "before": before_count,
        "renamed": renamed_count,
        "deduped": deduped_count,
        "after": len(final_rows),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Standardize 'DBS' to 'DBS SG' in FD_Quotes.csv")
    parser.add_argument(
        "--target",
        choices=["history", "both"],
        default="history",
        help="Default 'history' updates data/history/FD_Quotes.csv only; 'both' also updates bootstrap if requested.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview counts without writing files")
    args = parser.parse_args()

    hist_path = Path(os.environ.get("HISTORY_CSV", str(HISTORY_CSV)))
    stats_hist = normalize_csv_file(hist_path, dry_run=args.dry_run)
    print(
        f"[HISTORY {'DRY-RUN ' if args.dry_run else ''}{hist_path}] "
        f"before={stats_hist['before']} renamed={stats_hist['renamed']} "
        f"deduped={stats_hist['deduped']} after={stats_hist['after']}"
    )

    if args.target == "both":
        boot_path = Path(os.environ.get("BOOTSTRAP_CSV", str(BOOTSTRAP_CSV)))
        stats_boot = normalize_csv_file(boot_path, dry_run=args.dry_run)
        print(
            f"[BOOTSTRAP {'DRY-RUN ' if args.dry_run else ''}{boot_path}] "
            f"before={stats_boot['before']} renamed={stats_boot['renamed']} "
            f"deduped={stats_boot['deduped']} after={stats_boot['after']}"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
