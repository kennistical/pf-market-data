Automated public market data fetchers, historical series, and interactive dashboards powered by GitHub Actions and GitHub Pages. Data is stored as CSV files for ongoing tracking and analysis across Singapore, US, and global markets.

## Key Topics & Capabilities

- **Government Securities & Yields:** Historical series and dashboards for Singapore Government Securities (SGS Market Development bonds) and 6M/1Y T-Bill auction yields (benchmarked against CPF-OA breakeven floors), alongside 1M–30Y US Treasury par yields, curve-inversion monitors, and interactive historical yield-curve snapshot playback with regime interpretation.
- **Interest Rates & Central Bank Policy:** Daily SORA benchmarks (ON, 1M, 3M, and 6M compounded), historical Federal Funds target range and midpoint series, FOMC meeting schedules and decisions, and CME FedWatch probability trajectories.
- **Commodities (Precious Metals & Crude Oil):** Daily historical Gold and Silver OHLC series with USD/SGD and weight-unit switching (troy oz, gram, kilogram), Gold/Silver ratio and cycle/volatility indicators (including Wilder ATR-14 and monthly seasonality), and local Singapore dealer premium monitoring; plus Brent and WTI crude oil spot prices with spread-regime analytics, negative-price safeguards, Gold/Oil ratios, real CPI-deflated pricing, and macro correlations.
- **Inflation (CPI & PCE):** Monthly Singapore CPI (All Items, 2024 = 100, benchmarked against the CPF-OA 2.50% floor with era playback and purchasing-power tools), US CPI (with exact calendar-month lookups to handle missing months without interpolation), and US Core PCE series.
- **Foreign Exchange & Dollar Benchmarks:** Historical USD/SGD and MYR/SGD exchange rates, weekly trade-weighted MAS S$NEER index (1999–present with moving averages and rolling YoY pace), a derived US Dollar Index (DXY proxy built from Federal Reserve H.10 FX series using the ICE formula), and multi-source current FX and precious-metal snapshots with stale-data preservation.
- **Funds & Cash Instruments:** Daily NAV tracking, historical merging, and indexed performance comparisons across five SGD cash and money market funds, alongside current NAV snapshots for six PRULink funds.
- **Fixed Deposit Rates:** Historical multi-bank Singapore USD and SGD fixed deposit board and promotional quotes (1D–1Y tenors) with key-tenor top-rate cards, currency/bank filtering, sortable history, and automated OCR ingestion from manually uploaded Maybank MY PDF rate sheets.
- **Equities & Digital Assets:** US equity index monitoring (S&P 500, NASDAQ Composite since 1971, and DJIA) covering breadth, moving averages, RSI-14, Bollinger %B, growth-vs-value rotation, drawdowns, and risk-adjusted returns; plus Bitcoin and Ethereum cycle valuation (Mayer Multiple), ETH/BTC relative strength, 4-year halving era benchmarks, Linear/Log charts, and multi-horizon returns.
- **Cross-Asset & Macro Allocation Models:** Integrated dashboards combining US policy paths, inflation, yield curves, USD fixed deposit duration benchmarking, and a 12-metric US equity-entry scoring engine, alongside SGD-adjusted cross-asset return translation, excess-return comparisons against Treasury/SORA/cash hurdles, and rolling 90-day correlations.
- **Automation & GitHub Pages:** Scheduled, event-driven, and manual GitHub Actions workflows featuring strict success-only commit gates, concurrency locks on shared datasets, push-retry handling, stale-value preservation on transient source errors, and change-gated GitHub Pages deployment serving 17 dark-theme interactive dashboards across 9 sections.

## Workflow Schedule (Singapore Time, SGT)

Configured schedules below are converted from UTC to Singapore Time (UTC+8). Approximate monthly run counts reflect scheduled triggers rather than guaranteed start times, as GitHub Actions can start scheduled jobs late and individual workflows may apply internal gating rules.

| Workflow | Scheduled execution (SGT) | Approx. runs / month |
|---|---|---:|
| FRED series (Treasury yields, Fed Funds, Crude Oil, US CPI/PCE, US Equities, DXY legs) | Tue–Sat at 06:13 (scheduled Mon–Fri at 22:13 UTC) | 20–23 |
| Gold & Silver historical OHLC | Tue–Sat at 08:20 (00:20 UTC) | 20–23 |
| GoldSilver and FOREX current rates | Mon–Fri at 08:37, 12:41, 17:43 and 21:37; Sat at 08:37 | 84–96 |
| Fetch SG Dividend (MSCI 709308) history *(test schedule)* | Mon–Sat at 08:30 (00:30 UTC; previously Tue–Sat 07:17 SGT / Mon–Fri 23:17 UTC) | 24–27 |
| Crypto historical prices (FMP) | Daily at 08:53 (00:53 UTC) | 28–31 |
| FOMC & FedWatch Monitor | Mon–Sat at 09:11; additionally Thu at 11:31 | 28–32 |
| Fixed deposit (FD) quotes | Mon–Fri at 12:07 (runs Fridays & within ±4 working days of FOMC dates) | 20–23 scheduled |
| SingStat CPI | 22nd–28th of each month at 19:14 | 7 |
| MAS API series (SORA & SGD FX) | Mon–Fri at 19:23 | 20–23 |
| MAS SGS auctions | Mon–Fri at 19:37 | 20–23 |
| MAS S$NEER | 1st–7th of each month at 19:44 | 7 |
| Cash Funds NAV | Mon–Fri at 19:53 | 20–23 |
| PRULink NAV | Mon–Fri at 20:43 | 20–23 |

### Event-Driven & Manual Workflows

- **Maybank MY PDF ingestion:** Off-schedule; triggers automatically when a matching rate-sheet PDF is uploaded, or via manual dispatch (shares a concurrency lock with the FD quotes workflow).
- **Pages deployment:** Event-driven; dispatched automatically by data workflows only when new changes are committed and pushed (including Option A `deploy-pages.yml` dispatch after SG Dividend commits), triggered by direct updates to site or published dataset layers, or run manually.
- **Maybank PDF grid diagnostic:** Manual dispatch only; retained while manual rate-sheet uploads remain active.
- **Manual overrides & timing notes:** All production data workflows support manual dispatch (`workflow_dispatch`) on demand. The SG Dividend (MSCI 709308) history workflow is temporarily testing `08:30 SGT` (`00:30 UTC`, Mon–Sat)—sitting between Gold & Silver historical OHLC (`08:20 SGT`) and GoldSilver/FOREX current rates (`08:37 SGT`)—to check whether MSCI `NETR`/`STRD` payloads are available later in the morning after Dec 24–25, 2026 scheduled runs hit missing `NETR` level rows. SingStat CPI runs across the 22nd–28th and MAS S$NEER runs across the 1st–7th to reliably catch monthly release windows; the FD quotes workflow uses a pre-install schedule gate so scheduled runs outside Fridays and the ±4-working-day FOMC window exit quickly without browser setup.
