#!/usr/bin/env python3
"""One-time deduplication & DBS -> DBS SG standardization for FD_Quotes.csv."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Dict, List, Tuple

from fetch_FD_Quotes import (
    BOOTSTRAP_CSV,
    CSV_COLUMNS,
    HISTORY_CSV,
    canonical_key,
    read_csv_rows,
    sort_fd_rows,
    standardize_bank_label,
    write_csv_rows,
)


def deduplicate_file(path: Path, dry_run: bool = False) -> Tuple[int, int, int, int]:
    if not path.exists() or path.stat().st_size == 0:
        return (0, 0, 0, 0)

    fieldnames, raw_rows = read_csv_rows(path)
    cols = fieldnames if fieldnames else list(CSV_COLUMNS)
    before_count = len(raw_rows)
    renamed_count = 0
    deduped_count = 0

    merged: Dict[Tuple[str, str, str, str], Dict[str, str]] = {}
    for r in raw_rows:
        item = {c: (r.get(c) or "") for c in cols}
        orig_bank = " ".join((item.get("Bank") or "").strip().split())
        norm_bank = standardize_bank_label(orig_bank)
        if orig_bank.lower() == "dbs" and orig_bank != "DBS SG":
            renamed_count += 1
        item["Bank"] = norm_bank

        ck = canonical_key(item)
        if ck not in merged:
            merged[ck] = item
        else:
            deduped_count += 1
            existing = merged[ck]
            for c in cols:
                if not (existing.get(c) or "").strip() and (item.get(c) or "").strip():
                    existing[c] = item[c]

    final_rows = sort_fd_rows(list(merged.values()))
    if not dry_run and (renamed_count > 0 or deduped_count > 0 or final_rows != raw_rows):
        write_csv_rows(path, cols, final_rows)

    return (before_count, renamed_count, deduped_count, len(final_rows))


def main() -> int:
    parser = argparse.ArgumentParser(description="Deduplicate FD_Quotes.csv and standardize DBS to DBS SG")
    parser.add_argument("--include-bootstrap", action="store_true", help="Also deduplicate/standardize data/bootstrap/FD_Quotes.csv")
    parser.add_argument("--dry-run", action="store_true", help="Preview counts without writing files")
    args = parser.parse_args()

    targets = [Path(os.environ.get("HISTORY_CSV", str(HISTORY_CSV)))]
    if args.include_bootstrap:
        targets.append(Path(os.environ.get("BOOTSTRAP_CSV", str(BOOTSTRAP_CSV))))

    for p in targets:
        before, renamed, deduped, after = deduplicate_file(p, dry_run=args.dry_run)
        tag = "DRY-RUN " if args.dry_run else ""
        print(f"[{tag}{p}] before={before} renamed={renamed} deduped={deduped} after={after}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
