import csv
import io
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
HEADERS = ["Date", "Open", "High", "Low", "Close"]

SGT = ZoneInfo("Asia/Singapore")
METALS_START_DATE = date(1944, 7, 1)

MAX_ATTEMPTS = 3
RETRY_SECONDS = 5


@dataclass(frozen=True)
class Dataset:
    name: str
    ticker: str
    output_path: Path
    start_date: date | None


DATASETS = (
    Dataset(
        "Gold / USD",
        "xauusd",
        Path("data/history/gold_usd.csv"),
        METALS_START_DATE,
    ),
    Dataset(
        "Silver / USD",
        "xagusd",
        Path("data/history/silver_usd.csv"),
        METALS_START_DATE,
    ),
    Dataset(
        "U.S. Dollar Index",
        "dx.f",
        Path("data/history/dollar_index.csv"),
        None,
    ),
)


def today_sgt() -> date:
    return datetime.now(SGT).date()


def parse_date(value: str) -> date:
    return datetime.strptime(
        value.strip(),
        "%Y-%m-%d",
    ).date()


def parse_number(
    value: str,
    field: str,
) -> str:
    cleaned = value.strip().replace(",", "")

    try:
        number = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(
            f"Invalid {field}: {value!r}"
        ) from exc

    if not number.is_finite() or number <= 0:
        raise ValueError(
            f"{field} must be positive and finite: "
            f"{value!r}"
        )

    text = format(number, "f")

    if "." in text:
        text = text.rstrip("0").rstrip(".")

    return text


def validate_ohlc(
    day: date,
    values: tuple[str, str, str, str],
) -> None:
    open_value = Decimal(values[0])
    high_value = Decimal(values[1])
    low_value = Decimal(values[2])
    close_value = Decimal(values[3])

    if high_value < max(
        open_value,
        low_value,
        close_value,
    ):
        raise ValueError(
            f"{day}: High is inconsistent with OHLC values."
        )

    if low_value > min(
        open_value,
        high_value,
        close_value,
    ):
        raise ValueError(
            f"{day}: Low is inconsistent with OHLC values."
        )


def build_url(
    dataset: Dataset,
    end_date: date,
) -> str:
    query = {
        "s": dataset.ticker,
        "i": "d",
        "d2": end_date.strftime("%Y%m%d"),
    }

    if dataset.start_date is not None:
        query["d1"] = (
            dataset.start_date.strftime("%Y%m%d")
        )

    return (
        f"{STOOQ_CSV_URL}?"
        f"{urlencode(query)}"
    )


