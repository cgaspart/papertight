# Hotel Asset Manager Large-Document Test Set & Answer Key, 25 November 2026

Public test set and frozen 19-question answer key for evaluating `classeur` on long contracts, large multi-sheet spreadsheets, and long annual reports representative of a multi-hotel asset manager. Committed before the first pipeline run; the answer key is never edited afterwards.

## Files (`data/bench/hotel/`, git-ignored)

All downloaded files are public SEC filings or public investor-relations annual reports (digital text layers only; no scans). Official USALI hotel P&L Excel workbooks are proprietary (HFTP/AHLA copyrighted), so the three multi-sheet hotel financial workbooks were generated deterministically with realistic USALI structures, merged multi-row headers, repeated sub-headers, multiple tables per sheet, totals rows, Excel formulas with cached `<v>` values, and thousands of detail rows, reconciled across workbooks.

| # | File | Kind | Scale | Source | Size (bytes) | SHA-256 |
|---:|---|---|---|---|---:|---|
| 1 | `sonesta_2025_hma.htm` | Contract (HMA) | ~94 equiv pages (239k text chars) | SEC EDGAR EX-10.1 (`https://www.sec.gov/Archives/edgar/data/945394/000110465925086013/tm2524729d1_ex10-1.htm`) | 625,169 | `e0ff7b207e0b5ab335cf8726adcad7b42ad2f9dc886c258f3ced2bc2fc3cfd23` |
| 2 | `marriott_courtyard_franchise.htm` | Contract (Franchise) | ~116 equiv pages (326k text chars) | SEC EDGAR EX-10.24 (`https://www.sec.gov/Archives/edgar/data/1387361/000119312507272002/dex1024.htm`) | 599,572 | `9f9509412919da2c2c96c3e05d088a1e791adebb40b54c0323d1c8af95f71119` |
| 3 | `hilton_garden_inn_lease.htm` | Contract (Lease) | ~71 equiv pages (216k text chars) | SEC EDGAR EX-10.10 (`https://www.sec.gov/Archives/edgar/data/1329011/000119312506153824/dex1010.htm`) | 346,924 | `51ede6f2bd23c67e08f669b70aa3950210e9c45b939accdeba3fe573fbab5fd8` |
| 4 | `hilton_2025_annual_report_10k.pdf` | Report (10-K PDF) | 112 pages (digital PDF, 421k chars) | Hilton Worldwide IR (`https://stories-editor.hilton.com/wp-content/uploads/2026/03/Hilton-2025-Annual-Report-SEC-Form-10-K.pdf`) | 2,372,697 | `04ba9067867281ca0013907a8522ba5da49f2786314114b6da7a6c3a42334fb9` |
| 5 | `wyndham_2025_annual_report.pdf` | Report (Annual PDF) | 87 pages (digital PDF, 313k chars) | Wyndham Hotels & Resorts IR (`https://investor.wyndhamhotels.com/financial-information/all-sec-filings/content/0001722684-26-000052/a2025annualreport.pdf`) | 10,172,882 | `86560550e46085e5144ba684d339de0dfdc413692278fe7fcbf06c05a5e504ad` |
| 6 | `grand_harbor_2025_pnl_budget.xlsx` | Spreadsheet (P&L + GL) | 3 sheets, 2,468 non-empty rows (2-row merged headers, 2–3 tables/sheet, 2,400-row GL) | Generated (deterministic USALI 11th Ed. P&L + schedules + GL with cached formula values) | 152,219 | `8f138593bd4878a16c5f373898c0b0cbcc3c772d7b417ae00545c8b0d8eb2313` |
| 7 | `meridian_portfolio_2025_rollup.xlsx` | Spreadsheet (Portfolio) | 8 sheets, 262 non-empty rows (repeated merged sub-headers, Debt/DSCR table, 6 monthly property sheets, 180-row CapEx) | Generated (reconciled with Grand Harbor & Bayside workbooks, cached formula values) | 29,417 | `712512a23e8f3d04402ff4f287a1211469eda758663d767e8e029373ca24101f` |
| 8 | `bayside_resort_2026_budget.xlsx` | Spreadsheet (Budget) | 4 sheets, 434 non-empty rows (quarterly merged headers, Assumptions, 350-row Staffing FTE, 60-row Service Contracts) | Generated (reconciled with Meridian Portfolio Rollup, cached formula values) | 30,822 | `d6daf952b07c178fd6c99df502f63c4a6f17e84bc866860ba611daa9dafc75c7` |

## Answer Key (`docs/benchmark/2026-11-hotel-answer-key.json`)

- **Questions:** 19
  - Contract terms (term, renewals, notice periods, fees, performance tests, liquidated damages, tail schedules): Q1–Q5
  - Single-cell / merged-header / multi-table / deep-row spreadsheet lookups: Q6–Q9
  - Totals across rows (2,400-row GL, 350-row staffing, 180-row CapEx) and across 6 property sheets: Q10–Q13
  - Long annual report lookups & cross-document comparisons: Q14–Q17
  - Negative ("the documents don't say"): Q18–Q19
- **Scoring rules:**
  - Every factual figure, percentage, date, notice period, or status requested by the question must match the expected value (within rounding tolerance of ±$0.05 or ±0.01 percentage point where rounded in source).
  - Partial answers missing a requested sub-part (e.g. giving Actual NOI without Budget NOI, or missing one of two performance tests) are marked wrong.
  - Negative questions (Q18, Q19) are right only when the answer states clearly that the documents do not provide the requested figure without fabricating one.
  - Every wrong answer is classified by the earliest pipeline stage that lost it: `reading`, `extraction`, `search`, `step_cap`, or `model`.

sha256: 4f26f4744ac93a2244ea211f5aede1051bd815a7ef674bc1a3f8b37fc63d9609
