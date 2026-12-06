import csv
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from bs4 import BeautifulSoup


URL = "https://www.mas.gov.sg/statistics/exchange-rates/s$neer"
OUT_PATH = Path("data/history/sneer.csv")

HEADERS = ["Week_Ending", "SNEER_Index"]

MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 5

# Deliberately broad validation range.
# This is intended to catch obvious parsing failures rather than forecast S$NEER.
MIN_VALID_INDEX = 50.0
MAX_VALID_INDEX = 250.0


def parse_mas_date(raw_date: str) -> datetime:
    """Convert a MAS date string into a datetime object."""
    cleaned = re.sub(r"\s+", " ", raw_date.strip())

    for fmt in ("%d %b %Y", "%d-%b-%y", "%d %B %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue

    raise ValueError(f"Unrecognized date format: {raw_date!r}")


def format_date(dt: datetime) -> str:
    """Store dates in ISO YYYY-MM-DD format."""
    return dt.strftime("%Y-%m-%d")


def fetch_html() -> str:
    """Download the MAS S$NEER page with simple retry handling."""
    req = Request(
        URL,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        },
    )

    last_error = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urlopen(req, timeout=30) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except (HTTPError, URLError, TimeoutError) as exc:
            last_error = exc

            if attempt < MAX_RETRIES:
                print(
                    f"MAS request failed on attempt {attempt}/{MAX_RETRIES}: "
                    f"{exc}. Retrying..."
                )
                time.sleep(RETRY_DELAY_SECONDS)

    raise RuntimeError(
        f"Unable to retrieve MAS S$NEER page after {MAX_RETRIES} attempts."
    ) from last_error


def parse_rows_from_html(html: str) -> dict[datetime, str]:
    """Extract S$NEER weekly observations from the MAS HTML table."""
    soup = BeautifulSoup(html, "html.parser")
    rows: dict[datetime, str] = {}

    for tr in soup.select("table tr"):
        cells = [
            cell.get_text(" ", strip=True)
            for cell in tr.find_all(["td", "th"])
        ]

        if len(cells) < 2:
            continue

        date_cell = cells[0]
        value_cell = cells[1]

        try:
            dt = parse_mas_date(date_cell)
            value = float(value_cell.replace(",", "").strip())

            if not MIN_VALID_INDEX <= value <= MAX_VALID_INDEX:
                raise ValueError(
                    f"S$NEER value outside validation range: {value}"
                )

            rows[dt] = f"{value:.2f}"

        except ValueError:
            # Expected for headings and other non-data rows.
            continue

    return rows


def load_existing_history() -> dict[datetime, str]:
    """Load the existing historical CSV if it already exists."""
    existing: dict[datetime, str] = {}

    if not OUT_PATH.exists():
        return existing

    with OUT_PATH.open("r", newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)

        if reader.fieldnames != HEADERS:
            raise RuntimeError(
                f"Unexpected header in {OUT_PATH}. "
                f"Expected {HEADERS}, found {reader.fieldnames}."
            )

        for row in reader:
            dt = parse_mas_date(row["Week_Ending"])
            value = float(row["SNEER_Index"])

            if not MIN_VALID_INDEX <= value <= MAX_VALID_INDEX:
                raise RuntimeError(
                    f"Existing S$NEER value outside validation range "
                    f"for {row['Week_Ending']}: {value}"
                )

            if dt in existing:
                raise RuntimeError(
                    f"Duplicate date found in existing history: "
                    f"{format_date(dt)}"
                )

            existing[dt] = f"{value:.2f}"

    return existing


def validate_fetched_rows(rows: dict[datetime, str]) -> None:
    """Perform basic sanity checks before touching the historical file."""
    if not rows:
        raise RuntimeError(
            "No S$NEER rows were found on the MAS page. "
            "The page structure may have changed or automated access "
            "may have failed."
        )

    newest_date = max(rows)

    # S$NEER is published weekly. A generous freshness window prevents
    # false failures around holidays while still detecting stale parsing.
    today = datetime.now(timezone.utc).date()

    if newest_date.date() < today - timedelta(days=21):
        raise RuntimeError(
            f"Newest retrieved S$NEER observation is {format_date(newest_date)}, "
            "which is more than 21 days old. Stopping to avoid writing "
            "potentially stale or incorrectly parsed data."
        )


def build_csv_content(history: dict[datetime, str]) -> str:
    """Build deterministic CSV content in newest-first order."""
    import io

    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")

    writer.writerow(HEADERS)

    for dt in sorted(history.keys(), reverse=True):
        writer.writerow([format_date(dt), history[dt]])

    return buffer.getvalue()


def read_existing_content() -> str | None:
    """Read existing CSV content with normalized text handling."""
    if not OUT_PATH.exists():
        return None

    return OUT_PATH.read_text(encoding="utf-8-sig")


def main() -> None:
    html = fetch_html()
    fetched = parse_rows_from_html(html)
    validate_fetched_rows(fetched)

    existing = load_existing_history()

    existing_dates = set(existing)
    fetched_dates = set(fetched)

    new_dates = fetched_dates - existing_dates

    updated_dates = {
        dt
        for dt in fetched_dates & existing_dates
        if fetched[dt] != existing[dt]
    }

    combined = existing.copy()

    # MAS is authoritative for dates currently available on its page.
    combined.update(fetched)

    if len(combined) < len(existing):
        raise RuntimeError(
            "Combined S$NEER history is unexpectedly smaller than "
            "the existing history. No file was written."
        )

    new_content = build_csv_content(combined)
    old_content = read_existing_content()

    print(f"Rows retrieved from MAS: {len(fetched)}")
    print(f"Existing historical rows: {len(existing)}")
    print(f"New dates added: {len(new_dates)}")
    print(f"Existing dates updated: {len(updated_dates)}")
    print(f"Final historical rows: {len(combined)}")

    if old_content == new_content:
        print("No change to S$NEER history.")
        return

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)

    temp_path = OUT_PATH.with_suffix(".tmp")

    try:
        temp_path.write_text(new_content, encoding="utf-8", newline="")
        temp_path.replace(OUT_PATH)
    finally:
        if temp_path.exists():
            temp_path.unlink()

    print(f"Updated {OUT_PATH}")


if __name__ == "__main__":
    main()
