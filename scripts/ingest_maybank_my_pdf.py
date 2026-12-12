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


def prep_for_ocr(crop_img: Image.Image) -> Image.Image:
    gray = ImageOps.grayscale(crop_img)
    contrast = ImageEnhance.Contrast(gray).enhance(1.4)
    return contrast.resize((contrast.width * 2, contrast.height * 2), Image.Resampling.LANCZOS)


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


def parse_valid_rates(raw_text: str) -> List[str]:
    cleaned = re.sub(r"(\d),(\d{2})\b", r"\1.\2", raw_text)
    matches = re.findall(r"\b(\d{1,2}\.\d{2})\b", cleaned)
    rates: List[str] = []
    for item in matches:
        val = float(item)
        # Ignore 0.00% noise from empty/border cells
        if 0.10 <= val <= 25.0:
            rates.append(f"{val:.2f}%")
    return rates


def map_rates_to_tenors(rates: List[str]) -> Dict[str, str]:
    mapped: Dict[str, str] = {}
    for idx, r_val in enumerate(rates[: len(ORDERED_TENOR_KEYS)]):
        mapped[ORDERED_TENOR_KEYS[idx]] = r_val
    return mapped


def extract_usd_sgd_fixed(
    img: Image.Image,
    query_date_str: str,
) -> Tuple[str, bool, Dict[str, str], Dict[str, str], str]:
    w, h = img.size

    # 1. Date region across top-right header above the table
    date_crop = prep_for_ocr(img.crop((int(w * 0.65), int(h * 0.19), int(w * 0.90), int(h * 0.27))))
    date_txt = pytesseract.image_to_string(date_crop, config="--psm 6")
    rate_date, used_query_date = extract_rate_date(date_txt, query_date_str)
    if used_query_date:
        wide_top = prep_for_ocr(img.crop((int(w * 0.25), int(h * 0.17), int(w * 0.92), int(h * 0.29))))
        wide_top_txt = pytesseract.image_to_string(wide_top, config="--psm 6")
        rate_date, used_query_date = extract_rate_date(wide_top_txt, query_date_str)

    # 2. Extract words with X/Y positions from the main table crop
    table_crop = prep_for_ocr(img.crop((int(w * 0.28), int(h * 0.27), int(w * 0.89), int(h * 0.67))))
    cw, ch = table_crop.size
    data = pytesseract.image_to_data(table_crop, config="--psm 6", output_type=pytesseract.Output.DICT)

    rate_re = re.compile(r"^\d{1,2}[.,]\d{2}$")
    points: List[Tuple[float, float, str]] = []
    for i in range(len(data["text"])):
        tok = (data["text"][i] or "").strip()
        if not tok:
            continue
        norm = tok.replace(",", ".")
        if rate_re.match(norm):
            val = float(norm)
            if 0.10 <= val <= 25.0:
                x = int(data["left"][i])
                y = int(data["top"][i])
                ww = int(data["width"][i])
                hh = int(data["height"][i])
                points.append((y + hh / 2.0, x + ww / 2.0, f"{val:.2f}%"))

    # Group numbers into horizontal table rows by Y coordinate
    points.sort(key=lambda p: (p[0], p[1]))
    rows: List[List[Tuple[float, float, str]]] = []
    for pt in points:
        if not rows or abs(pt[0] - rows[-1][0][0]) > max(14.0, ch * 0.015):
            rows.append([pt])
        else:
            rows[-1].append(pt)

    # Keep table rows that have at least 8 rate numbers across the row
    table_rows = [sorted(r, key=lambda p: p[1]) for r in rows if len(r) >= 8]

    usd_rates: Dict[str, str] = {}
    sgd_rates: Dict[str, str] = {}

    if table_rows:
        # In the cropped table (width = cw):
        # USD section sits around x = 0.20*cw .. 0.42*cw (Call is first, Fixed is right after Call)
        # SGD section sits around x = 0.72*cw .. 0.88*cw
        usd_vals: List[str] = []
        sgd_vals: List[str] = []
        for r in table_rows[: len(ORDERED_TENOR_KEYS)]:
            u_cands = [p[2] for p in r if 0.24 * cw <= p[1] <= 0.36 * cw]
            s_cands = [p[2] for p in r if 0.73 * cw <= p[1] <= 0.85 * cw]
            if u_cands:
                usd_vals.append(u_cands[0])
            if s_cands:
                sgd_vals.append(s_cands[0])
        usd_rates = map_rates_to_tenors(usd_vals)
        sgd_rates = map_rates_to_tenors(sgd_vals)

    # Fallback if coordinate row grouping found too few entries
    if len(usd_rates) < 4:
        usd_fallback_crop = prep_for_ocr(img.crop((int(w * 0.42), int(h * 0.28), int(w * 0.47), int(h * 0.66))))
        fb_u = parse_valid_rates(pytesseract.image_to_string(usd_fallback_crop, config="--psm 6"))
        if len(fb_u) > len(usd_rates):
            usd_rates = map_rates_to_tenors(fb_u)

    if len(sgd_rates) < 4:
        sgd_fallback_crop = prep_for_ocr(img.crop((int(w * 0.75), int(h * 0.28), int(w * 0.80), int(h * 0.66))))
        fb_s = parse_valid_rates(pytesseract.image_to_string(sgd_fallback_crop, config="--psm 6"))
        if len(fb_s) > len(sgd_rates):
            sgd_rates = map_rates_to_tenors(fb_s)

    diag = (
        f"date_ocr={date_txt.strip()!r} | total_pts={len(points)} | "
        f"table_rows={len(table_rows)} | usd_count={len(usd_rates)} | sgd_count={len(sgd_rates)}"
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
