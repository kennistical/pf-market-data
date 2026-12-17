Public market data fetchers (SORA, FX rates, and more) that run on GitHub Actions and save CSV files.

## Key Topics & Capabilities

- **Interest Rates, Yields & Inflation:** Historical series and dashboards covering SORA rates, Singapore Government Securities (SGS) and T-Bill yields, US Treasury yields, Federal Reserve policy rates, S$NEER, and Singapore and US inflation measures.
- **Foreign Exchange & Precious Metals:** Historical SGD exchange rates alongside current snapshots and copy tools for FX pairs and precious metals, including bank buy/sell quotes, midpoint estimates, and stale-data handling.
- **Funds & Cash Instruments:** Current snapshots, historical series, and dashboard views for SGD cash and money market funds and PRULink funds, including NAV tracking, performance comparisons, and copy helpers.
- **Macro & Equity Context:** Multi-dashboard views combining US rates, inflation, FX context, equity trend/breadth indicators, and cross-asset comparisons.
- **Automation & GitHub Pages:** Scheduled and manual GitHub Actions workflows that collect public data, preserve historical records, and publish dark-theme web dashboards and a daily copy console on GitHub Pages.

## Workflow Schedule (Singapore Time, SGT)

Configured schedules below are converted from UTC to Singapore Time (UTC+8). Approximate monthly run counts reflect scheduled triggers rather than guaranteed start times, as GitHub Actions can start scheduled runs late, and individual workflows may apply additional gating or processing rules.

| Workflow | Scheduled execution (SGT) | Approx. runs / month |
|---|---|---:|
| GoldSilver and FOREX rates | Daily at 08:30, 12:30, 17:30 and 21:30 | 112–124 |
| Fetch FMP series | Daily at 08:30 | 28–31 |
| FOMC & FedWatch Monitor | Mon–Sat at 09:00; additionally Thu at 11:30 | 28–32 |
| Maybank PDF ingestion | Mon–Fri at 10:00 | 20–23 |
| FD quotes | Mon–Fri at 12:00 (subject to FOMC/Friday rules) | 20–23 scheduled |
| Cash Funds NAV | Mon–Fri at 19:00 | 20–23 |
| SingStat CPI | Mon–Fri at 19:00 | 20–23 |
| MAS API series | Mon–Fri at 19:23 | 20–23 |
| MAS SGS auctions | Mon–Fri at 19:30 | 20–23 |
| PRULink NAV | Mon–Fri at 20:30 | 20–23 |
| FRED series | Tue–Sat at 06:13 (scheduled Mon–Fri at 22:13 UTC) | 20–23 |
| MAS SNEER | 1st–7th of each month at 19:00 | 7 |

- **Additional notes:** MAS SNEER runs across the 1st through 7th of each month rather than a single day; manual-only diagnostic/probe workflows and branch-push page deployments run outside this recurring cron table.
