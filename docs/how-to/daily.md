# Daily operations

Run this routine after completing [setup](set-up.md). Have access to Mercury for coding transactions and to ERPNext for reviewing, submitting, matching, creating, and deleting vouchers. Run sync as often as you want the ledger current.

## Sync Mercury

```sh
runningtab mercury sync --env production --target books
```

If the site has multiple companies, add `--company "Your Company"`.

Sync reads events since its saved cursor and checks settled transactions for later changes to notes and GL codes. It posts submitted Bank Transactions and proposes draft Journal Entries where it can. Keep the report open during reconciliation.

Sync exits `1` whenever it wants a person, even when posting work completed. Read these lines:

- `drafted`: Proposed Journal Entries to review and submit.
- `uncoded`: Settled, non-transfer rows without a GL code, with their age in days.
- `delete`: Obsolete draft proposals, each linked for review and deletion.
- `ATTENTION`: Rows requiring a decision, with the reason.
- `closed`: Rows dated in a closed quarter; they receive no draft voucher and need the quarter reopened. See [Close a quarter](close-a-quarter.md).
- `unlisted`: Spend whose name `vendors.toml` does not list. See [Name a vendor](#name-a-vendor).
- `party`: Existing Bank Transactions still waiting for the party `vendors.toml` gives them.
- `balance`: Each account’s summed settled transactions compared with Mercury’s `currentBalance`; investigate differences.

Use `runningtab <command> --help` for command options.

## Reconcile in ERPNext

Open the Banking workspace, then the Bank Reconciliation Tool.

Review each proposed Journal Entry’s accounts, amount, and remark. Proposals can come from a Mercury GL code, a payee’s submitted voucher history, or a transfer between your accounts. Submit accepted drafts; reviewed drafts can be submitted in bulk.

Submitted vouchers become available as matches. Match each Bank Transaction to its voucher. For an internal transfer, match both Bank Transactions to the single transfer voucher.

For rows without a voucher, use the tool’s create-voucher dialog and complete reconciliation. Mercury revenue codes do not produce coded drafts: a customer payment clears a Sales Invoice through a Payment Entry.

Open every draft under `delete`. Its Bank Transaction has been reconciled to something else. Check for human edits before deleting the obsolete proposal. Resolve remaining `ATTENTION` items using their reported reasons.

## Code uncoded rows

Add the appropriate GL code in Mercury, then sync again:

```sh
runningtab mercury sync --env production --target books
```

The next sync carries the hint to the Bank Transaction. Review new proposals and attention items.

You can also code during reconciliation. A reconciled Bank Transaction, or one whose voucher carries its Mercury transaction id, stops appearing as `uncoded`.

## Name a vendor

A books directory with a `vendors.toml` records each payment's vendor. Sync never guesses one: a payment whose counterparty or memo merchant the file does not list keeps a blank vendor. A card charge or a reimbursement paid out with an unlisted name is reported in the `unlisted` block. A wire or ACH payment carries a vendor once its counterparty id is listed, and until then stays blank without a report, because it may be capital, a transfer or payroll. Each line names a gap and the rows it covers:

```sh
runningtab vendors unlisted --target books
```

The command reads Mercury only, needs no ledger setup, and exits `1` while anything is unlisted. Each line shows what to add to `vendors.toml`:

- `card name not listed`: Paste the `id` under the vendor's `counterparty` list, or add a new `[[vendor]]` table with a `name`.
- `reimbursement name not listed`: Paste the merchant name under the vendor's `reimbursement` list.
- `reimbursement memo names no merchant`: The memo lacks the `Reimbursement for expense at <merchant>` text. Fix the memo in Mercury.
- `no `[[person]]` table for this id`: Add a `[[person]]` table with the `id` as its `counterparty`, and the person's `party_type` and `party`, created by hand in ERPNext.

Lines marked `vendors` under `ATTENTION` report setup the site lacks, each with its fix. A missing Supplier needs `runningtab vendors apply`; a missing dimension needs `runningtab vendors install-dimension`. Until it is fixed, the vendor stays blank.

After editing the file, create the new Suppliers:

```sh
runningtab vendors apply --target books
```

Then run both backfills: `runningtab vendors backfill-bank` fills the party on existing Bank Transactions, and `runningtab vendors backfill-entries` fills the vendor on entries already submitted. A draft gets its vendor from the next sync, which re-plans a draft it still owns, and sync carries the vendor on new rows.

## Check health

```sh
runningtab health --target books
```

Health reads only and prints seven sections, or eight when the books directory has a `vendors.toml`:

- `balance invariant`: Checks account transaction totals against Mercury balances.
- `uncoded spend, aged`: Fails when uncoded, settled, non-transfer rows exceed 14 days.
- `spend without a vendor, aged`: Only with a `vendors.toml`. Lists card charges, reimbursements paid out and payments to a listed counterparty whose ledger entry does not carry its vendor, and fails when an item is older than 14 days. It sits after `uncoded spend, aged`.
- `suspense contents`: Reports the contents and age of suspense account `5299`.
- `pending resolution, aged`: Reports the contents and age of the account the chart tags `pending-resolution`. Fails when the account has held a balance for over 90 days.
- `webhook subscription health`: Currently unavailable because the check is not built.
- `event cursor age`: Fails when the last full sync exceeds seven days or state contains no cursor.
- `closed periods`: Checks close status and compares rebuilt quarter files with stored packages.

Each item in `spend without a vendor, aged` names its fix:

- A name `vendors.toml` does not list: add it to the file. The item clears once the name is listed and the entry carries the vendor.
- An entry submitted without its vendor: run `runningtab vendors backfill-entries`. Listing the name later does not clear it; only tagging the entry does.
- An entry whose lines carry the vendor but whose ledger rows do not: the repost did not finish. Check ERPNext's Repost Accounting Ledger page.
- An entry that names a different vendor, or traces to transactions naming different vendors: a person decides which.
- An untagged entry dated in a closed period: it waits for the reopen procedure.

An item ages from its oldest transaction. A site whose vendor dimension cannot be used reports an error in the site's own words: a missing dimension names `runningtab vendors install-dimension`, and a read the credential may not make names `runningtab access provision`. A malformed `vendors.toml` reports one that names the file. A books directory with no `vendors.toml` has no such section and is unchanged.

Because webhook health is unavailable, `--strict` always exits `1`.

The cursor check needs sync’s default state path: run health on the same machine, as the same user, with the same `XDG_STATE_HOME`, and run sync without `--state`. Before relying on scheduled health alerts, verify that the cursor section reports an age. Missing state produces `N/A`, and health can pass while sync has stopped.

## Handle a contested charge

When you contest a charge, such as fraud, a duplicate, or a service billed after you cancelled it, keep it out of expenses until the dispute is settled:

1. In Mercury, code the transaction to the account the chart tags `pending-resolution`, then sync. Sync drafts a Journal Entry that moves the amount from the bank account into that account.
2. Review and submit the draft. The health section `pending resolution, aged` reads the general ledger, so it does not see the charge until the entry is submitted.
3. If the refund arrives, code it to the same account in Mercury. Sync drafts the reverse entry; submit it and the account returns to zero.
4. If you lose the dispute, journal the amount out of the account by hand in ERPNext. Use a write-off account when the charge was never owed. Use the expense account the charge belongs to when it turns out it was.

The age counts from the last time the account was empty, and the health section fails once the account has held a balance for over 90 days. Resolve the dispute before then, or journal the amount out. A chart that tags no account has nothing to age, and the section passes.

If the site does not have the tagged account yet, the section reports an error that tells you to run `runningtab coa apply`. A credit balance, from a refund coded to the account when its charge was not, is listed with its minus sign and ages the same way. Watch for an unrelated refund coded here for exactly the amount of an open dispute: nothing in the ledger ties a refund to its charge, so the section reads the dispute as cleared and can pass while it is still open.

## Forecast capital

Update `forecast.toml` in your [books directory](../reference/books-directory.md), then review:

```sh
runningtab forecast plan --env production --target books
```

The plan writes nothing. It computes cash needs through the third full month ahead, including opening cash net of the card, dues, floor, total capital call, and each member’s share.

Record the reviewed forecast:

```sh
runningtab forecast apply --env production --target books
```

Apply recomputes the forecast and creates a new Cash Forecast document, preserving earlier forecasts.