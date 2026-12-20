name: Fetch FD Quotes

on:
  schedule:
    # 12:07 SGT (04:07 UTC) Mon-Fri; fail-open gate skips Playwright install only when
    # confirmed outside Friday and outside +/-4 working days of active decision FOMC dates
    - cron: "7 4 * * 1-5"
  workflow_dispatch:
    inputs:
      mode:
        description: "Currency mode to run"
        required: true
        default: "all"
        type: choice
        options:
          - all
          - usd
          - sgd
      force_run:
        description: "Bypass FOMC/Friday schedule gate"
        required: true
        default: true
        type: boolean

permissions:
  contents: write
  actions: write

concurrency:
  group: fd-quotes-writer
  cancel-in-progress: false

jobs:
  fetch-fd-quotes:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Evaluate Playwright pre-install gate (fail-open)
        id: preinstall_gate
        env:
          INPUT_FORCE_RUN: ${{ inputs.force_run }}
          FOMC_CSV_PATH: data/history/FOMC_Dates_Decisions.csv
        run: |
          python - <<'PY'
          import csv
          import datetime as dt
          import os
          import re
          from pathlib import Path

          out_path = os.environ["GITHUB_OUTPUT"]
          def emit(val: bool, reason: str) -> None:
              print(f"Pre-install gate: {'RUN' if val else 'SKIP'} — {reason}")
              with open(out_path, "a", encoding="utf-8") as fh:
                  fh.write(f"should_run={'true' if val else 'false'}\n")

          try:
              event_name = os.environ.get("GITHUB_EVENT_NAME", "")
              force_run = os.environ.get("INPUT_FORCE_RUN", "").strip().lower() == "true"

              if force_run:
                  emit(True, f"force_run=true (event={event_name or 'unknown'})")
                  raise SystemExit(0)

              try:
                  from zoneinfo import ZoneInfo
                  today = dt.datetime.now(ZoneInfo("Asia/Singapore")).date()
              except Exception:
                  today = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()

              if today.weekday() == 4:
                  emit(True, f"Friday SGT ({today.isoformat()})")
                  raise SystemExit(0)

              fomc_path = Path(os.environ.get("FOMC_CSV_PATH", "data/history/FOMC_Dates_Decisions.csv"))
              if not fomc_path.exists() or fomc_path.stat().st_size == 0:
                  emit(True, f"{fomc_path} missing or empty (fail-open)")
                  raise SystemExit(0)

              cancelled_markers = {"cancelled", "canceled"}
              def is_cancelled(row: dict) -> bool:
                  for col in ("Action", "Decision Type", "Cycle Phase", "Announced?"):
                      if (row.get(col) or "").strip().lower() in cancelled_markers:
                          return True
                  return False

              non_decision_markers = (
                  "non-decision",
                  "non decision",
                  "non_decision",
                  "strategy",
                  "no rate decision",
                  "no-decision",
                  "no decision",
                  "not anticipated",
              )
              def is_non_decision(row: dict) -> bool:
                  for col in ("Decision Type", "Action", "Cycle Phase"):
                      val = (row.get(col) or "").strip().lower()
                      if any(marker in val for marker in non_decision_markers):
                          return True
                  return False

              def parse_any_date(value: str | None):
                  s = re.sub(r"\s+", " ", str(value or "")).strip()
                  if not s:
                      return None
                  s = re.sub(r"\bSept\b", "Sep", s, flags=re.I)
                  for fmt in ("%d %b %Y", "%d-%b-%Y", "%d %B %Y", "%d-%B-%Y", "%Y-%m-%d", "%d/%m/%Y"):
                      try:
                          return dt.datetime.strptime(s, fmt).date()
                      except ValueError:
                          continue
                  return None

              def add_working_days(base: dt.date, delta: int) -> dt.date:
                  step = 1 if delta >= 0 else -1
                  rem = abs(delta)
                  cur = base
                  while rem > 0:
                      cur += dt.timedelta(days=step)
                      if cur.weekday() < 5:
                          rem -= 1
                  return cur

              dates = []
              skipped_cancelled = 0
              skipped_non_decision = 0
              with fomc_path.open("r", newline="", encoding="utf-8-sig") as fh:
                  for row in csv.DictReader(fh):
                      if is_cancelled(row):
                          skipped_cancelled += 1
                          continue
                      if is_non_decision(row):
                          skipped_non_decision += 1
                          continue
                      d = parse_any_date(row.get("Announcement Date"))
                      if d:
                          dates.append(d)

              if skipped_cancelled:
                  print(f"FOMC loader: skipped {skipped_cancelled} cancelled row(s) in {fomc_path}")
              if skipped_non_decision:
                  print(f"FOMC loader: skipped {skipped_non_decision} non-decision row(s) in {fomc_path}")
              if not dates:
                  emit(True, f"No active decision FOMC dates parsed from {fomc_path} (fail-open)")
                  raise SystemExit(0)

              for fd in dates:
                  start = add_working_days(fd, -4)
                  end = add_working_days(fd, 4)
                  if start <= today <= end:
                      emit(True, f"Within +/-4 working days of FOMC {fd.isoformat()} ({start} to {end})")
                      raise SystemExit(0)

              emit(False, f"Event '{event_name or 'unknown'}' (force_run={force_run}) outside FOMC +/-4 working days and not Friday ({today.strftime('%A')} {today.isoformat()})")
          except SystemExit:
              raise
          except Exception as exc:
              emit(True, f"Gate error {type(exc).__name__}: {exc} (fail-open)")
          PY

      - name: Install Python and Playwright dependencies
        if: success() && steps.preinstall_gate.outputs.should_run == 'true'
        run: |
          python -m pip install --upgrade pip
          pip install requests beautifulsoup4 lxml pandas playwright
          playwright install chromium --with-deps

      - name: Run fetch_FD_Quotes.py
        if: success() && steps.preinstall_gate.outputs.should_run == 'true'
        env:
          INPUT_MODE: ${{ inputs.mode || 'all' }}
          INPUT_FORCE_RUN: ${{ inputs.force_run }}
        run: |
          set -euo pipefail
          if [ "${GITHUB_EVENT_NAME}" = "workflow_dispatch" ] && [ "${INPUT_FORCE_RUN}" = "true" ]; then
            python scripts/fetch_FD_Quotes.py --mode "${INPUT_MODE}" --force
          else
            python scripts/fetch_FD_Quotes.py --mode "${INPUT_MODE}"
          fi

      - name: Commit updated FD_Quotes.csv and trigger Deploy Pages
        if: success() && steps.preinstall_gate.outputs.should_run == 'true'
        env:
          INPUT_MODE: ${{ inputs.mode || 'all' }}
          GH_TOKEN: ${{ github.token }}
        run: |
          set -euo pipefail
          BRANCH="${GITHUB_REF_NAME:-main}"
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

          git add -A -- data/history/FD_Quotes.csv
          if git diff --staged --quiet; then
            echo "No changes to data/history/FD_Quotes.csv"
            exit 0
          fi

          git commit -m "Update FD_Quotes.csv via fetch_FD_Quotes.py (${INPUT_MODE})"

          PUSHED=0
          for attempt in 1 2 3; do
            if git pull --rebase origin "${BRANCH}" && git push origin "HEAD:${BRANCH}"; then
              PUSHED=1
              break
            fi
            echo "Push attempt ${attempt} failed; retrying..."
            git rebase --abort 2>/dev/null || true
            if [ "${attempt}" -lt 3 ]; then
              sleep 3
            fi
          done

          if [ "${PUSHED}" -ne 1 ]; then
            echo "::error::Failed to push commit after 3 attempts."
            exit 1
          fi

          echo "Triggering deploy-pages.yml for updated FD_Quotes.csv..."
          gh workflow run deploy-pages.yml --ref "${BRANCH}"
