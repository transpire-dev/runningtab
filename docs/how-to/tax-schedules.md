# Prepare annual tax schedules

Export checksummed Form 1065, California Form 568, and Schedule K-1 worksheets directly from your reconciled ERPNext ledger. `runningtab tax` reads ERPNext with the read-only reader credential and writes a local directory with `MANIFEST.md` and `SHA256SUMS`; it never posts to the ledger or uploads to cloud storage.

Sensitive identifiers (EIN, member SSNs/TINs, and mailing addresses) are never stored in `tax.toml` or written to worksheets — those fields appear as `[enter on form]` placeholders so you enter them directly in your filing software or paper return.

## Before you start

1. Add a `tax.toml` file to your [books directory](../reference/books-directory.md). It declares `[entity]` metadata, each `[[member]]`'s capital/distribution accounts and profit/loss/capital shares, and a Form 1065 mapping for every postable account in `chart.coa`. See `examples/books/tax.toml` for a complete example.
2. Validate `tax.toml` against `chart.coa` locally without contacting ERPNext:

   ```sh
   runningtab tax check --year 2026 --offline
   ```

3. Complete [daily reconciliation](daily.md) and [close each quarter](close-a-quarter.md) through year-end before generating a final package.

If the site has multiple companies, add `--company "Company name"` to `runningtab tax` commands. Use `runningtab tax --help` or `runningtab tax export --help` for all options.

## Check readiness

Run the live readiness audit against ERPNext before exporting:

```sh
runningtab tax check --target books --year 2026
```

For a mid-year check through a specific date, pass `--as-of`:

```sh
runningtab tax check --target books --year 2026 --as-of 2026-09-30
```

`runningtab tax check` separates findings into two groups:

- **Blockers** (exit code 1): unresolved suspense (`5299`), non-zero balances on excluded accounts (`1310`, `3310`, `5299`), open disputed charges (`1144`), unreconciled Bank Transactions, draft Journal Entries or Purchase Invoices, misaligned Fiscal Years, unexpected Period Closing Vouchers, or Trial Balance mismatches against ERPNext's own report.
- **Review items** (informational): 50% meal deductions, member loans, fixed assets and depreciation, contractor spend (Form 1099-NEC), organizational/startup costs, domestic R&D expenses, unclosed quarters, nonresident California members, or placeholder member names.

## Export worksheets

After year-end with zero blockers, export the final package:

```sh
runningtab tax export --target books --year 2026
```

This creates `./2026-TAX/` (pass `--output DIR` to choose another path; export never overwrites an existing directory).

Before `YYYY-12-31`, or when `--as-of` is earlier than `YYYY-12-31`, `runningtab tax export` automatically writes `./2026-TAX-DRAFT/` with a draft banner on every worksheet:

```sh
runningtab tax export --target books --year 2026 --as-of 2026-09-30
```

If blockers remain, `runningtab tax export` refuses and writes nothing. Pass `--allow-draft` to produce a draft package for investigation anyway:

```sh
runningtab tax export --target books --year 2026 --allow-draft
```

## Verify the package

From inside the exported directory, verify every worksheet and CSV against `SHA256SUMS`:

```sh
sha256sum -c SHA256SUMS
```

Open `MANIFEST.md` for the full file index and filing reminders, then review `readiness-report.md` before transcribing figures onto Form 1065, California Form 568, and each member's Schedule K-1.
