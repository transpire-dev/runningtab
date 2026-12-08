"""Whether a vendor written on a submitted Journal Entry reaches its ledger rows, on the disposable test site.

Skipped unless RUNNINGTAB_LIVE is set (see `require_live_target` in conftest.py).
`vendors backfill-entries --apply` saves a submitted entry with only its lines'
vendor changed and relies on ERPNext to repost the GL rows in a background job.
No reading of source settles that a REST save of a submitted entry's child
rows passes ERPNext's after-submit validation, or that the site's worker runs
the repost; the unit tests' fake site only does what it was taught. This
proves both, and that the repost leaves every account and amount as it was.

It creates only what it names: the Supplier `runningtab live vendor`, left in
place for the next run, and one two-line Journal Entry dated today. Whether or
not an assertion fails, it waits for the entry's repost to finish, then cancels
and deletes the entry, and warns by name about anything it had to leave: a
Repost Accounting Ledger document links the entry, so the delete may be
refused and a cancelled entry stay behind.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import time
import warnings
from collections.abc import Iterator
from decimal import Decimal

import pytest
from icedcoffee_sync.frappe.client import Client
from icedcoffee_sync.frappe.errors import FrappeError

from runningtab.dimension import install_vendor_dimension
from runningtab.mercury.entries import (
    GL_ENTRY,
    WRITTEN,
    EntryGroup,
    EntryState,
    EntryVerdict,
    apply_entry_vendors,
    classify_entries,
    half_done,
    repost_refusals,
)
from runningtab.mercury.posting import JOURNAL_ENTRY
from runningtab.mercury.session import read_vendor_site
from runningtab.period.lock import read_lock
from runningtab.site import is_test_site
from runningtab.vendors import parse_vendors
from tests.conftest import live_books, require_live_target

pytestmark = pytest.mark.live_runningtab

SUPPLIER_NAME = "runningtab live vendor"


@pytest.fixture
def admin() -> Iterator[Client]:
    """The test site's administrator, allowed to submit and cancel the entry this test makes."""
    config = require_live_target()
    if not is_test_site(live_books().site, config.url):
        # Fail, never skip: this test writes to submitted ledger documents.
        pytest.fail(f"refusing to run against a host not in the books' test_hosts: {config.url}")
    with Client(dataclasses.replace(config, may_submit=True)) as c:
        yield c


@pytest.fixture
def company(admin) -> str:
    rows = admin.list("Company", fields=["name"], limit=2)
    if len(rows) != 1:
        pytest.fail(f"expected exactly one company on the test site, found {len(rows)}")
    return rows[0]["name"]


@pytest.fixture
def supplier(admin) -> str:
    """The Supplier this test tags with, made on the first run and kept for the next."""
    rows = admin.list("Supplier", fields=["name"], filters=[["supplier_name", "=", SUPPLIER_NAME]], limit=2)
    if len(rows) > 1:
        pytest.fail(f"the test site has {len(rows)} Suppliers named {SUPPLIER_NAME!r}; delete all but one")
    if rows:
        return str(rows[0]["name"])
    created = admin.insert("Supplier", {"supplier_name": SUPPLIER_NAME, "supplier_type": "Company"})
    return str(created["name"])


@pytest.fixture
def submitted_entry(admin, company) -> Iterator[str]:
    """A two-line Journal Entry dated today, submitted with no vendor; taken back off the site afterwards."""
    accounts = admin.list(
        "Account",
        fields=["name"],
        filters=[["company", "=", company], ["is_group", "=", 0], ["root_type", "=", "Expense"]],
        limit=2,
    )
    if len(accounts) < 2:
        pytest.fail("the test site needs two postable expense accounts; run the chart apply live test first")
    today = dt.date.today().isoformat()
    created = admin.insert(
        JOURNAL_ENTRY,
        {
            "voucher_type": JOURNAL_ENTRY,
            "company": company,
            "posting_date": today,
            "title": "live-vendor-backfill",
            "accounts": [
                {"account": accounts[0]["name"], "debit_in_account_currency": 1, "credit_in_account_currency": 0},
                {"account": accounts[1]["name"], "debit_in_account_currency": 0, "credit_in_account_currency": 1},
            ],
        },
    )
    name = str(created["name"])
    try:
        admin.submit(admin.get(JOURNAL_ENTRY, name))
        yield name
    finally:
        _take_back(admin, name)


# ERPNext v16 (origin/version-16), erpnext/accounts/doctype/repost_accounting_ledger/:
# a submitted entry whose dimension changes gets a Repost Accounting Ledger
# document listing it in its `vouchers` table of Repost Accounting Ledger Items
# (`voucher_type`, `voucher_no`), inserted and submitted by
# `AccountsController.repost_accounting_entries` (controllers/accounts_controller.py:3461-3467).
# Its `status` (repost_accounting_ledger.py:38-40) is set to "Queued" when the
# job is enqueued (:237) and "In Progress" while it runs (:308), then to a
# final state (:349, `_derive_status` :357). A rehearsal on this site wrote
# the entry and finished its repost in 44 s, so five minutes is ample both for
# `half_done` and before the cleanup cancels.
REPOST_LEDGER = "Repost Accounting Ledger"
REPOST_ITEMS = "Repost Accounting Ledger Items"
REPOST_PENDING = frozenset({"", "Queued", "In Progress"})
REPOST_WAIT_S = 300.0
REPOST_POLL_S = 10.0


