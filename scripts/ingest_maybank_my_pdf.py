#!/usr/bin/env python3
"""Render uploaded Maybank MY FCArates.pdf, run OCR, and write USD/SGD Fixed rates to FD_Quotes.csv."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pypdfium2 as pdfium
import pytesseract
from PIL import Image

DROP_DIRS = [
    "data/history/manual-drop",
    "data/bootstrap/temp-working",
]
DEFAULT_CSV = Path(os.environ.get("FD_QUOTES_CSV", "data/history/FD_Quotes.csv"))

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

TENOR_TO_COL: Dict[str, str] = {
    "overnight": "1D",
    "1 week": "1W",
    "1 month": "1M",
    "2 months": "2M",
    "3 months": "3M",
    "4 months": "4M",
    "5 months": "5M",
    "6 months": "6M",
    "7 months": "7M",
    "8 months": "8M",
    "9 months": "9M",
    "10 months": "10M",
    "11 months": "11M",
    "1 year": "1Y",
}


def get_sgt_now() -> dt.datetime:
    try:
        return dt.datetime.now(ZoneInfo("Asia/Singapore"))
    except Exception:
        return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def find_pdfs(explicit_path: Optional[str]) -> List[Path]:
    if explicit_path:
        p = Path(explicit_path)
        return [p] if p.exists() and p.is_file() else []
    files: List[Path] = []
    for folder in DROP_DIRS:
        p = Path(folder)
        if p.exists():
            files.extend(sorted(p.glob("*.pdf")))
    return files


def render_first_page(pdf_path: Path, scale: float = 3.0) -> Optional[Image.Image]:
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        if len(doc) == 0:
            return None
        page = doc[0]
        bitmap = page.render(scale=scale)
        img = bitmap.to_pil().convert("RGB")
        page.close()
        return img
    finally:
        doc.close()


def extract_rate_date(text: str, query_date_str: str) -> Tuple[str, bool]:
    m = re.search(
        r"\b(\d{1,2})[-/\s](Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[-/\s](\d{4})\b",
        text,
        re.I,
    )
    if m:
        day = int(m.group(1))
        mon = m.group(2).capitalize()[:3]
        yr = m.group(3)
        return f"{day:02d} {mon} {yr}", False
    # If the PDF does not state a quote date, use the query/run date in SGT
    return query_date_str, True


def extract_usd_sgd_fixed(
    img: Image.Image,
    query_date_str: str,
) -> Tuple[str, bool, Dict[str, str], Dict[str, str]]:
    full_text = pytesseract.image_to_string(img, config="--psm 6")
    rate_date, used_query_date = extract_rate_date(full_text, query_date_str)

    data = pytesseract.image_to_data(img, config="--psm 6", output_type=pytesseract.Output.DICT)
    words = []
    for i in range(len(data["text"])):
        tok = (data["text"][i] or "").strip()
        if not tok:
            continue
        x = int(data["left"][i])
        y = int(data["top"][i])
        w = int(data["width"][i])
        h = int(data["height"][i])
        words.append(
            {
                "text": tok,
                "lower": tok.lower(),
                "cx": x + w / 2.0,
                "cy": y + h / 2.0,
                "x": x,
            }
        )

    usd_hdr = next((w for w in words if w["lower"] == "usd"), None)
    sgd_hdr = next((w for w in words if w["lower"] == "sgd"), None)
    fixed_hdrs = [w for w in words if w["lower"] == "fixed"]

    def find_fixed_x(ccy_hdr: Optional[dict]) -> Optional[float]:
        if not ccy_hdr or not fixed_hdrs:
            return None
        cands = [
            f for f in fixed_hdrs if abs(f["cx"] - ccy_hdr["cx"]) < 180 and f["cy"] >= ccy_hdr["cy"] - 10
        ]
        if not cands:
            cands = fixed_hdrs
        return min(cands, key=lambda f: abs(f["cx"] - ccy_hdr["cx"]))["cx"]

    usd_fixed_x = find_fixed_x(usd_hdr)
    sgd_fixed_x = find_fixed_x(sgd_hdr)

    row_anchors: List[Tuple[str, float]] = []
    for w in words:
        if w["x"] > img.width * 0.25:
            continue
        if w["lower"] == "overnight":
            row_anchors.append(("overnight", w["cy"]))
        elif w["lower"] in {str(k) for k in range(1, 13)}:
            same_row = [
                o["lower"]
                for o in words
                if abs(o["cy"] - w["cy"]) < 14 and o["x"] >= w["x"] and o["x"] < img.width * 0.25
            ]
            joined = " ".join(same_row)
            if "week" in joined:
                row_anchors.append((f"{w['lower']} week" if w["lower"] == "1" else f"{w['lower']} weeks", w["cy"]))
            elif "month" in joined:
                row_anchors.append((f"{w['lower']} month" if w["lower"] == "1" else f"{w['lower']} months", w["cy"]))
            elif "year" in joined:
                row_anchors.append((f"{w['lower']} year", w["cy"]))

    dedup: List[Tuple[str, float]] = []
    for label, cy in sorted(row_anchors, key=lambda item: item[1]):
        if dedup and dedup[-1][0] == label and abs(dedup[-1][1] - cy) < 12:
            continue
        dedup.append((label, cy))

    rate_re = re.compile(r"^\d{1,2}\.\d{2}$")
    usd_rates: Dict[str, str] = {}
    sgd_rates: Dict[str, str] = {}

    for label, cy in dedup:
        row_nums = [w for w in words if abs(w["cy"] - cy) < 12 and rate_re.match(w["text"])]
        if usd_fixed_x is not None:
            near_u = [w for w in row_nums if abs(w["cx"] - usd_fixed_x) < 35]
            if near_u:
                best_u = min(near_u, key=lambda w: abs(w["cx"] - usd_fixed_x))
                usd_rates[label] = f"{float(best_u['text']):.2f}%"
        if sgd_fixed_x is not None:
            near_s = [w for w in row_nums if abs(w["cx"] - sgd_fixed_x) < 35]
            if near_s:
                best_s = min(near_s, key=lambda w: abs(w["cx"] - sgd_fixed_x))
                sgd_rates[label] = f"{float(best_s['text']):.2f}%"

    return rate_date, used_query_date, usd_rates, sgd_rates


def build_row(
    rate_date: str,
    used_query_date: bool,
    ccy: str,
    tenor_rates: Dict[str, str],
) -> Dict[str, str]:
    row = {col: "" for col in CSV_COLUMNS}
    row["Date Quoted"] = rate_date
    row["Bank"] = "Maybank MY"
    row["Ccy"] = ccy
    row["Type"] = "Fixed"
    for label, col in TENOR_TO_COL.items():
        if label in tenor_rates:
            row[col] = tenor_rates[label]
    notes_parts = []
    for extra in ("2 weeks", "3 weeks"):
        if extra in tenor_rates:
            notes_parts.append(f"{extra}={tenor_rates[extra]}")
    date_note = "Date=Query Date (SGT)" if used_query_date else "Date=Printed on PDF"
    extra_str = f"; {', '.join(notes_parts)}" if notes_parts else ""
    row["Conditions / Notes"] = f"Manual PDF OCR (Fixed col only; {date_note}{extra_str})"
    row["Status"] = "ACTIVE"
    row["Retention"] = "KEEP"
    return row


def upsert_csv(csv_path: Path, new_rows: List[Dict[str, str]]) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    existing: List[Dict[str, str]] = []
    fieldnames = list(CSV_COLUMNS)

    if csv_path.exists() and csv_path.stat().st_size > 0:
        with csv_path.open("r", newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames:
                fieldnames = list(reader.fieldnames)
            for r in reader:
                existing.append({col: (r.get(col) or "") for col in fieldnames})

    replace_keys = {(r["Date Quoted"], r["Bank"], r["Ccy"], r["Type"]) for r in new_rows}
    kept = [
        r
        for r in existing
        if (r.get("Date Quoted", ""), r.get("Bank", ""), r.get("Ccy", ""), r.get("Type", ""))
        not in replace_keys
    ]
    for nr in new_rows:
        kept.append({col: nr.get(col, "") for col in fieldnames})

    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(kept)


def main() -> int:
    parser = argparse.ArgumentParser(description="OCR Maybank MY PDF into FD_Quotes.csv")
    parser.add_argument("--pdf", default=os.environ.get("MBMY_PDF_PATH", ""), help="Optional PDF path")
    parser.add_argument("--csv", default=str(DEFAULT_CSV), help="Target CSV path")
    args = parser.parse_args()

    query_date_str = get_sgt_now().strftime("%d %b %Y")
    pdfs = find_pdfs(args.pdf or None)
    if not pdfs:
        print(f"No PDF found in {DROP_DIRS}. Upload FCArates.pdf first and re-run.")
        return 0

    rows_to_write: List[Dict[str, str]] = []
    for pdf_path in pdfs:
        print(f"Rendering {pdf_path}...")
        img = render_first_page(pdf_path, scale=3.0)
        if img is None:
            print(f"WARN: Empty PDF {pdf_path}")
            continue

        rate_date, used_query_date, usd_rates, sgd_rates = extract_usd_sgd_fixed(img, query_date_str)
        print(f"Date Quoted: {rate_date} (fallback_to_query_date={used_query_date})")
        print(f"USD Fixed: {usd_rates}")
        print(f"SGD Fixed: {sgd_rates}")

        if not usd_rates and not sgd_rates:
            print("ERROR: Could not OCR USD or SGD Fixed rates.")
            return 1

        if usd_rates:
            rows_to_write.append(build_row(rate_date, used_query_date, "USD", usd_rates))
        if sgd_rates:
            rows_to_write.append(build_row(rate_date, used_query_date, "SGD", sgd_rates))

        pdf_path.unlink(missing_ok=True)
        print(f"Deleted processed PDF: {pdf_path}")

    if rows_to_write:
        upsert_csv(Path(args.csv), rows_to_write)
        print(f"Updated {args.csv} with {len(rows_to_write)} Maybank MY rows.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
