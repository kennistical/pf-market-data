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


def render_first_page(pdf_path: Path, scale: float = 2.5) -> Optional[Image.Image]:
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
    return query_date_str, True


def ocr_clean(img: Image.Image, psm: int = 6) -> str:
    gray = ImageOps.grayscale(img)
    boosted = ImageEnhance.Contrast(gray).enhance(1.3)
    try:
        txt = pytesseract.image_to_string(boosted, config=f"--psm {psm}")
    except Exception:
        txt = ""
    return re.sub(r"(\d),(\d{2})\b", r"\1.\2", txt)


def parse_cell_rate(raw: str) -> Optional[str]:
    txt = (raw or "").strip().replace(",", ".")
    m = re.search(r"\b(\d{1,2}\.\d{2})\b", txt)
    if m:
        val = float(m.group(1))
        if 0.10 <= val <= 25.0:
            return f"{val:.2f}%"
    digits_only = re.sub(r"[^0-9]", "", txt)
    if len(digits_only) == 3:
        val = float(f"{digits_only[0]}.{digits_only[1:]}")
        if 0.10 <= val <= 25.0:
            return f"{val:.2f}%"
    return None


def ocr_cell_value(cell_img: Image.Image) -> Optional[str]:
    gray = ImageOps.grayscale(cell_img)
    scaled = ImageEnhance.Contrast(gray).enhance(1.6).resize(
        (max(1, gray.width * 3), max(1, gray.height * 3)),
        Image.Resampling.LANCZOS,
    )
    for psm in (7, 6):
        try:
            out = pytesseract.image_to_string(scaled, config=f"--psm {psm}")
        except Exception:
            out = ""
        parsed = parse_cell_rate(out)
        if parsed is not None:
            return parsed
    return None


def detect_table_bounds(img: Image.Image) -> Tuple[float, float, Optional[float], Optional[float]]:
    """Return (y_top_frac, y_bot_frac, usd_fixed_x_frac, sgd_fixed_x_frac)."""
    w, h = img.size
    full_gray = ImageOps.grayscale(img)
    try:
        data = pytesseract.image_to_data(full_gray, config="--psm 6", output_type=pytesseract.Output.DICT)
    except Exception:
        return 0.285, 0.648, None, None

    words = []
    for i in range(len(data["text"])):
        tok = (data["text"][i] or "").strip()
        if not tok:
            continue
        x = int(data["left"][i])
        y = int(data["top"][i])
        ww = int(data["width"][i])
        hh = int(data["height"][i])
        words.append(
            {
                "text": tok,
                "lower": tok.lower(),
                "cx": (x + ww / 2.0) / float(w),
                "cy": (y + hh / 2.0) / float(h),
            }
        )

    overnight_y = [wd["cy"] for wd in words if wd["lower"] == "overnight" and wd["cx"] < 0.40]
    year_y = [wd["cy"] for wd in words if wd["lower"] == "year" and wd["cx"] < 0.40]

    y_top = (min(overnight_y) - 0.008) if overnight_y else 0.285
    y_bot = (max(year_y) + 0.008) if year_y else 0.648
    if y_bot <= y_top + 0.15:
        y_top, y_bot = 0.285, 0.648

    usd_hdr = next((wd for wd in words if wd["lower"] == "usd" and 0.35 <= wd["cx"] <= 0.55), None)
    sgd_hdr = next((wd for wd in words if wd["lower"] == "sgd" and 0.68 <= wd["cx"] <= 0.88), None)
    fixed_hdrs = [wd for wd in words if wd["lower"] == "fixed"]

    usd_fx: Optional[float] = None
    if usd_hdr:
        near_f = [f["cx"] for f in fixed_hdrs if 0.0 <= (f["cx"] - usd_hdr["cx"]) <= 0.08]
        usd_fx = min(near_f) if near_f else (usd_hdr["cx"] + 0.032)

    sgd_fx: Optional[float] = None
    if sgd_hdr:
        near_f = [f["cx"] for f in fixed_hdrs if -0.04 <= (f["cx"] - sgd_hdr["cx"]) <= 0.04]
        sgd_fx = min(near_f, key=lambda c: abs(c - sgd_hdr["cx"])) if near_f else (sgd_hdr["cx"] - 0.008)

    return y_top, y_bot, usd_fx, sgd_fx


def slice_column_rates(
    img: Image.Image,
    center_x_frac: float,
    half_width_frac: float,
    y_top_frac: float,
    y_bot_frac: float,
) -> Tuple[Dict[str, str], List[str]]:
    w, h = img.size
    num_rows = len(ORDERED_TENOR_KEYS)
    x0 = max(0, int(w * (center_x_frac - half_width_frac)))
    x1 = min(w, int(w * (center_x_frac + half_width_frac)))
    y0 = max(0, int(h * y_top_frac))
    y1 = min(h, int(h * y_bot_frac))
    row_h = (y1 - y0) / float(num_rows)

    rates: Dict[str, str] = {}
    dbg: List[str] = []
    for idx, tenor_key in enumerate(ORDERED_TENOR_KEYS):
        ry0 = int(y0 + idx * row_h + row_h * 0.14)
        ry1 = int(y0 + (idx + 1) * row_h - row_h * 0.14)
        val = ocr_cell_value(img.crop((x0, ry0, x1, ry1)))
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
    w, h = img.size

    # Date detection across header area first, then full page
    header_crop = img.crop((int(w * 0.25), int(h * 0.15), int(w * 0.95), int(h * 0.30)))
    header_txt = ocr_clean(header_crop, psm=6)
    rate_date, used_query_date = extract_rate_date(header_txt, query_date_str)
    if used_query_date:
        full_txt = ocr_clean(img, psm=6)
        rate_date, used_query_date = extract_rate_date(full_txt, query_date_str)

    y_top, y_bot, usd_fx, sgd_fx = detect_table_bounds(img)

    usd_candidates_x = [usd_fx] if usd_fx is not None else []
    usd_candidates_x.extend([0.438, 0.432, 0.445])

    sgd_candidates_x = [sgd_fx] if sgd_fx is not None else []
    sgd_candidates_x.extend([0.768, 0.762, 0.774])

    best_usd: Dict[str, str] = {}
    best_usd_dbg: List[str] = []
    used_usd_x: Optional[float] = None
    for cx in usd_candidates_x:
        r_map, dbg = slice_column_rates(img, cx, 0.022, y_top, y_bot)
        if len(r_map) > len(best_usd):
            best_usd = r_map
            best_usd_dbg = dbg
            used_usd_x = cx
        if len(best_usd) >= 14:
            break

    best_sgd: Dict[str, str] = {}
    best_sgd_dbg: List[str] = []
    used_sgd_x: Optional[float] = None
    for cx in sgd_candidates_x:
        r_map, dbg = slice_column_rates(img, cx, 0.022, y_top, y_bot)
        if len(r_map) > len(best_sgd):
            best_sgd = r_map
            best_sgd_dbg = dbg
            used_sgd_x = cx
        if len(best_sgd) >= 14:
            break

    diag = (
        f"y_bounds=({y_top:.3f},{y_bot:.3f}) | "
        f"usd_x={used_usd_x} (count={len(best_usd)}) | "
        f"sgd_x={used_sgd_x} (count={len(best_sgd)}) | "
        f"usd={best_usd_dbg} | sgd={best_sgd_dbg}"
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
        img = render_first_page(pdf_path, scale=2.5)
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
