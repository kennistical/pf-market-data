import csv
import io
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path


BOOTSTRAP = Path("data/bootstrap")
HISTORY = Path("data/history")

OHLC_HEADERS = [
    "Date",
    "Open",
    "High",
    "Low",
    "Close",
]


def parse_date(value):
    value = value.strip()

    for fmt in (
        "%Y-%m-%d",
        "%d-%b-%y",
        "%d %b %Y",
        "%d %B %Y",
    ):
        try:
            return datetime.strptime(
                value,
                fmt,
            ).date()
        except ValueError:
            pass

    raise ValueError(
        f"Unrecognized date: {value!r}"
    )


def number(value, field):
    cleaned = value.strip().replace(",", "")

    try:
        n = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(
            f"Invalid {field}: {value!r}"
        ) from exc

    if not n.is_finite() or n <= 0:
        raise ValueError(
            f"{field} must be positive: {value!r}"
        )

    text = format(n, "f")

    if "." in text:
        text = text.rstrip("0").rstrip(".")

    return text


def load_ohlc(path):
    rows = {}

    with path.open(
        "r",
        newline="",
        encoding="utf-8-sig",
    ) as handle:
        reader = csv.DictReader(handle)

        if reader.fieldnames != OHLC_HEADERS:
            raise RuntimeError(
                f"{path}: expected "
                f"{OHLC_HEADERS}, got "
                f"{reader.fieldnames}"
            )

        for line, row in enumerate(
            reader,
            start=2,
        ):
            observation_date = parse_date(
                row["Date"]
            )

            values = tuple(
                number(
                    row[field],
                    field,
                )
                for field in OHLC_HEADERS[1:]
            )

            open_value = Decimal(values[0])
            high_value = Decimal(values[1])
            low_value = Decimal(values[2])
            close_value = Decimal(values[3])

            if (
                high_value
                < max(
                    open_value,
                    low_value,
                    close_value,
                )
                or low_value
                > min(
                    open_value,
                    high_value,
                    close_value,
                )
            ):
                raise RuntimeError(
                    f"{path}: inconsistent OHLC "
                    f"at line {line}"
                )

            if observation_date in rows:
                raise RuntimeError(
                    f"{path}: duplicate date "
                    f"{observation_date}"
                )

            rows[observation_date] = values

    return rows


def load_close(path):
    rows = {}

    with path.open(
        "r",
        newline="",
        encoding="utf-8-sig",
    ) as handle:
        reader = csv.DictReader(handle)

        if (
            not reader.fieldnames
            or len(reader.fieldnames) < 2
        ):
            raise RuntimeError(
                f"{path}: expected Date "
                "and value columns"
            )

        date_column = reader.fieldnames[0]
        value_column = reader.fieldnames[1]

        for line, row in enumerate(
            reader,
            start=2,
        ):
            raw_date = (
                row.get(date_column)
                or ""
            ).strip()

            raw_value = (
                row.get(value_column)
                or ""
            ).strip()

            if not raw_date or not raw_value:
                continue

            observation_date = parse_date(
                raw_date
            )

            close_value = number(
                raw_value,
                "Close",
            )

            if observation_date in rows:
                raise RuntimeError(
                    f"{path}: duplicate date "
                    f"{observation_date}"
                )

            rows[observation_date] = close_value

    return rows


def render_ohlc(rows):
    output = io.StringIO(newline="")

    writer = csv.writer(
        output,
        lineterminator="\n",
    )

    writer.writerow(OHLC_HEADERS)

    for observation_date in sorted(rows):
        writer.writerow(
            [
                observation_date.isoformat(),
                *rows[observation_date],
            ]
        )

    return output.getvalue()


def render_close(rows):
    output = io.StringIO(newline="")

    writer = csv.writer(
        output,
        lineterminator="\n",
    )

    writer.writerow(
        [
            "Date",
            "Close",
        ]
    )

    for observation_date in sorted(rows):
        writer.writerow(
            [
                observation_date.isoformat(),
                rows[observation_date],
            ]
        )

    return output.getvalue()


def write_file(path, text):
    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = path.with_suffix(
        ".tmp"
    )

    temporary_path.write_text(
        text,
        encoding="utf-8",
        newline="",
    )

    temporary_path.replace(path)

    print(
        f"Created {path}"
    )


def main():
    gold = load_ohlc(
        BOOTSTRAP / "XAUUSD.csv"
    )

    silver = load_ohlc(
        BOOTSTRAP / "XAGUSD.csv"
    )

    dollar_index = load_close(
        BOOTSTRAP / "DXF.csv"
    )

    print(
        f"Gold: {len(gold)} rows, "
        f"{min(gold)} to {max(gold)}"
    )

    print(
        f"Silver: {len(silver)} rows, "
        f"{min(silver)} to {max(silver)}"
    )

    print(
        f"DX.F Close: "
        f"{len(dollar_index)} rows, "
        f"{min(dollar_index)} "
        f"to {max(dollar_index)}"
    )

    write_file(
        HISTORY / "gold_usd.csv",
        render_ohlc(gold),
    )

    write_file(
        HISTORY / "silver_usd.csv",
        render_ohlc(silver),
    )

    write_file(
        HISTORY / "dollar_index.csv",
        render_close(dollar_index),
    )

    print(
        "Bootstrap completed successfully."
    )


if __name__ == "__main__":
    main()
