#!/usr/bin/env python3
"""Render uploaded Maybank MY FCArates.pdf, run row-sliced column OCR, and write USD/SGD Fixed rates to FD_Quotes.csv."""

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
    if explicit_path:
        p = Path(explicit_path)
        return [p] if p.exists() and p.is_file() else []
    if HARDCODED_PDF_PATH.exists() and HARDCODED_PDF_PATH.is_file():
        return [HARDCODED_PDF_PATH]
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


def prep_cell(cell_img: Image.Image) -> Image.Image:
    gray = ImageOps.grayscale(cell_img)
    high_contrast = ImageEnhance.Contrast(gray).enhance(1.8)
    return high_contrast.resize(
        (max(1, high_contrast.width * 3), max(1, high_contrast.height * 3)),
        Image.Resampling.LANCZOS,
    )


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


def parse_cell_rate(raw: str) -> Optional[str]:
    txt = (raw or "").strip().replace(",", ".")
    # Direct XX.XX match
    m = re.search(r"\b(\d{1,2}\.\d{2})\b", txt)
    if m:
        val = float(m.group(1))
        if 0.05 <= val <= 25.0:
            return f"{val:.2f}%"
    # Fallback when OCR drops the decimal dot in a 3-digit rate like "420" -> "4.20" or "190" -> "1.90"
    digits_only = re.sub(r"[^0-9]", "", txt)
    if len(digits_only) == 3:
        val = float(f"{digits_only[0]}.{digits_only[1:]}")
        if 0.05 <= val <= 25.0:
            return f"{val:.2f}%"
    return None


def ocr_single_cell(cell_img: Image.Image) -> Optional[str]:
    prepped = prep_cell(cell_img)
    for psm in (7, 6, 8):
        try:
            out = pytesseract.image_to_string(prepped, config=f"--psm {psm}")
        except Exception:
            out = ""
        parsed = parse_cell_rate(out)
        if parsed is not None:
            return parsed
    return None


def extract_column_tenors(
    img: Image.Image,
    x0_frac: float,
    x1_frac: float,
    y_top_frac: float = 0.292,
    y_bot_frac: float = 0.642,
) -> Tuple[Dict[str, str], List[str]]:
    w, h = img.size
    num_rows = len(ORDERED_TENOR_KEYS)
    x0 = int(w * x0_frac)
    x1 = int(w * x1_frac)
    y_top = int(h * y_top_frac)
    y_bot = int(h * y_bot_frac)
    row_h = (y_bot - y_top) / float(num_rows)

    rates: Dict[str, str] = {}
    debug_vals: List[str] = []

    for idx, tenor_key in enumerate(ORDERED_TENOR_KEYS):
        # Slight vertical padding to avoid touching horizontal row grid lines
        ry0 = int(y_top + idx * row_h + row_h * 0.14)
        ry1 = int(y_top + (idx + 1) * row_h - row_h * 0.14)
        cell = img.crop((x0, ry0, x1, ry1))
        val = ocr_single_cell(cell)
        if val is not None:
            rates[tenor_key] = val
            debug_vals.append(f"{idx}:{val}")
        else:
            debug_vals.append(f"{idx}:NA")

    return rates, debug_vals


def extract_usd_sgd_fixed(
    img: Image.Image,
    query_date_str: str,
) -> Tuple[str, bool, Dict[str, str], Dict[str, str], str]:
    w, h = img.size

    date_crop = prep_cell(img.crop((int(w * 0.70), int(h * 0.20), int(w * 0.90), int(h * 0.265))))
    date_txt = pytesseract.image_to_string(date_crop, config="--psm 6")
    rate_date, used_query_date = extract_rate_date(date_txt, query_date_str)
    if used_query_date:
        full_txt = pytesseract.image_to_string(ImageOps.grayscale(img), config="--psm 6")
        rate_date, used_query_date = extract_rate_date(full_txt, query_date_str)

    # From FCArates.pdf layout (image_55cc2d.png):
    # USD Fixed sits around x=0.422..0.456; SGD Fixed sits around x=0.752..0.788
    usd_rates, usd_dbg = extract_column_tenors(img, x0_frac=0.422, x1_frac=0.456)
    sgd_rates, sgd_dbg = extract_column_tenors(img, x0_frac=0.752, x1_frac=0.788)

    # If a column strip was slightly shifted horizontally, try a slightly wider band around the center
    if len(usd_rates) < 8:
        usd_w, usd_wd = extract_column_tenors(img, x0_frac=0.415, x1_frac=0.465)
        if len(usd_w) > len(usd_rates):
            usd_rates, usd_dbg = usd_w, usd_wd

    if len(sgd_rates) < 8:
        sgd_w, sgd_wd = extract_column_tenors(img, x0_frac=0.745, x1_frac=0.795)
        if len(sgd_w) > len(sgd_rates):
            sgd_rates, sgd_dbg = sgd_w, sgd_wd

    diag = (
        f"date_ocr={date_txt.strip()!r} | "
        f"usd_count={len(usd_rates)} | sgd_count={len(sgd_rates)} | "
        f"usd_rows={usd_dbg[:6]}... | sgd_rows={sgd_dbg[:6]}..."
    )
    return rate_date, used_query_date, usd_rates, sgd_rates, diag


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
