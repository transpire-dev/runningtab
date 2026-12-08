# Books directory

Every command reads a books directory selected by `--books DIR` or `RUNNINGTAB_BOOKS`. The flag takes precedence and goes before the command:

```sh
runningtab --books DIR coa plan --target test
```

Use `runningtab <command> --help` for command options.

The directory must contain `books.toml`, `chart.coa`, `mercury.toml`, `forecast.toml`, and `qbo.toml`. The chart document’s path comes from `books.toml`. The complete [example directory](https://github.com/transpire-dev/runningtab/tree/main/examples/books) uses made-up hosts, projects, secrets, buckets, and account IDs.

## `books.toml`

This file identifies the books, ledger, credentials, record storage, and users. All keys below are required; unknown keys are refused. Strings must contain non-whitespace text.

| Key | Type | Purpose |
| --- | --- | --- |
| `name` | String | Manifest name and Mercury ingest state namespace. |
| `chart_doc` | String | Chart document path; relative paths start at the books directory. |
| `site.host` | String | Ledger host. |
| `site.test_hosts` | String array | Hosts permitted for the test target. |
| `secrets.project` | String | Secret Manager project. |
| `secrets.books` | String | Secret ID for the bot’s ledger key. |
| `secrets.books_readonly` | String | Secret ID for the reader’s ledger key. |
| `secrets.mercury` | String | Secret ID for the read-only Mercury token. |
| `secrets.test_admin` | String | Secret ID for a test-site System Manager key. |
| `record_buckets.books` | String | Closed-quarter package bucket for books. |
| `record_buckets.test` | String | Closed-quarter package bucket for test. |
| `bot.role` | String | Role that drafts and applies. |
| `bot.user` | String | Bot identity. |
| `bot.first_name` | String | Bot’s first name. |
| `reader.role` | String | Read-only role. |
| `reader.user` | String | Reader identity. |
| `reader.first_name` | String | Reader’s first name. |
| `fence.probe_role` | String | Company bypass role for proving the close-lock fence; nobody may hold it. |

Credential values belong in Secret Manager. The bot and reader need different users and roles. The probe role must differ from both roles, `Guest`, and `All`. Test hosts must differ from the ledger host.

## `chart.coa`

The chart is a versioned account outline. Account lines contain a digit-only number, a name, and optional comma-separated tags. Roots start at column one; each child level adds two spaces.

This excerpt comes from the example:

```text
1000 Assets                                                   [root: Asset]
     > Root.
  1100 Current Assets
    1110 Bank Accounts
      1111 Operating Checking                                 [Bank]
           > The account the business runs through. Customer payments land
           > here and most bills are paid from here.
```

Accounts with children become groups; accounts without children are postable. Account numbers must be unique.

Each root requires a `root:` tag. The chart must have exactly one root for each of `Asset`, `Liability`, `Equity`, `Income`, and `Expense`. Children inherit their root type.

Each tag block permits one root tag, one account-type tag, and one each of `no-bank-line` and `pending-resolution`. An ERPNext account-type tag, such as `Bank` or `Receivable`, sets the account type. Unknown types are refused. `no-bank-line` omits an account from Mercury category selection for period-end or adjustment journals. `pending-resolution` marks the one account that holds charges the company is contesting, such as fraud, a duplicate, or a service billed after cancellation. A chart has at most one such account; it must be postable, cannot also be `no-bank-line`, and must sit under the `Asset` root, because the company is owed the contested money. It cannot carry the `Receivable` or `Payable` account type: the drafted Journal Entry names no party, and ERPNext refuses a line on those accounts without one. The tag has three effects:

- Mercury category management offers the account as a category, visible for card spend and for other transactions, not for reimbursements.
- Sync drafts the same two-line Journal Entry for a transaction coded to it that it drafts for an expense. A refund coded to it drafts the reverse.
- `runningtab health` reports the account's contents and age in the `pending resolution, aged` section. Age counts from the last time the account was empty. The section fails when the account has held a balance for more than 90 days, and passes when it is empty.

Lines beginning with `>` add notes to the preceding account. Consecutive note lines join with spaces and supply the chart document’s “What goes here” column. Use bold text and code spans for formatting. Blank lines and lines beginning with `#` are ignored.

A single `[defaults]` block comes last. Entries use `field = number`, with unquoted account numbers referencing existing postable accounts. All fields shown in the [example chart](https://github.com/transpire-dev/runningtab/blob/main/examples/books/chart.coa) are required; additional fields are refused. The chart also requires postable Expense account `5299` for suspense.

See [Why a written chart](../explanation/why-a-written-chart.md).

## `mercury.toml`

Two tables map Mercury account IDs or reported names:

- `[accounts]` maps to chart account numbers as strings.
- `[bank_accounts]` maps to ERPNext Bank Account document names.

Supply mappings for every Mercury account, including savings and credit accounts. Exact IDs take precedence over names. Bank Transactions attach to the documents named in `[bank_accounts]`.

`[categories]` and `[posting]` are refused. Mercury’s GL code travels as a hint; the person reconciling selects the account.

## `forecast.toml`

This file describes recurring expenses and capital-call members.

| Key | Requirement and meaning |
| --- | --- |
| `call.members` | Required list of postable member capital accounts beginning with `31`. |
| `call.floor` | Optional non-negative cash floor. |
| `line.name` | Required unique expense name. |
| `line.kind` | Required; `"expense"`. |
| `line.account` | Required postable account beginning with `5`. |
| `line.paid` | Required; `"mercury"` or `"reimbursed"`. |
| `line.match` | Matching names; required for Mercury payments. |
| `line.cadence` | Required; `"monthly"` or `"yearly"`. |
| `line.day` / `line.on` | Monthly day or yearly TOML date. |
| `line.amount` / `line.low`, `line.high` | Fixed amount or range; computation uses `high`. |
| `line.starts`, `line.ends` | Optional due-date bounds. |

Use a `[call]` table and one `[[line]]` table per expense. Capital calls divide evenly among members, rounding each share up to the cent. Without `floor`, the largest owed charge sets the floor.

## `qbo.toml`

This file maps accounts for `period export`. Its required tables are `[types]` for accepted type/detail pairs, `[accounts]` for ordinary account mappings, `[builtin]` for QBO built-ins, and `[clearing]` for `QBO Import Clearing`.

Every postable account must appear exactly once across `[accounts]` and `[builtin]`. See the [example mapping](https://github.com/transpire-dev/runningtab/blob/main/examples/books/qbo.toml).

## `vendors.toml`

This optional file names the vendor of each payment so the ledger can carry it. A books directory without it behaves as it did before.

```toml
# One [[vendor]] table per vendor. The name is any text, dots and spaces included.
[[vendor]]
name = "Example Editor"
# Mercury counterparty ids that resolve to this vendor.
counterparty = [
  "cp_editor",  # a note for you; runningtab ignores it
]

[[vendor]]
name = "Example.net"
# Merchant names as a reimbursement memo spells them; no counterparty id is needed.
reimbursement = ["Example Net LLC"]

# One [[person]] table per member repaid by reimbursement.
[[person]]
counterparty = "cp_member_1"  # the member's Mercury counterparty id
party_type = "Shareholder"    # the ERPNext party type of the person
party = "SH-0001"             # the person's ERPNext record, created by hand
```

| Key | Meaning |
| --- | --- |
| `[[vendor]]` `name` | Required. The vendor's name, any non-empty text. Two vendors whose names differ only in case or runs of spaces are refused. |
| `[[vendor]]` `counterparty` | Optional list of Mercury counterparty ids of this vendor: card merchants, and wire or ACH recipients once listed. |
| `[[vendor]]` `reimbursement` | Optional list of merchant names as they appear in a reimbursement memo (`Reimbursement for expense at <name>`). Case and runs of spaces are ignored. |
| `[[person]]` `counterparty` | Required. The Mercury counterparty id of a member repaid by reimbursement. |
| `[[person]]` `party_type`, `party` | Required. The ERPNext party type and party of the person, created by hand. |

A counterparty id is not guessed: `runningtab vendors unlisted` and the `unlisted` block of a sync print each unlisted card name as `id <counterparty id>`, ready to paste.

A payment carries a vendor when its counterparty id is listed, whatever its kind or sign: a card charge, a refund, a wire or an ACH payment. A reimbursement paid out carries the vendor its memo's merchant is listed under; a reimbursement paid back carries none. A movement between the books' own Mercury accounts never carries a vendor, even if its id is listed.

Only card rows and reimbursements paid out are reported while their name is unlisted. An unlisted wire or ACH payment stays blank and is not reported, because it may be capital, a transfer or payroll; list its counterparty id when it is a vendor.

Ids win: a vendor's name is a label, and a counterparty id resolves the same whatever Mercury calls the merchant today. Each vendor name, counterparty id, reimbursement name and person id may appear once in the whole file. Listing one twice, under two vendors or as both a vendor's counterparty id and a person, is refused when the file loads, as is any unknown key.

## Chart document

The document at `chart_doc` combines explanatory prose with generated regions:

```markdown
<!-- chart:table 1000 -->
<!-- chart:end -->

<!-- chart:defaults -->
<!-- chart:end -->
```

A table marker generates that account’s subtree. The defaults marker generates Company settings. `chart render-doc` replaces content inside the markers and preserves surrounding prose. Edit account data in `chart.coa`; edit explanatory prose outside the markers.