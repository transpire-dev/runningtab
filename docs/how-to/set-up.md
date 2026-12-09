# Set up a site

Prepare a disposable ERPNext site with `--target test` first, then repeat on `--target books`. Each site needs a Company created by ERPNext’s setup wizard.

## Books and credentials

Copy [`examples/books/`](https://github.com/transpire-dev/runningtab/tree/main/examples/books) into your own [books directory](../reference/books-directory.md). Configure `books.toml`, `chart.coa`, and `mercury.toml`, including the bot role and user. Set `RUNNINGTAB_BOOKS` to the directory’s path.

Allowlist the disposable site’s host in `site.test_hosts`; keep `site.host` for your real ledger. Map every Mercury account, including the card, in `[accounts]` and `[bank_accounts]`. Bank Account names must follow `<account name> - Mercury`.

| Use | Credential |
| --- | --- |
| Test ERPNext site | `RUNNINGTAB_TEST_URL`, `RUNNINGTAB_TEST_KEY`, and `RUNNINGTAB_TEST_SECRET`: site URL and administrator credentials |
| Books bot | Secret Manager secret named by `secrets.books` |
| Books reader | Secret Manager secret named by `secrets.books_readonly` |
| Books administrator | `RUNNINGTAB_ADMIN_TOKEN`: your System Manager `key:secret` |
| Production Mercury reads | Read-only token in the secret named by `secrets.mercury` |
| Mercury sandbox | `MERCURY_SANDBOX_TOKEN`, created in the sandbox dashboard |
| Production category changes | Temporary full Read and Write token in `MERCURY_ADMIN_TOKEN` |

Configure Google Application Default Credentials for Secret Manager:

```sh
gcloud auth application-default login
```

Every test command uses the test administrator credential. On books, chart planning uses the reader; application and pruning use the bot. Use `runningtab <command> --help` for command options.

## Apply the chart

Preview the changes:

```sh
runningtab coa plan --target test
```

The setup wizard’s stock chart can collide with yours. Review the plan before clearing it.

!!! warning
    `coa clear-stock` deletes accounts. Confirm the configured URL points to the disposable site you can wipe. It refuses once the company’s ledger contains any entry.

```sh
runningtab coa clear-stock --target test
runningtab coa plan --target test
runningtab coa apply --target test
runningtab coa prune --target test
```

Resolve remaining plan refusals before applying. Review each prompt. Pruning retires leftover accounts. Inspect the result in ERPNext’s **Chart of Accounts**.

## Install and provision

Install Cash Forecast before provisioning; access commands refuse when it is missing.

```sh
runningtab forecast install-doctype --target test
runningtab access provision --target test
runningtab access provision --target test --profile reader
runningtab mercury install-fields --target test
runningtab mercury install-bank-accounts --target test
```

Provisioning creates or repairs each identity, mints a key, and checks its effective permissions. Test keys are checked during provisioning; subsequent test commands continue using the administrator credential.

“Machines draft, humans post”: server roles prevent the bot from submitting Journal Entries and Purchase Invoices. Its sole submit exception, Bank Transaction, records a bank statement line and posts nothing to the general ledger. Human reconciliation supplies the accounting treatment.

Repeat setup with `--target books`, supplying `RUNNINGTAB_ADMIN_TOKEN` for administrator steps. Provision the reader and bot before planning and applying the books chart, since those commands use their stored credentials. Verify both:

```sh
runningtab access verify --target books
runningtab access verify --target books --profile reader
```

Standalone verification supports books only.

## Connect Mercury

Practise in Mercury’s sandbox first, using `--env sandbox --target test` where both flags are required. Sandbox with books is refused. The commands below connect production.

Export GL codes and upload the CSV in Mercury’s dashboard:

```sh
runningtab coa export-gl-codes --output gl-codes.csv
runningtab mercury categories plan --env production
```

Review the category plan. Mint a full **Read and Write** token, allowlist your IP, and keep it only for this sitting.

!!! danger "We think this is a bad idea, and we hate it"
    Mercury offers no token scope that can edit categories without also being able to send money. Its custom-token picker has "Fetch Categories" and nothing that writes them, so renaming one dropdown entry takes a full **Read and Write** token: the most dangerous credential the bank issues, for one of the least dangerous changes. We think that is a bad design and we hate it. runningtab works around it the only way it can: it never stores that token, reads it from your shell for one sitting, and expects you to revoke it as soon as `apply` finishes.

In bash or zsh:

```sh
read -rs MERCURY_ADMIN_TOKEN
export MERCURY_ADMIN_TOKEN
runningtab mercury categories plan --env production
runningtab mercury categories apply --env production
unset MERCURY_ADMIN_TOKEN
```

Revoke the token in Mercury’s dashboard even if applying failed. Never store it in Secret Manager or a file. Create one dashboard rule per category, mapping it to the GL code with the same name.

Preview and take the first snapshot:

```sh
runningtab mercury snapshot --env production --target books --dry-run
runningtab mercury snapshot --env production --target books
```

## Record vendors

Each payment's vendor is recorded on the ledger with an accounting dimension that links to Supplier. The dimension is a site setting, so an administrator creates it once per site.

First add Journal Entry to Accounts Settings’ **Repost Allowed DocTypes** in the desk. ERPNext decides when the dimension is created whether its field can change on a submitted entry, so do this before the next step.

Provision the bot and the reader on each site, so both may read what vendors need. The sync reads the vendor side as the bot, and `health` reads it as the reader. Then install the dimension on the test site and on the books, as the administrator:

```sh
runningtab access provision --target test
runningtab access provision --target test --profile reader
runningtab access provision --target books
runningtab access provision --target books --profile reader
runningtab vendors install-dimension --target test
runningtab vendors install-dimension --target books
```

This version grants both roles read on Accounting Dimension, Custom Field and Shareholder. After upgrading to it, re-provision both roles on every site, whether or not the books have a `vendors.toml`. Until you do, a sync reports that the books bot may not read Custom Field and drafts no vendor, and `health` reports the same for the reader.

The command creates a dimension labelled `Vendor` with the fieldname `vendor`. ERPNext adds the field to Journal Entry Account and GL Entry in a background job, so the command waits up to five minutes for both. Re-running it verifies the dimension instead of creating another. It warns when submitted entries cannot be backfilled by repost.

Every vendor in `vendors.toml` also needs a Supplier on the site. Plan what is missing, read it, then apply:

```sh
runningtab vendors plan --target books
runningtab vendors apply --target books
```

`apply` only creates. A Supplier is matched to a vendor by its exact name (case and spacing ignored), and one you made by hand is never renamed, disabled or deleted. A Supplier the file does not name is listed and left. A vendor whose Supplier is disabled, or that has two Suppliers with its name, is a refusal: fix it in the desk and plan again. `plan --require-empty` exits 1 until every vendor has a Supplier.

Bank Transactions posted before `vendors.toml` existed have no party. Print the plan first, as the reader, then apply it as the bot:

```sh
runningtab vendors backfill-bank --target books
runningtab vendors backfill-bank --target books --apply
```

The plan has one `set` line per Bank Transaction that would get a party, and a `left` line for each it will not touch: one that already names another party, is a draft, is cancelled, or is one of several for the same Mercury transaction. `--apply` writes only the `set` lines, after you confirm. Run it again after you add a name to `vendors.toml`.

Journal Entries submitted before the dimension existed carry no vendor. Print the plan, then apply it. Both run as the administrator, because the bot may not change a submitted entry:

```sh
runningtab vendors backfill-entries --target books
runningtab vendors backfill-entries --target books --apply
```

The command reads every Mercury transaction. It refuses before planning until the dimension is installed, Journal Entry is in **Repost Allowed DocTypes**, and **Enable Immutable Ledger** is off. The plan lists every submitted entry under one of three groups, each with its count:

- `vendor to set`: every transaction the entry traces to carries the same listed vendor. `set` lines are what `--apply` writes, and `same` lines already carry the vendor. A `left` line is not touched: a line already names another vendor, the lines carry the vendor but the ledger rows do not (shown with a link to the desk's Repost Accounting Ledger list), or the entry is dated on or before Books Closed Through. A closed-period entry waits for the reopen procedure.
- `blank on purpose`: no transaction the entry traces to carries a vendor or is a card charge or reimbursement paid out, such as a transfer, a member's capital, or a wire whose counterparty is not listed.
- `needs a person`: the vendor cannot be established. For example, no Mercury transaction reaches the entry, a bank line matched to it did not come from Mercury, its vendor is not listed or has no Supplier, its transactions name different vendors, or it mixes a payment that carries a vendor with another movement that does not.

`--apply` asks first, then writes the vendor on the `set` entries and changes nothing else. It leaves an entry a person changed since the plan, one whose period closed since, or one that belongs to another company. Each written entry is printed with its ledger rows as read before the write, because a later plan run confirms the vendor but does not re-check amounts. ERPNext then reposts each entry's ledger rows in a background job, which usually takes under a minute. The command waits up to five minutes, or `--wait SECONDS`, for every written entry's ledger rows to carry the vendor with the same accounts and amounts, and exits 1 if any does not:

- `queued`: the repost has not run yet and nothing is known to be wrong. Run the plan again later.
- `half`: the repost left the entry wrong, for example with changed amounts. It is listed with the desk page `/app/repost-accounting-ledger`, where an administrator can see the repost and its error.
- `not landed`: the site's answer to the write was lost and the entry still does not carry the vendor. The command stops waiting for it shortly after the other entries are confirmed. Run the plan again: it may show the entry already set.

If you interrupt the writes, the command names the entry it was writing and prints that entry's rows as read before the write, because its outcome is unknown. ERPNext refuses to repost an entry covered by a Period Closing Voucher, and the command does not read those vouchers, so such an entry is refused on its own with ERPNext's message and stays listed until the period is reopened.

Continue with [daily reconciliation](daily.md).

## Rotating a key

Re-run `access provision` for the identity, adding `--profile reader` for the reader. Each run rotates its live secret and stores the books replacement after checks pass. A failure while reconciling the role, its grants or the user names the step that failed and says the secret has not rotated; run the command again. A failure minting the key leaves it unknown whether the secret rotated, and a later failure can leave the stored secret stale; address the reported failure, re-provision, and verify.