#!/usr/bin/env python3
"""Render uploaded Maybank MY FCArates.pdf, run calibrated cell OCR, and write USD/SGD Fixed rates to FD_Quotes.csv."""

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

# Calibrated from rendered FCArates.pdf grid artifacts (scale=3.0)
DATE_BOX = (0.720, 0.055, 0.960, 0.105)
HEADER_FALLBACK_BOX = (0.000, 0.000, 1.000, 0.140)
USD_FIXED_X = (0.211, 0.241)
SGD_FIXED_X = (0.708, 0.738)
TABLE_Y_BOUNDS = (0.222, 0.878)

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


def crop_frac(img: Image.Image, box: Tuple[float, float, float, float]) -> Image.Image:
    w, h = img.size
    x0, y0, x1, y1 = box
    return img.crop((int(w * x0), int(h * y0), int(w * x1), int(h * y1)))


def prep_for_ocr(crop_img: Image.Image, upscale: int = 2, contrast: float = 1.5) -> Image.Image:
    gray = ImageOps.grayscale(crop_img)
    boosted = ImageEnhance.Contrast(gray).enhance(contrast)
    resized = boosted.resize(
        (max(1, boosted.width * upscale), max(1, boosted.height * upscale)),
        Image.Resampling.LANCZOS,
    )
    # White margin helps Tesseract read isolated single-line cells accurately
    return ImageOps.expand(resized, border=16, fill=255)


def extract_rate_date(text: str, query_date_str: str) -> Tuple[str, bool]:
    m = re.search(
        r"\b(\d{1,2})\s*[-–—/\s]+\s*(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s*[-–—/\s]+\s*(\d{4})\b",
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
    m = re.search(r"\b(\d{1,2}\.\d{2})\b", txt)
    if m:
        val = float(m.group(1))
        if 0.05 <= val <= 25.0:
            return f"{val:.2f}%"
    digits_only = re.sub(r"[^0-9]", "", txt)
    if len(digits_only) == 3:
        val = float(f"{digits_only[0]}.{digits_only[1:]}")
        if 0.05 <= val <= 25.0:
            return f"{val:.2f}%"
    return None


def ocr_single_cell(cell_img: Image.Image) -> Optional[str]:
    prepped = prep_for_ocr(cell_img, upscale=2, contrast=1.5)
    configs = [
        "--psm 7",
        "--psm 7 -c tessedit_char_whitelist=0123456789.",
        "--psm 6",
        "--psm 8 -c tessedit_char_whitelist=0123456789.",
    ]
    for cfg in configs:
        try:
            out = pytesseract.image_to_string(prepped, config=cfg)
        except Exception:
            out = ""
        parsed = parse_cell_rate(out)
        if parsed is not None:
            return parsed
    return None


def extract_column_tenors(
    img: Image.Image,
    x_bounds: Tuple[float, float],
    y_bounds: Tuple[float, float] = TABLE_Y_BOUNDS,
) -> Tuple[Dict[str, str], List[str]]:
    w, h = img.size
    num_rows = len(ORDERED_TENOR_KEYS)
    x0 = int(w * x_bounds[0])
    x1 = int(w * x_bounds[1])
    y_top = int(h * y_bounds[0])
    y_bot = int(h * y_bounds[1])
    row_h = (y_bot - y_top) / float(num_rows)

    rates: Dict[str, str] = {}
    dbg: List[str] = []

    for idx, tenor_key in enumerate(ORDERED_TENOR_KEYS):
        # Trim 18% off top and bottom of each row band so horizontal borders are excluded
        ry0 = int(y_top + idx * row_h + row_h * 0.18)
        ry1 = int(y_top + (idx + 1) * row_h - row_h * 0.18)
        val = ocr_single_cell(img.crop((x0, ry0, x1, ry1)))
        if val is not None:
            rates[tenor_key] = val
            dbg.append(f"{idx}:{val}")
        else:
            dbg.append(f"{idx}:NA")

    return rates, dbg


def extract_usd_sgd_fixed(
    img: Image.Image,
    query_date_str: str,
) -> Tuple[str, bool, Dict[str, str], Dict[str, str], str]:
    date_img = prep_for_ocr(crop_frac(img, DATE_BOX), upscale=2, contrast=1.4)
    date_txt = ""
    for psm in (7, 6):
        try:
            date_txt = pytesseract.image_to_string(date_img, config=f"--psm {psm}")
        except Exception:
            date_txt = ""
        rate_date, used_query_date = extract_rate_date(date_txt, query_date_str)
        if not used_query_date:
            break
    else:
        hdr_img = prep_for_ocr(crop_frac(img, HEADER_FALLBACK_BOX), upscale=1, contrast=1.3)
        hdr_txt = pytesseract.image_to_string(hdr_img, config="--psm 6")
        rate_date, used_query_date = extract_rate_date(hdr_txt, query_date_str)

    usd_rates, usd_dbg = extract_column_tenors(img, USD_FIXED_X, TABLE_Y_BOUNDS)
    sgd_rates, sgd_dbg = extract_column_tenors(img, SGD_FIXED_X, TABLE_Y_BOUNDS)

    diag = (
        f"date_ocr={date_txt.strip()!r} | "
        f"usd_count={len(usd_rates)} | sgd_count={len(sgd_rates)} | "
        f"usd={usd_dbg} | sgd={sgd_dbg}"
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
