import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ARCHIVE_URL = "https://stooq.com/db/h/d_world_txt.zip"

DIAGNOSTIC_DIR = Path("/tmp/stooq-diagnostics")
REPORT_PATH = (
    DIAGNOSTIC_DIR
    / "stooq_archive_matches.txt"
)

MAX_ATTEMPTS = 2
TIMEOUT_SECONDS = 180
RETRY_SECONDS = 10
CHUNK_SIZE = 1024 * 1024

TARGETS = {
    "XAUUSD": ["xauusd"],
    "XAGUSD": ["xagusd"],
    "DX.F": ["dx.f", "dx_f", "dxf"],
}


def download_archive(
    destination: Path,
) -> None:
    request = Request(
        ARCHIVE_URL,
        headers={
            "User-Agent": (
                "Mozilla/5.0 "
                "Chrome/124.0.0.0"
            ),
            "Accept": (
                "application/zip,"
                "application/octet-stream,"
                "*/*"
            ),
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
                timeout=TIMEOUT_SECONDS,
            ) as response:
                print(
                    f"HTTP status: "
                    f"{response.status}"
                )

                downloaded_bytes = 0

                with destination.open(
                    "wb"
                ) as handle:
                    while True:
                        chunk = response.read(
                            CHUNK_SIZE
                        )

                        if not chunk:
                            break

                        handle.write(chunk)

                        downloaded_bytes += (
                            len(chunk)
                        )

            downloaded_mb = (
                downloaded_bytes / 1048576
            )

            print(
                f"Downloaded archive: "
                f"{downloaded_mb:.1f} MB"
            )

            if downloaded_bytes < 1_000_000:
                preview = (
                    destination.read_bytes()[
                        :300
                    ]
                )

                raise RuntimeError(
                    "Downloaded file is too small. "
                    f"First bytes: {preview!r}"
                )

            if not zipfile.is_zipfile(
                destination
            ):
                preview = (
                    destination.read_bytes()[
                        :300
                    ]
                )

                raise RuntimeError(
                    "Downloaded file is not a ZIP. "
                    f"First bytes: {preview!r}"
                )

            return

        except (
            HTTPError,
            URLError,
            TimeoutError,
            RuntimeError,
        ) as exc:
            last_error = exc

            if destination.exists():
                destination.unlink()

            if attempt < MAX_ATTEMPTS:
                print(
                    f"Attempt {attempt} failed: "
                    f"{exc}"
                )

                time.sleep(RETRY_SECONDS)

    raise RuntimeError(
        "Could not download a valid "
        "Stooq archive."
    ) from last_error


def normalized(
    value: str,
) -> str:
    return re.sub(
        r"[^a-z0-9]",
        "",
        value.lower(),
    )


def find_matches(
    archive_path: Path,
):
    matches = {
        ticker: []
        for ticker in TARGETS
    }

    members = []

    with zipfile.ZipFile(
        archive_path,
        "r",
    ) as archive:
        for member in archive.namelist():
            if member.endswith("/"):
                continue

            members.append(member)

            lower_member = member.lower()
            compact_member = normalized(
                member
            )

            for (
                ticker,
                patterns,
            ) in TARGETS.items():
                for pattern in patterns:
                    if (
                        pattern in lower_member
                        or normalized(pattern)
                        in compact_member
                    ):
                        matches[ticker].append(
                            member
                        )
                        break

    return matches, members


def write_report(
    matches,
    members,
) -> None:
    DIAGNOSTIC_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    lines = [
        "STOOQ WORLD DAILY ARCHIVE PROBE",
        "=" * 72,
        f"Archive URL: {ARCHIVE_URL}",
        (
            "Files inspected: "
            f"{len(members):,}"
        ),
        "",
    ]

    for ticker in TARGETS:
        lines.append(ticker)
        lines.append(
            "-" * len(ticker)
        )

        ticker_matches = matches[ticker]

        if ticker_matches:
            lines.extend(ticker_matches)
        else:
            lines.append(
                "NO FILENAME MATCH FOUND"
            )

        lines.append("")

    lines.append(
        "FIRST 200 ARCHIVE FILES"
    )
    lines.append("-" * 72)
    lines.extend(members[:200])

    REPORT_PATH.write_text(
        "\n".join(lines),
        encoding="utf-8",
    )

    for ticker in TARGETS:
        print(
            f"{ticker}: "
            f"{len(matches[ticker])} "
            "match(es)"
        )

        for member in matchesprint(f"  {member}")

    print(f"Report: {REPORT_PATH}")


def main() -> None:
    DIAGNOSTIC_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    work_directory = Path(
        tempfile.mkdtemp(
            prefix="stooq-probe-",
        )
    )

    archive_path = (
        work_directory
        / "d_world_txt.zip"
    )

    try:
        download_archive(
            archive_path
        )

        (
            matches,
            members,
        ) = find_matches(
            archive_path
        )

        write_report(
            matches,
            members,
        )

        if not any(matches.values()):
            raise RuntimeError(
                "No target filenames found. "
                "Inspect the diagnostic report."
            )

        print(
            "Stooq archive probe "
            "completed successfully."
        )

    finally:
        shutil.rmtree(
            work_directory,
            ignore_errors=True,
        )


if __name__ == "__main__":
    main()