def download(
    dataset: Dataset,
    end_date: date,
) -> str:
    request = Request(
        build_url(dataset, end_date),
        headers={
            "User-Agent": (
                "Mozilla/5.0 "
                "(Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "text/csv,text/plain,*/*",
        },
    )

    last_error = None

    for attempt in range(
        1,
        MAX_ATTEMPTS + 1,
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
                f"{dataset.name}: downloaded "
                f"{len(content):,} characters."
            )

            return content

        except (
            HTTPError,
            URLError,
            TimeoutError,
        ) as exc:
            last_error = exc

            if attempt < MAX_ATTEMPTS:
                print(
                    f"{dataset.name}: attempt {attempt} "
                    f"failed: {exc}; retrying."
                )
                time.sleep(RETRY_SECONDS)

    raise RuntimeError(
        f"{dataset.name}: download failed after "
        f"{MAX_ATTEMPTS} attempts."
    ) from last_error


def reject_non_csv(
    dataset: Dataset,
    content: str,
) -> None:
    lower_content = content.lstrip().lower()

    if not lower_content:
        raise RuntimeError(
            f"{dataset.name}: Stooq returned "
            "an empty response."
        )

    if (
        lower_content.startswith("<!doctype html")
        or lower_content.startswith("<html")
        or "<body" in lower_content[:1000]
    ):
        raise RuntimeError(
            f"{dataset.name}: Stooq returned "
            "HTML instead of CSV."
        )

    if (
        "captcha" in lower_content
        or "authorization" in lower_content
        or "rewrite the above code" in lower_content
    ):
        raise RuntimeError(
            f"{dataset.name}: Stooq returned an "
            "interactive authorization page."
        )


def parse_download(
    dataset: Dataset,
    content: str,
    current_sgt_date: date,
) -> dict[
    date,
    tuple[str, str, str, str],
]:
    reject_non_csv(dataset, content)

    reader = csv.DictReader(
        io.StringIO(content)
    )

    if reader.fieldnames is None:
        raise RuntimeError(
            f"{dataset.name}: CSV has no header."
        )

    actual_headers = {
        name.strip().lower(): name
        for name in reader.fieldnames
        if name
    }

    required_headers = {
        "date",
        "open",
        "high",
        "low",
        "close",
    }

    missing_headers = (
        required_headers
        - set(actual_headers)
    )

    if missing_headers:
        raise RuntimeError(
            f"{dataset.name}: missing CSV columns "
            f"{sorted(missing_headers)}; received "
            f"{reader.fieldnames}."
        )

    observations: dict[
        date,
        tuple[str, str, str, str],
    ] = {}

    excluded_today = 0

    for row_number, row in enumerate(
        reader,
        start=2,
    ):
        try:
            observation_date = parse_date(
                row[actual_headers["date"]]
            )

            if observation_date == current_sgt_date:
                excluded_today += 1
                continue

            if observation_date > current_sgt_date:
                raise ValueError(
                    f"future date {observation_date}"
                )

            if (
                dataset.start_date is not None
                and observation_date
                < dataset.start_date
            ):
                continue

            values = (
                parse_number(
                    row[actual_headers["open"]],
                    "Open",
                ),
                parse_number(
                    row[actual_headers["high"]],
                    "High",
                ),
                parse_number(
                    row[actual_headers["low"]],
                    "Low",
                ),
                parse_number(
                    row[actual_headers["close"]],
                    "Close",
                ),
            )

            validate_ohlc(
                observation_date,
                values,
            )

        except (
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            raise RuntimeError(
                f"{dataset.name}: invalid downloaded "
                f"row {row_number}: {row}; {exc}"
            ) from exc

        if observation_date in observations:
            raise RuntimeError(
                f"{dataset.name}: duplicate downloaded "
                f"date {observation_date}."
            )

        observations[observation_date] = values

    if len(observations) < 2:
        raise RuntimeError(
            f"{dataset.name}: fewer than two "
            "completed observations were returned."
        )

    print(
        f"{dataset.name}: excluded "
        f"{excluded_today} current-SGT-date row(s)."
    )

    return observations


def load_existing(
    dataset: Dataset,
) -> dict[
    date,
    tuple[str, str, str, str],
]:
    if not dataset.output_path.exists():
        return {}

    observations: dict[
        date,
        tuple[str, str, str, str],
    ] = {}

    with dataset.output_path.open(
        "r",
        newline="",
        encoding="utf-8-sig",
    ) as handle:
        reader = csv.DictReader(handle)

        if reader.fieldnames != HEADERS:
            raise RuntimeError(
                f"{dataset.name}: expected header "
                f"{HEADERS}, found "
                f"{reader.fieldnames}."
            )

        for row_number, row in enumerate(
            reader,
            start=2,
        ):
            try:
                observation_date = parse_date(
                    row["Date"]
                )

                values = (
                    parse_number(
                        row["Open"],
                        "Open",
                    ),
                    parse_number(
                        row["High"],
                        "High",
                    ),
                    parse_number(
                        row["Low"],
                        "Low",
                    ),
                    parse_number(
                        row["Close"],
                        "Close",
                    ),
                )

                validate_ohlc(
                    observation_date,
                    values,
                )

            except (
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                raise RuntimeError(
                    f"{dataset.name}: invalid existing "
                    f"row {row_number}: {row}; {exc}"
                ) from exc

            if observation_date in observations:
                raise RuntimeError(
                    f"{dataset.name}: duplicate existing "
                    f"date {observation_date}."
                )

            observations[observation_date] = values

    return observations


def merge(
    dataset: Dataset,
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
    fetched_dates = sorted(fetched)
    latest_two_dates = fetched_dates[-2:]

    if not existing:
        return (
            fetched.copy(),
            len(fetched),
            0,
            latest_two_dates,
        )

    merged = existing.copy()
    latest_existing_date = max(existing)

    dates_to_process = {
        observation_date
        for observation_date in fetched_dates
        if observation_date
        > latest_existing_date
    }

    dates_to_process.update(
        latest_two_dates
    )

    added_count = 0
    revised_count = 0

    for observation_date in sorted(
        dates_to_process
    ):
        fetched_values = fetched[
            observation_date
        ]

        if observation_date not in merged:
            merged[observation_date] = (
                fetched_values
            )
            added_count += 1

        elif (
            merged[observation_date]
            != fetched_values
        ):
            print(
                f"{dataset.name}: revising "
                f"{observation_date}; "
                f"stored="
                f"{merged[observation_date]}, "
                f"Stooq={fetched_values}"
            )

            merged[observation_date] = (
                fetched_values
            )
            revised_count += 1

    return (
        merged,
        added_count,
        revised_count,
        latest_two_dates,
    )


def build_csv(
    observations: dict[
        date,
        tuple[str, str, str, str],
    ],
) -> str:
    output = io.StringIO(newline="")

    writer = csv.writer(
        output,
        lineterminator="\n",
    )

    writer.writerow(HEADERS)

    for observation_date in sorted(
        observations
    ):
        writer.writerow(
            [
                observation_date.isoformat(),
                *observations[observation_date],
            ]
        )

    return output.getvalue()


def write_if_changed(
    dataset: Dataset,
    observations: dict[
        date,
        tuple[str, str, str, str],
    ],
) -> bool:
    new_text = build_csv(observations)
    old_text = None

    if dataset.output_path.exists():
        old_text = (
            dataset.output_path.read_text(
                encoding="utf-8-sig",
            ).replace("\r\n", "\n")
        )

    if new_text == old_text:
        print(
            f"{dataset.name}: "
            "no change to output CSV."
        )
        return False

    dataset.output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = (
        dataset.output_path.with_suffix(
            ".tmp"
        )
    )

    try:
        temporary_path.write_text(
            new_text,
            encoding="utf-8",
            newline="",
        )
        temporary_path.replace(
            dataset.output_path
        )
    finally:
        if temporary_path.exists():
            temporary_path.unlink()

    print(
        f"{dataset.name}: updated "
        f"{dataset.output_path}."
    )

    return True


def process(
    dataset: Dataset,
    current_sgt_date: date,
) -> None:
    print("")
    print("=" * 72)
    print(
        f"Processing {dataset.name} "
        f"({dataset.ticker.upper()})"
    )
    print("=" * 72)

    content = download(
        dataset,
        current_sgt_date,
    )

    fetched = parse_download(
        dataset,
        content,
        current_sgt_date,
    )

    existing = load_existing(dataset)

    (
        merged,
        added_count,
        revised_count,
        latest_two_dates,
    ) = merge(
        dataset,
        existing,
        fetched,
    )

    print(
        f"{dataset.name}: fetched rows: "
        f"{len(fetched):,}"
    )
    print(
        f"{dataset.name}: fetched range: "
        f"{min(fetched)} to {max(fetched)}"
    )
    print(
        f"{dataset.name}: existing rows: "
        f"{len(existing):,}"
    )
    print(
        f"{dataset.name}: latest two completed "
        f"dates checked: "
        f"{latest_two_dates[0]}, "
        f"{latest_two_dates[1]}"
    )
    print(
        f"{dataset.name}: new dates added: "
        f"{added_count}"
    )
    print(
        f"{dataset.name}: recent dates revised: "
        f"{revised_count}"
    )
    print(
        f"{dataset.name}: final rows: "
        f"{len(merged):,}"
    )
    print(
        f"{dataset.name}: final range: "
        f"{min(merged)} to {max(merged)}"
    )

    write_if_changed(
        dataset,
        merged,
    )


def main() -> None:
    current_sgt_date = today_sgt()

    print(
        f"Singapore calendar date: "
        f"{current_sgt_date}"
    )
    print(
        "Current-SGT-date Stooq rows "
        "will be excluded."
    )

    failures = []

    for dataset in DATASETS:
        try:
            process(
                dataset,
                current_sgt_date,
            )
        except Exception as exc:
            failures.append(
                f"{dataset.name}: {exc}"
            )
            print(
                f"ERROR processing "
                f"{dataset.name}: {exc}"
            )

    if failures:
        details = "\n".join(
            f"- {failure}"
            for failure in failures
        )

        raise RuntimeError(
            "One or more Stooq datasets "
            f"failed:\n{details}"
        )

    print("")
    print(
        "All Stooq metals and dollar-index "
        "datasets completed successfully."
    )


if __name__ == "__main__":
    main()
