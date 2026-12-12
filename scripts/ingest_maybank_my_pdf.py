#!/usr/bin/env python3
"""Render uploaded Maybank MY FCArates.pdf, run cropped OCR, and write USD/SGD Fixed rates to FD_Quotes.csv."""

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
from PIL import Image, ImageEnhance, ImageOps

HARDCODED_PDF_PATH = Path("data/bootstrap/temp-working/FCArates.pdf")
HARDCODED_DROP_DIR = Path("data/bootstrap/temp-working")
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

ORDERED_TENOR_KEYS = [
    "overnight",
    "1 week",
    "2 weeks",
    "3 weeks",
    "1 month",
    "2 months",
    "3 months",
    "4 months",
    "5 months",
    "6 months",
    "7 months",
    "8 months",
    "9 months",
    "10 months",
    "11 months",
    "1 year",
]


def get_sgt_now() -> dt.datetime:
    try:
        return dt.datetime.now(ZoneInfo("Asia/Singapore"))
    except Exception:
        return dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))


def resolve_target_pdfs(explicit_path: Optional[str]) -> List[Path]:
    # 1. Explicit CLI/env override if provided
    if explicit_path:
        p = Path(explicit_path)
        return [p] if p.exists() and p.is_file() else []

    # 2. Hardcoded primary path in data/bootstrap/temp-working/FCArates.pdf
    if HARDCODED_PDF_PATH.exists() and HARDCODED_PDF_PATH.is_file():
        return [HARDCODED_PDF_PATH]

    # 3. Fallback to any *.pdf inside hardcoded data/bootstrap/temp-working folder
    if HARDCODED_DROP_DIR.exists():
        matches = sorted(HARDCODED_DROP_DIR.glob("*.pdf"))
        return [m for m in matches if m.is_file()]

    return []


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


def prep_for_ocr(crop_img: Image.Image) -> Image.Image:
    gray = ImageOps.grayscale(crop_img)
    contrast = ImageEnhance.Contrast(gray).enhance(1.6)
    return contrast.resize((contrast.width * 2, contrast.height * 2), Image.Resampling.LANCZOS)


def ocr_crop(crop_img: Image.Image, psm: int = 6, digits_only: bool = False) -> str:
    prepped = prep_for_ocr(crop_img)
    cfg = f"--psm {psm}"
    if digits_only:
        cfg += " -c tessedit_char_whitelist=0123456789."
    txt = pytesseract.image_to_string(prepped, config=cfg)
    if len(re.findall(r"\d+\.\d{2}", txt)) < 8 and psm != 4:
        cfg4 = "--psm 4" + (" -c tessedit_char_whitelist=0123456789." if digits_only else "")
        txt2 = pytesseract.image_to_string(prepped, config=cfg4)
        if len(re.findall(r"\d+\.\d{2}", txt2)) > len(re.findall(r"\d+\.\d{2}", txt)):
            return txt2
    return txt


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
    return query_date_str, True


def extract_rates_from_column_text(col_text: str) -> Dict[str, str]:
    """Extract plausible XX.XX percentage rates in top-to-bottom tenor order."""
    raw_matches = re.findall(r"\b(\d{1,2}\.\d{2})\b", col_text)
    rates: List[str] = []
    for val in raw_matches:
        fval = float(val)
        if 0.0 <= fval <= 25.0:
            rates.append(f"{fval:.2f}%")

    mapped: Dict[str, str] = {}
    for idx, val in enumerate(rates[: len(ORDERED_TENOR_KEYS)]):
        mapped[ORDERED_TENOR_KEYS[idx]] = val
    return mapped


def extract_usd_sgd_fixed(
    img: Image.Image,
    query_date_str: str,
) -> Tuple[str, bool, Dict[str, str], Dict[str, str], str]:
    w, h = img.size

    # Date region (top-right blue date box above table) + full-page fallback
    date_crop = img.crop((int(w * 0.72), int(h * 0.20), int(w * 0.88), int(h * 0.26)))
    date_txt = ocr_crop(date_crop, psm=6, digits_only=False)
    rate_date, used_query_date = extract_rate_date(date_txt, query_date_str)
    if used_query_date:
        full_txt = ocr_crop(img, psm=6, digits_only=False)
        rate_date, used_query_date = extract_rate_date(full_txt, query_date_str)

    # Tight column crops aligned to FCArates.pdf table layout:
    # USD Fixed sits around x=0.422..0.456 across y=0.282..0.648
    # SGD Fixed sits around x=0.752..0.788 across y=0.282..0.648
    usd_candidates = [
        img.crop((int(w * 0.422), int(h * 0.282), int(w * 0.456), int(h * 0.648))),
        img.crop((int(w * 0.418), int(h * 0.278), int(w * 0.460), int(h * 0.652))),
    ]
    sgd_candidates = [
        img.crop((int(w * 0.752), int(h * 0.282), int(w * 0.788), int(h * 0.648))),
        img.crop((int(w * 0.748), int(h * 0.278), int(w * 0.792), int(h * 0.652))),
    ]

    best_usd: Dict[str, str] = {}
    best_usd_raw = ""
    for c in usd_candidates:
        txt = ocr_crop(c, psm=6, digits_only=True)
        parsed = extract_rates_from_column_text(txt)
        if len(parsed) > len(best_usd):
            best_usd = parsed
            best_usd_raw = txt

    best_sgd: Dict[str, str] = {}
    best_sgd_raw = ""
    for c in sgd_candidates:
        txt = ocr_crop(c, psm=6, digits_only=True)
        parsed = extract_rates_from_column_text(txt)
        if len(parsed) > len(best_sgd):
            best_sgd = parsed
            best_sgd_raw = txt

    diag = (
        f"date_ocr={date_txt.strip()!r} | "
        f"usd_count={len(best_usd)} | sgd_count={len(best_sgd)} | "
        f"usd_raw={re.findall(r'\\d{1,2}\\.\\d{2}', best_usd_raw)} | "
        f"sgd_raw={re.findall(r'\\d{1,2}\\.\\d{2}', best_sgd_raw)}"
    )
    return rate_date, used_query_date, best_usd, best_sgd, diag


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
    pdfs = resolve_target_pdfs(args.pdf or None)
    if not pdfs:
        print(f"No PDF found at {HARDCODED_PDF_PATH} or in {HARDCODED_DROP_DIR}. Upload FCArates.pdf first and re-run.")
        return 0

    rows_to_write: List[Dict[str, str]] = []
    for pdf_path in pdfs:
        print(f"Rendering {pdf_path}...")
        img = render_first_page(pdf_path, scale=3.0)
        if img is None:
            print(f"WARN: Empty PDF {pdf_path}")
            continue

        rate_date, used_query_date, usd_rates, sgd_rates, diag = extract_usd_sgd_fixed(img, query_date_str)
        print(f"Date Quoted: {rate_date} (fallback_to_query_date={used_query_date})")
        print(f"USD Fixed ({len(usd_rates)}): {usd_rates}")
        print(f"SGD Fixed ({len(sgd_rates)}): {sgd_rates}")
        print(f"OCR Diag: {diag}")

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
