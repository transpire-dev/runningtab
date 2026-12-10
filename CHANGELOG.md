# Changelog

All notable changes to `runningtab` are documented in this file.

## 0.1.1 — 2026-12-10

### Added
- **Annual LLC tax schedules and K-1 worksheets (`runningtab tax`):**
  - `runningtab tax check` validates `tax.toml` against `chart.coa` (`--offline`) and runs a read-only ERPNext readiness audit distinguishing hard blockers (suspense entries, open disputed charges, unreconciled bank transactions, draft vouchers, Trial Balance mismatches, lock visibility) from human review items (partial deductions, member loans, fixed assets, contractors, IRC §709/§195 org/startup costs, IRC §174A domestic R&D, unclosed quarters, nonresident CA members).
  - `runningtab tax export` builds deterministic, checksummed annual or YTD (`--as-of`) tax worksheet packages (`MANIFEST.md`, `SHA256SUMS`, annual financial statements, Federal Form 1065 Page 1 / Line 20 / Schedules K, L, M-1, M-2, California Form 568 Schedule IW / B / 3-column K / M-1 / M-2, per-member Federal & CA Schedule K-1 worksheets with Hamilton largest-remainder cent allocation, and tax-basis capital account rollforwards).
  - Strict `tax.toml` schema (`Books.tax_path`) with exact `Fraction` member shares, `DEDUCTIBLE_TARGETS`, `review_tags`, optional Year 2+ `opening_capital`, and optional entity header metadata (`legal_name`, `ein`, `ca_sos_file_number`, `address`, `business_activity`, `business_activity_code`) while keeping personal member PII out of git (`[enter on form]` placeholders).
  - `PeriodSpan` protocol, `TaxYear`, and `resolve_tax_fiscal_year` supporting both full calendar years and short first fiscal years.
  - Example `examples/books/tax.toml` and how-to guide `docs/how-to/tax-schedules.md`.
- **Reader Trial Balance report access:** `runningtab access provision --profile reader` grants `GL Entry` `report` permission and creates/updates the `Trial Balance` `Custom Role` so the read-only credential can cross-check against ERPNext's own Trial Balance report.

### Changed
- `runningtab access provision` reads existing permission rows first and skips unchanged doctype grants instead of rewriting every doctype on every run.
- `runningtab access provision` retries transient Frappe Cloud `RemoteProtocolError` and MariaDB `OperationalError` failures on idempotent pre-rotation steps (never retrying `generate_keys`).

### Fixed
- Quantized ERPNext `Trial Balance` query-report float values to cents in `runningtab.period.crosscheck` so binary-float sums (e.g. `3045.3599999999997`) do not fail cent-exact formatting or trigger false mismatches.

## 0.1.0 — 2026-12-08

- Initial PyPI release: versioned chart of accounts (`chart.coa`), Mercury bank ingest and reconciliation, cash forecasting (`forecast.toml`), vendor vocabulary (`vendors.toml`), ledger health checks, role/credential provisioning (`access`), and locked quarterly close packages (`period`).
