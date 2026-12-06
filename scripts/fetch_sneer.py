import csv
import re
from datetime import datetime
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


SOURCE_URL = "https://www.mas.gov.sg/statistics/exchange-rates/s$neer"
OUT_PATH = Path("data/history/sneer.csv")

DEBUG_DIR = Path("/tmp/sneer-debug")
DEBUG_HTML = DEBUG_DIR / "mas_sneer_page.html"
DEBUG_SCREENSHOT = DEBUG_DIR / "mas_sneer_page.png"

HEADERS = ["Week_Ending", "SNEER_Index"]

MIN_VALID_INDEX = 50.0
MAX_VALID_INDEX = 250.0

PAGE_TIMEOUT_MS = 60_000
TABLE_TIMEOUT_MS = 30_000


def parse_date(raw_date: str) -> datetime:
    """Parse a MAS or stored S$NEER date."""
    cleaned = re.sub(r"\s+", " ", raw_date.strip())

    formats = (
        "%d %b %Y",
        "%d %B %Y",
        "%Y-%m-%d",
        "%d-%b-%y",
    )

    for date_format in formats:
        try:
            return datetime.strptime(cleaned, date_format)
        except ValueError:
            continue

    raise ValueError(f"Unrecognized S$NEER date: {raw_date!r}")


def parse_value(raw_value: str) -> str:
    """Validate and format an S$NEER index value."""
    cleaned = raw_value.replace(",", "").strip()
    value = float(cleaned)

    if not MIN_VALID_INDEX <= value <= MAX_VALID_INDEX:
        raise ValueError(
            f"S$NEER value {value} is outside the validation range "
            f"{MIN_VALID_INDEX} to {MAX_VALID_INDEX}."
        )

    return f"{value:.2f}"


def save_debug_files(page) -> None:
    """Save diagnostic files when the MAS page cannot be parsed."""
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)

    try:
        DEBUG_HTML.write_text(page.content(), encoding="utf-8")
        print(f"Saved diagnostic HTML to {DEBUG_HTML}")
    except Exception as exc:
        print(f"Could not save diagnostic HTML: {exc}")

    try:
        page.screenshot(path=str(DEBUG_SCREENSHOT), full_page=True)
        print(f"Saved diagnostic screenshot to {DEBUG_SCREENSHOT}")
    except Exception as exc:
        print(f"Could not save diagnostic screenshot: {exc}")


def extract_rows_from_table(page) -> dict[datetime, str]:
    """Extract S$NEER records from rendered HTML table rows."""
    observations: dict[datetime, str] = {}

    table_rows = page.locator("table tr")

    try:
        table_rows.first.wait_for(
            state="attached",
            timeout=TABLE_TIMEOUT_MS,
        )
    except PlaywrightTimeoutError:
        return observations

    for row_number in range(table_rows.count()):
        row = table_rows.nth(row_number)
        cells = row.locator("th, td")

        if cells.count() < 2:
            continue

        date_text = cells.nth(0).inner_text().strip()
        value_text = cells.nth(1).inner_text().strip()

        try:
            observation_date = parse_date(date_text)
            observation_value = parse_value(value_text)
        except ValueError:
            continue

        observations[observation_date] = observation_value

    return observations


def extract_rows_from_page_text(page) -> dict[datetime, str]:
    """
    Fallback parser for cases where MAS renders the values visibly but not
    inside conventional table elements.
    """
    observations: dict[datetime, str] = {}

    body_text = page.locator("body").inner_text()

    pattern = re.compile(
        r"\b(\d{1,2}\s+"
        r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
        r"\s+\d{4})\b"
        r"\s+"
        r"(\d{2,3}(?:\.\d+)?)\b",
        flags=re.IGNORECASE,
    )

    for match in pattern.finditer(body_text):
        date_text = match.group(1)
        value_text = match.group(2)

        try:
            observation_date = parse_date(date_text)
            observation_value = parse_value(value_text)
        except ValueError:
            continue

        observations[observation_date] = observation_value

    return observations


