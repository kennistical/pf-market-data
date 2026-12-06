import os
import re
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ARCHIVE_URL = "https://stooq.com/db/h/d_world_txt.zip"

TARGET_PATTERNS = {
    "XAUUSD": (
        "xauusd",
        "xauusd.txt",
        "xauusd.csv",
    ),
    "XAGUSD": (
        "xagusd",
        "xagusd.txt",
        "xagusd.csv",
    ),
    "DX.F": (
        "dx.f",
        "dx_f",
        "dxf",
    ),
}

DIAGNOSTIC_DIR = Path("/tmp/stooq-diagnostics")
REPORT_PATH = DIAGNOSTIC_DIR / "stooq_archive_matches.txt"

MAX_ATTEMPTS = 2
REQUEST_TIMEOUT_SECONDS = 180
RETRY_SECONDS = 10

CHUNK_SIZE = 1024 * 1024


def download_archive(
    destination: Path,
) -> None:
    """Download the Stooq World daily ASCII archive."""
    request = Request(
        ARCHIVE_URL,
        headers={
            "User-Agent": (
                "Mozilla/5.0 "
                "(Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 "
                "(KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": (
                "application/zip,"
                "application/octet-stream,*/*"
            ),
        },
    )

    last_error = None

    for attempt in range(
        1,
        MAX_ATTEMPTS + 1,
    ):
        try:
            print(
                f"Downloading Stooq archive from "
                f"{ARCHIVE_URL}"
            )

            with urlopen(
                request,
                timeout=REQUEST_TIMEOUT_SECONDS,
            ) as response:
                content_type = (
                    response.headers.get(
                        "Content-Type",
                        "",
                    )
                )

                content_length = (
                    response.headers.get(
                        "Content-Length",
                        "unknown",
                    )
                )

                print(
                    f"HTTP status: {response.status}"
                )
                print(
                    f"Content-Type: {content_type}"
                )
                print(
                    f"Reported Content-Length: "
                    f"{content_length}"
                )

                downloaded_bytes = 0
                next_progress_mark = (
                    25 * 1024 * 1024
                )

                with destination.open("wb") as handle:
                    while True:
                        chunk = response.read(
                            CHUNK_SIZE
                        )

                        if not chunk:
                            break

                        handle.write(chunk)
                        downloaded_bytes += len(chunk)

                        if (
                            downloaded_bytes
                            >= next_progress_mark
                        ):
                            print(
                                "Downloaded approximately "
                                f"{downloaded_bytes / (1024 * 1024):.1f} MB"
                            )

                            next_progress_mark += (
                                25 * 1024 * 1024
                            )

            print(
                "Completed archive download: "
                f"{downloaded_bytes / (1024 * 1024):.1f} MB""
            )

            if downloaded_bytes < 1_000_000:
                preview = destination.read_bytes()[
                    :500
                ]

                raise RuntimeError(
                    "Downloaded file is unexpectedly "
                    f"small. First bytes: {preview!r}"
                )

            if not zipfile.is_zipfile(destination):
                preview = destination.read_bytes()[
                    :500
                ]

                raise RuntimeError(
                    "Downloaded file is not a valid ZIP. "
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
                    f"Archive attempt "
                    f"{attempt}/{MAX_ATTEMPTS} "
                    f"failed: {exc}"
                )
                print(
                    f"Retrying after "
                    f"{RETRY_SECONDS} seconds."
                )
                time.sleep(RETRY_SECONDS)

    raise RuntimeError(
        "Unable to download a valid Stooq "
        f"archive after {MAX_ATTEMPTS} attempts."
    ) from last_error


def normalize_name(
    member_name: str,
) -> str:
    """Normalize a ZIP member name for matching."""
    return re.sub(
        r"[^a-z0-9]+",
        "",
        member_name.lower(),
    )


def find_target_members(
    archive_path: Path,
) -> tuple[
    dict[str, list[str]],
    list[str],
]:
    """
    Find likely archive members for XAUUSD, XAGUSD
    and DX.F.
    """
    matches = {
        ticker: []
        for ticker in TARGET_PATTERNS
    }

    all_members: list[str] = []

    with zipfile.ZipFile(
        archive_path,
        "r",
    ) as archive:
        members = archive.namelist()

        print(
            f"Archive contains "
            f"{len(members):,} members."
        )

        for member_name in members:
            if member_name.endswith("/"):
                continue

            all_members.append(member_name)

            lower_name = member_name.lower()
            normalized_name = normalize_name(
                member_name
            )

            for (
                ticker,
                patterns,
            ) in TARGET_PATTERNS.items():
                normalized_patterns = {
                    normalize_name(pattern)
                    for pattern in patterns
                }

                if (
                    any(
                        pattern in lower_name
                        for pattern in patterns
                    )
                    or any(
                        normalized_pattern
                        in normalized_name
                        for normalized_pattern
                        in normalized_patterns
                    )
                ):
                    matches[ticker].append(
                        member_name
                    )

    return matches, all_members


def write_report(
    matches: dict[str, list[str]],
    all_members: list[str],
) -> None:
    """Write a concise GitHub Actions diagnostic report."""
    DIAGNOSTIC_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    lines = [
        "STOOQ WORLD DAILY ARCHIVE PROBE",
        "=" * 72,
        "",
        f"Archive URL: {ARCHIVE_URL}",
        f"Non-folder members: {len(all_members):,}",
        "",
    ]

    for ticker in TARGET_PATTERNS:
        ticker_matches = matches[ticker]

        lines.append(ticker)
        lines.append("-" * len(ticker))

        if ticker_matches:
            for member_name in ticker_matches:
                lines.append(member_name)
        else:
            lines.append("NO FILENAME MATCH FOUND")

        lines.append("")

    lines.extend(
        [
            "SAMPLE ARCHIVE MEMBERS",
            "-" * 72,
        ]
    )

    for member_name in all_members[:200]:
        lines.append(member_name)

    REPORT_PATH.write_text(
        "\n".join(lines),
        encoding="utf-8",
    )

    print("")
    print("=" * 72)
    print("MATCH RESULTS")
    print("=" * 72)

    for ticker in TARGET_PATTERNS:
        ticker_matches = matches[ticker]

        print(
            f"{ticker}: "
            f"{len(ticker_matches)} filename "
            "match(es)"
        )

        for member_name in ticker_matches:
            print(f"  {member_name}")

    print("")
    print(
        f"Diagnostic report written to "
        f"{REPORT_PATH}"
    )


def main() -> None:
    DIAGNOSTIC_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_directory = Path(
        tempfile.mkdtemp(
            prefix="stooq-archive-",
        )
    )

    archive_path = (
        temporary_directory
        / "d_world_txt.zip"
    )

    try:
        download_archive(archive_path)

        (
            matches,
            all_members,
        ) = find_target_members(
            archive_path
        )

        write_report(
            matches,
            all_members,
        )

        if not any(
            matches.values()
        ):
            raise RuntimeError(
                "No target filenames were found. "
                "Use the uploaded diagnostic report "
                "to inspect the archive structure."
            )

        print("")
        print(
            "Stooq archive probe completed."
        )

    finally:
        if archive_path.exists():
            archive_path.unlink()

        try:
            os.rmdir(temporary_directory)
        except OSError:
            pass


if __name__ == "__main__":
    main()
