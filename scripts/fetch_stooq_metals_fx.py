import csv
import io
import re
import time
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


STOOQ_CSV_URL = "https://stooq.com/q/d/l/"

OUTPUT_HEADERS = [
    "Date",
    "Open",
    "High",
    "Low",
    "Close",
]

SINGAPORE_TIMEZONE = ZoneInfo("Asia/Singapore")
METALS_START_DATE = date(1944, 7, 1)

MAX_DOWNLOAD_ATTEMPTS = 3
DOWNLOAD_RETRY_SECONDS = 5


@dataclass(frozen=True)
class DatasetConfig:
    name: str
    ticker: str
    output_path: Path
    earliest_allowed_date: date | None


DATASETS = (
    DatasetConfig(
        name="Gold / USD",
        ticker="xauusd",
        output_path=Path("data/history/gold_usd.csv"),
        earliest_allowed_date=METALS_START_DATE,
    ),
    DatasetConfig(
        name="Silver / USD",
        ticker="xagusd",
        output_path=Path("data/history/silver_usd.csv"),
        earliest_allowed_date=METALS_START_DATE,
    ),
    DatasetConfig(
        name="U.S. Dollar Index",
        ticker="dx.f",
        output_path=Path("data/history/dollar_index.csv"),
        earliest_allowed_date=None,
    ),
)


def today_in_singapore() -> date:
    """Return the current Singapore calendar date."""
    return datetime.now(SINGAPORE_TIMEZONE).date()


def parse_iso_date(raw_value: str) -> date:
    """Parse a YYYY-MM-DD date."""
    cleaned = raw_value.strip()
    return datetime.strptime(cleaned, "%Y-%m-%d").date()


def parse_decimal(raw_value: str, field_name: str) -> str:
    """
    Parse and normalize an OHLC value without imposing
    unnecessary decimal rounding.
    """
    cleaned = raw_value.strip().replace(",", "")

    try:
        value = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(
            f"Invalid {field_name} value: {raw_value!r}"
        ) from exc

    if not value.is_finite() or value <= 0:
        raise ValueError(
            f"{field_name} must be a positive finite number: "
            f"{raw_value!r}"
        )

    normalized = format(value, "f")

    if "." in normalized:
        normalized = normalized.rstrip("0").rstrip(".")

    return normalized


def validate_ohlc(
    observation_date: date,
    open_value: str,
    high_value: str,
    low_value: str,
    close_value: str,
) -> None:
    """Apply basic OHLC consistency checks."""
    open_decimal = Decimal(open_value)
    high_decimal = Decimal(high_value)
    low_decimal = Decimal(low_value)
    close_decimal = Decimal(close_value)

    if high_decimal < low_decimal:
        raise ValueError(
            f"{observation_date}: High is below Low."
        )

    if high_decimal < open_decimal:
        raise ValueError(
            f"{observation_date}: High is below Open."
        )

    if high_decimal < close_decimal:
        raise ValueError(
            f"{observation_date}: High is below Close."
        )

    if low_decimal > open_decimal:
        raise ValueError(
            f"{observation_date}: Low is above Open."
        )

    if low_decimal > close_decimal:
        raise ValueError(
            f"{observation_date}: Low is above Close."
        )


def build_stooq_url(
    ticker: str,
    start_date: date | None,
    end_date: date,
) -> str:
    """Build the Stooq daily CSV URL."""
    query = {
        "s": ticker,
        "i": "d",
        "d2": end_date.strftime("%Y%m%d"),
    }

    if start_date is not None:
        query["d1"] = start_date.strftime("%Y%m%d")

    return f"{STOOQ_CSV_URL}?{urlencode(query)}"