def _pending_reposts(admin: Client, entry: str) -> list[str]:
    rows = admin.list(
        REPOST_LEDGER,
        fields=["name", "status"],
        filters=[[REPOST_ITEMS, "voucher_no", "=", entry], ["docstatus", "=", 1]],
        limit=100,
    )
    return [str(row["name"]) for row in rows if str(row.get("status") or "") in REPOST_PENDING]


def _take_back(admin: Client, entry: str) -> None:
    """Cancel and delete the entry, never while its repost may still run, and warn about whatever stays."""
    try:
        docstatus = int(admin.get(JOURNAL_ENTRY, entry)["docstatus"])
        if docstatus == 1:
            deadline = time.monotonic() + REPOST_WAIT_S
            while (pending := _pending_reposts(admin, entry)) and time.monotonic() < deadline:
                time.sleep(REPOST_POLL_S)
            if pending:
                warnings.warn(
                    f"left Journal Entry {entry} submitted: its repost ({', '.join(pending)}) was still pending "
                    f"after {REPOST_WAIT_S:.0f}s, and cancelling under it could break the repost",
                    stacklevel=2,
                )
                return
            admin.cancel(JOURNAL_ENTRY, entry)
    except FrappeError as exc:
        warnings.warn(f"left Journal Entry {entry} on the site, not cancelled: {exc.message}", stacklevel=2)
        return
    try:
        admin.delete(JOURNAL_ENTRY, entry)
    except FrappeError as exc:
        warnings.warn(
            f"left Journal Entry {entry} on the site, cancelled but not deleted: {exc.message} "
            f"(a {REPOST_LEDGER} document may link it)",
            stacklevel=2,
        )


def _live_rows(admin: Client, entry: str, field: str) -> list[dict]:
    return admin.list(
        GL_ENTRY,
        fields=["name", "account", "debit", "credit", field],
        filters=[["voucher_type", "=", JOURNAL_ENTRY], ["voucher_no", "=", entry], ["is_cancelled", "=", 0]],
        limit=100,
    )


def _amounts(rows: list[dict]) -> list[tuple[str, Decimal, Decimal]]:
    return sorted((str(r["account"]), Decimal(str(r["debit"])), Decimal(str(r["credit"]))) for r in rows)


# The suite's 180 s timeout covers teardown too: `half_done` may wait 300 s
# for the repost, and `_take_back` up to 300 s more before cancelling.
@pytest.mark.timeout(2 * REPOST_WAIT_S + 100)
def test_a_vendor_written_on_a_submitted_entry_reaches_its_ledger_rows_unchanged(
    admin, company, supplier, submitted_entry
) -> None:
    report = install_vendor_dimension(admin)
    field = report.fieldname
    assert report.editable_after_submit
    assert repost_refusals(admin, field) == []

    before = _live_rows(admin, submitted_entry, field)
    assert len(before) == 2
    assert all(not row.get(field) for row in before)

    doc = admin.get(JOURNAL_ENTRY, submitted_entry)
    verdict = EntryVerdict(
        journal_entry=submitted_entry,
        posting_date=dt.date.fromisoformat(str(doc["posting_date"])),
        transaction_ids=(),
        group=EntryGroup.VENDOR,
        state=EntryState.SET,
        supplier=supplier,
        reason="live test",
        lines=tuple((str(line["name"]), str(line["account"]), "") for line in doc["accounts"]),
        modified=str(doc["modified"]),
        ledger_rows=tuple((str(row["name"]), str(row["account"]), "") for row in before),
    )
    writes = apply_entry_vendors(admin, [verdict], field, company=company)
    assert [write.result for write in writes] == [WRITTEN]
    assert half_done(admin, writes, field, timeout_s=REPOST_WAIT_S, poll_s=REPOST_POLL_S) == []

    after = _live_rows(admin, submitted_entry, field)
    assert len(after) == len(before)
    assert _amounts(after) == _amounts(before)
    assert all(row[field] == supplier for row in after)

    # The plan's joined reads on a real site: the entry's lines come back
    # once each, in the entry's order, with the entry's own `modified`.
    doc = admin.get(JOURNAL_ENTRY, submitted_entry)
    site = read_vendor_site(admin, parse_vendors("", source="vendors.toml"), own_account_ids=())
    verdicts = classify_entries(admin, [], site, read_lock(admin, company), own_account_ids=(), company=company)
    (planned,) = [verdict for verdict in verdicts if verdict.journal_entry == submitted_entry]
    ordered = sorted(doc["accounts"], key=lambda line: int(line["idx"]))
    assert [(name, account) for name, account, _ in planned.lines] == [
        (str(line["name"]), str(line["account"])) for line in ordered
    ]
    assert planned.modified == str(doc["modified"])