def fetch_current_observations() -> dict[datetime, str]:
    """Load the MAS page in Chromium and extract its rendered S$NEER data."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=[
                "--disable-dev-shm-usage",
                "--no-sandbox",
            ],
        )

        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="en-SG",
            timezone_id="Asia/Singapore",
            viewport={"width": 1440, "height": 1200},
        )

        page = context.new_page()
        page.set_default_timeout(PAGE_TIMEOUT_MS)

        try:
            response = page.goto(
                SOURCE_URL,
                wait_until="domcontentloaded",
                timeout=PAGE_TIMEOUT_MS,
            )

            if response is None:
                raise RuntimeError(
                    "Chromium did not receive a response from the MAS page."
                )

            print(f"MAS page HTTP status: {response.status}")

            if response.status >= 400:
                raise RuntimeError(
                    f"MAS page returned HTTP status {response.status}."
                )

            try:
                page.wait_for_load_state(
                    "networkidle",
                    timeout=30_000,
                )
            except PlaywrightTimeoutError:
                print(
                    "MAS page did not reach network-idle state within "
                    "30 seconds; continuing with rendered content."
                )

            observations = extract_rows_from_table(page)

            if observations:
                print("S$NEER rows extracted from rendered table.")
            else:
                print(
                    "No conventional table rows found; "
                    "trying rendered page-text fallback."
                )
                observations = extract_rows_from_page_text(page)

            if not observations:
                save_debug_files(page)
                raise RuntimeError(
                    "No S$NEER observations could be extracted from the "
                    "rendered MAS page. Diagnostic files were saved."
                )

            return observations

        except Exception:
            save_debug_files(page)
            raise

        finally:
            context.close()
            browser.close()


def load_existing_history() -> dict[datetime, str]:
    """Load existing S$NEER history, if the file already exists."""
    observations: dict[datetime, str] = {}

    if not OUT_PATH.exists():
        return observations

    with OUT_PATH.open(
        "r",
        newline="",
        encoding="utf-8-sig",
    ) as csv_file:
        reader = csv.DictReader(csv_file)

        if reader.fieldnames != HEADERS:
            raise RuntimeError(
                f"Unexpected header in {OUT_PATH}. "
                f"Expected {HEADERS}, found {reader.fieldnames}."
            )

        for row in reader:
            observation_date = parse_date(row["Week_Ending"])
            observation_value = parse_value(row["SNEER_Index"])

            if observation_date in observations:
                raise RuntimeError(
                    "Duplicate date found in existing S$NEER history: "
                    f"{observation_date.strftime('%Y-%m-%d')}"
                )

            observations[observation_date] = observation_value

    return observations


def validate_fetched_observations(
    observations: dict[datetime, str],
) -> None:
    """Validate the rendered observations before updating history."""
    if not observations:
        raise RuntimeError("No S$NEER observations were retrieved.")

    newest_date = max(observations)
    oldest_date = min(observations)

    if len(observations) < 4:
        raise RuntimeError(
            "Fewer than four S$NEER observations were retrieved. "
            "This is unexpectedly small for the MAS current/previous-year "
            "page, so the historical file was not changed."
        )

    print(
        "Retrieved S$NEER range: "
        f"{oldest_date.strftime('%Y-%m-%d')} to "
        f"{newest_date.strftime('%Y-%m-%d')}"
    )


def build_csv_text(observations: dict[datetime, str]) -> str:
    """Create deterministic newest-first CSV content."""
    import io

    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")

    writer.writerow(HEADERS)

    for observation_date in sorted(observations, reverse=True):
        writer.writerow(
            [
                observation_date.strftime("%Y-%m-%d"),
                observations[observation_date],
            ]
        )

    return output.getvalue()


def read_existing_csv_text() -> str | None:
    """Read and normalize existing CSV text for change comparison."""
    if not OUT_PATH.exists():
        return None

    return OUT_PATH.read_text(
        encoding="utf-8-sig",
    ).replace("\r\n", "\n")


def write_history_if_changed(
    observations: dict[datetime, str],
) -> bool:
    """Write the merged history only when its content has changed."""
    new_text = build_csv_text(observations)
    old_text = read_existing_csv_text()

    if old_text == new_text:
        print("No change to S$NEER history.")
        return False

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)

    temporary_path = OUT_PATH.with_suffix(".tmp")

    try:
        temporary_path.write_text(
            new_text,
            encoding="utf-8",
            newline="",
        )
        temporary_path.replace(OUT_PATH)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()

    print(f"Updated {OUT_PATH}")
    return True


def main() -> None:
    fetched = fetch_current_observations()
    validate_fetched_observations(fetched)

    existing = load_existing_history()

    existing_dates = set(existing)
    fetched_dates = set(fetched)

    new_dates = fetched_dates - existing_dates

    revised_dates = {
        observation_date
        for observation_date in fetched_dates & existing_dates
        if fetched[observation_date] != existing[observation_date]
    }

    merged = existing.copy()

    # MAS is authoritative for dates currently published on its page.
    merged.update(fetched)

    if len(merged) < len(existing):
        raise RuntimeError(
            "Merged S$NEER history is unexpectedly smaller than the "
            "existing dataset. No file was written."
        )

    print(f"Rows retrieved from MAS: {len(fetched)}")
    print(f"Existing historical rows: {len(existing)}")
    print(f"New dates added: {len(new_dates)}")
    print(f"Existing dates revised by MAS: {len(revised_dates)}")
    print(f"Final historical rows: {len(merged)}")

    write_history_if_changed(merged)


if __name__ == "__main__":
    main()