def download_stooq_csv(
    config: DatasetConfig,
    end_date: date,
) -> str:
    """Download daily CSV data from Stooq with retries."""
    url = build_stooq_url(
        ticker=config.ticker,
        start_date=config.earliest_allowed_date,
        end_date=end_date,
    )

    request = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 "
                "(Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 "
                "(KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "text/csv,text/plain,*/*",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )

    last_error = None

    for attempt in range(
        1,
        MAX_DOWNLOAD_ATTEMPTS + 1,
    ):
        try:
            with urlopen(
                request,
                timeout=60,
            ) as response:
                content = response.read().decode(
                    "utf-8-sig",
                    errors="replace",
                )

            print(
                f"{config.name}: downloaded "
                f"{len(content):,} characters from Stooq."
            )

            return content

        except (
            HTTPError,
            URLError,
            TimeoutError,
        ) as exc:
            last_error = exc

            if attempt < MAX_DOWNLOAD_ATTEMPTS:
                print(
                    f"{config.name}: download attempt "
                    f"{attempt}/{MAX_DOWNLOAD_ATTEMPTS} "
                    f"failed: {exc}. Retrying..."
                )
                time.sleep(DOWNLOAD_RETRY_SECONDS)

    raise RuntimeError(
        f"{config.name}: Stooq download failed after "
        f"{MAX_DOWNLOAD_ATTEMPTS} attempts."
    ) from last_error


def reject_non_csv_response(
    config: DatasetConfig,
    content: str,
) -> None:
    """Reject an HTML, authorization or empty Stooq response."""
    stripped = content.lstrip()

    if not stripped:
        raise RuntimeError(
            f"{config.name}: Stooq returned an empty response."
        )

    lower_content = stripped.lower()

    if (
        lower_content.startswith("<!doctype html")
        or lower_content.startswith("<html")
        or "<body" in lower_content[:1000]
    ):
        raise RuntimeError(
            f"{config.name}: Stooq returned HTML instead of "
            "CSV. Direct automated CSV access may have been "
            "blocked."
        )

    if (
        "rewrite the above code" in lower_content
        or "authorization" in lower_content
        or "captcha" in lower_content
    ):
        raise RuntimeError(
            f"{config.name}: Stooq returned an interactive "
            "authorization page instead of CSV."
        )


def parse_stooq_csv(
    config: DatasetConfig,
    content: str,
    today_sgt: date,
) -> dict[date, tuple[str, str, str, str]]:
    """Parse and validate completed daily Stooq observations."""
    reject_non_csv_response(config, content)

    reader = csv.DictReader(io.StringIO(content))

    if reader.fieldnames is None:
        raise RuntimeError(
            f"{config.name}: Stooq CSV has no header."
        )

    normalized_headers = {
        header.strip().lower(): header
        for header in reader.fieldnames
        if header is not None
    }

    required_headers = {
        "date",
        "open",
        "high",
        "low",
        "close",
    }

    missing_headers = (
        required_headers - set(normalized_headers)
    )

    if missing_headers:
        raise RuntimeError(
            f"{config.name}: Stooq CSV is missing columns: "
            f"{sorted(missing_headers)}. "
            f"Received headers: {reader.fieldnames}"
        )

    observations: dict[
        date,
        tuple[str, str, str, str],
    ] = {}

    current_date_rows_excluded = 0

    for row_number, row in enumerate(
        reader,
        start=2,
    ):
        try:
            observation_date = parse_iso_date(
                row[normalized_headers["date"]]
            )

            # Never store the current Singapore date because
            # its OHLC bar may still be changing.
            if observation_date == today_sgt:
                current_date_rows_excluded += 1
                continue

            if observation_date > today_sgt:
                raise ValueError(
                    f"future-dated row {observation_date}"
                )

            if (
                config.earliest_allowed_date is not None
                and observation_date
                < config.earliest_allowed_date
            ):
                continue

            open_value = parse_decimal(
                row[normalized_headers["open"]],
                "Open",
            )
            high_value = parse_decimal(
                row[normalized_headers["high"]],
                "High",
            )
            low_value = parse_decimal(
                row[normalized_headers["low"]],
                "Low",
            )
            close_value = parse_decimal(
                row[normalized_headers["close"]],
                "Close",
            )

            validate_ohlc(
                observation_date=observation_date,
                open_value=open_value,
                high_value=high_value,
                low_value=low_value,
                close_value=close_value,
            )

        except (
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            raise RuntimeError(
                f"{config.name}: invalid Stooq row "
                f"{row_number}: {row}. Error: {exc}"
            ) from exc

        if observation_date in observations:
            raise RuntimeError(
                f"{config.name}: duplicate Stooq date "
                f"{observation_date}."
            )

        observations[observation_date] = (
            open_value,
            high_value,
            low_value,
            close_value,
        )

    if not observations:
        raise RuntimeError(
            f"{config.name}: no completed observations "
            "remained after validation."
        )

    print(
        f"{config.name}: excluded "
        f"{current_date_rows_excluded} current-SGT-date "
        "row(s)."
    )

    return observations


def load_existing_history(
    config: DatasetConfig,
) -> dict[date, tuple[str, str, str, str]]:
    """Load the existing output CSV, if it exists."""
    existing: dict[
        date,
        tuple[str, str, str, str],
    ] = {}

    if not config.output_path.exists():
        return existing

    with config.output_path.open(
        "r",
        newline="",
        encoding="utf-8-sig",
    ) as csv_file:
        reader = csv.DictReader(csv_file)

        if reader.fieldnames != OUTPUT_HEADERS:
            raise RuntimeError(
                f"{config.name}: unexpected existing CSV "
                f"header. Expected {OUTPUT_HEADERS}, found "
                f"{reader.fieldnames}."
            )

        for row_number, row in enumerate(
            reader,
            start=2,
        ):
            try:
                observation_date = parse_iso_date(
                    row["Date"]
                )
                open_value = parse_decimal(
                    row["Open"],
                    "Open",
                )
                high_value = parse_decimal(
                    row["High"],
                    "High",
                )
                low_value = parse_decimal(
                    row["Low"],
                    "Low",
                )
                close_value = parse_decimal(
                    row["Close"],
                    "Close",
                )

                validate_ohlc(
                    observation_date=observation_date,
                    open_value=open_value,
                    high_value=high_value,
                    low_value=low_value,
                    close_value=close_value,
                )

            except (
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                raise RuntimeError(
                    f"{config.name}: invalid existing row "
                    f"{row_number}: {row}. Error: {exc}"
                ) from exc

            if observation_date in existing:
                raise RuntimeError(
                    f"{config.name}: duplicate existing "
                    f"date {observation_date}."
                )

            existing[observation_date] = (
                open_value,
                high_value,
                low_value,
                close_value,
            )

    return existing


def merge_history(
    config: DatasetConfig,
    existing: dict[
        date,
        tuple[str, str, str, str],
    ],
    fetched: dict[
        date,
        tuple[str, str, str, str],
    ],
) -> tuple[
    dict[date, tuple[str, str, str, str]],
    int,
    int,
    list[date],
]:
    """
    Bootstrap full history on the first run.

    On later runs:
    - add all dates newer than the existing maximum date;
    - deliberately re-check and update the latest two completed
      Stooq observations;
    - preserve older stored observations unchanged.
    """
    fetched_dates = sorted(fetched)

    if len(fetched_dates) < 2:
        raise RuntimeError(
            f"{config.name}: fewer than two completed "
            "Stooq observations were retrieved."
        )

    latest_two_dates = fetched_dates[-2:]

    if not existing:
        print(
            f"{config.name}: initial historical bootstrap."
        )

        return (
            fetched.copy(),
            len(fetched),
            0,
            latest_two_dates,
        )

    merged = existing.copy()
    existing_latest_date = max(existing)

    new_dates = [
        observation_date
        for observation_date in fetched_dates
        if observation_date > existing_latest_date
    ]

    dates_to_process = set(new_dates)
    dates_to_process.update(latest_two_dates)

    added_count = 0
    revised_count = 0

    for observation_date in sorted(dates_to_process):
        fetched_values = fetched[observation_date]

        if observation_date not in merged:
            merged[observation_date] = fetched_values
            added_count += 1

        elif merged[observation_date] != fetched_valuesues:
            print(
                f"{config.name}: revising "
                f"{observation_date}; "
                f"stored={merged[observation_date]}, "
                f"Stooq={fetched_values}"
            )
            merged[observation_date] = fetched_values
            revised_count += 1

    return (
        merged,
        added_count,
        revised_count,
        latest_two_dates,
    )


def build_csv_text(
    observations: dict[
        date,
        tuple[str, str, str, str],
    ],
) -> str:
    """Build deterministic date-ascending CSV content."""
    output = io.StringIO(newline="")
    writer = csv.writer       output,
        lineterminator="\n",
    )

    writer.writerow(OUTPUT_HEADERS)

    for observation_date in sorted(observations):
        (
            open_value,
            high_value,
            low_value,
            close_value,
        ) = observations[observation_date]

        writer.writerow(
            [
                observation_date.isoformat(),
                open_value,
                high_value,
                low_value,
                close_value,
            ]
        )

    return output.getvalue()


def read_existing_text(
    output_path: Path,
) -> str | None:
    """Read existing CSV content with normalized line endings."""
    if not output_path.exists():
        return None

    return output_path.read_text(
        encoding="utf-8-sig",
    ).replace("\r\n", "\n")


def write_if_changed(
    config: DatasetConfig,
    observations: dict[
        date,
        tuple[str, str, str, str],
    ],
) -> bool:
    """Atomically write the CSV only when content changed."""
    new_text = build_csv_text(observations)
    old_text = read_existing_text(
        config.output_path
    )

    if new_text == old_text:
        print(
            f"{config.name}: no change to output CSV."
        )
        return False

    config.output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = (
        config.output_path.with_suffix(".tmp")
    )

    try:
        temporary_path.write_text(
            new_text,
            encoding="utf-8",
            newline="",
        )
        temporary_path.replace(
            config.output_path
        )
    finally:
        if temporary_path.exists():
            temporary_path.unlink()

    print(
        f"{config.name}: updated "
        f"{config.output_path}."
    )

    return True


def process_dataset(
    config: DatasetConfig,
    today_sgt: date,
) -> None:
    """Retrieve, validate, merge and write one dataset."""
    print("")
    print("=" * 72)
    print(
        f"Processing {config.name} "
        f"({config.ticker.upper()})"
    )
    print("=" * 72)

    content = download_stooq_csv(
        config=config,
        end_date=today_sgt,
    )

    fetched = parse_stooq_csv(
        config=config,
        content=content,
        today_sgt=today_sgt,
    )

    existing = load_existing_history(config)

    (
        merged,
        added_count,
        revised_count,
        latest_two_dates,
    ) = merge_history(
        config=config,
        existing=existing,
        fetched=fetched,
    )

    fetched_oldest = min(fetched)
    fetched_latest = max(fetched)

    print(
        f"{config.name}: fetched completed rows: "
        f"{len(fetched):,}"
    )
    print(
        f"{config.name}: fetched range: "
        f"{fetched_oldest} to {fetched_latest}"
    )
    print(
        f"{config.name}: existing rows: "
        f"{len(existing):,}"
    )
    print(
        f"{config.name}: latest two completed "
        f"Stooq dates checked: "
        f"{latest_two_dates[0]}, "
        f"{latest_two_dates[1]}"
    )
    print(
        f"{config.name}: new dates added: "
        f"{added_count}"
    )
    print(
        f"{config.name}: recent dates revised: "
        f"{revised_count}"
    )
    print(
        f"{config.name}: final rows: "
        f"{len(merged):,}"
    )
    print(
        f"{config.name}: final range: "
        f"{min(merged)} to {max(merged)}"
    )

    if (
        config.earliest_allowed_date is not None
        and min(merged)
        < config.earliest_allowed_date
    ):
        raise RuntimeError(
            f"{config.name}: final history begins before "
            f"the required boundary "
            f"{config.earliest_allowed_date}."
        )

    write_if_changed(
        config=config,
        observations=merged,
    )


def main() -> None:
    today_sgt = today_in_singapore()

    print(
        f"Singapore calendar date: {today_sgt}"
    )
    print(
        "Current-SGT-date Stooq rows will be excluded."
    )

    failures: list[str] = []

    for config in DATASETS:
        try:
            process_dataset(
                config=config,
                today_sgt=today_sgt,
            )
        except Exception as exc:
            failures.append(
                f"{config.name}: {exc}"
            )
            print(
                f"ERROR processing {config.name}: {exc}"
            )

    if failures:
        failure_text = "\n".join(
            f"- {failure}"
            for failure in failures
        )

        raise RuntimeError(
            "One or more Stooq datasets failed:\n"
            f"{failure_text}"
        )

    print("")
    print(
        "All Stooq metals and dollar-index "
        "datasets completed successfully."
    )


if __name__ == "__main__":
    main()
