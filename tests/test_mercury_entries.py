"""Accounting for every submitted Journal Entry's vendor, before any of them is written.

Entries are built with the real `journal_entry(...)` and stored on the fake
site as a person would have left them: submitted, with named lines, and with
the GL Entry rows ERPNext made from those lines. Transactions are the captured
Mercury fixtures, `dataclasses.replace`d where a case needs a field they do
not carry.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import inspect
import itertools
import json
from decimal import Decimal

import httpx2
import pytest
from icedcoffee_sync.frappe.client import Client

from runningtab.mercury.entries import (
    EntryGroup,
    EntryState,
    EntryVerdict,
    EntryWrite,
    WriteOutcomeUnknownError,
    apply_entry_vendors,
    classify_entries,
    half_done,
    may_still_land,
    repost_refusals,
)
from runningtab.mercury.models import Transaction
from runningtab.mercury.posting import JOURNAL_ENTRY, TRANSACTION_ID_FIELD, PostingContext
from runningtab.mercury.vouchers import journal_entry
from runningtab.period.lock import LockState
from runningtab.vendors import VendorSite, parse_vendors
from tests.conftest import example_vendors
from tests.test_mercury_posting import _Site
from tests.test_mercury_vouchers import SITE, rows

OWN = ["acct_chk_1", "acct_chk_2", "acct_credit_1"]
OPEN = LockState(closed_through=None, bypass_role=None)
GL_ENTRY = "GL Entry"
FIELD = "vendor"


@pytest.fixture
def site() -> _Site:
    return _Site()


@pytest.fixture
def ledger(site: _Site):
    with Client(SITE, transport=httpx2.MockTransport(site.handler)) as client:
        yield client


def vendor_site(*, suppliers: dict[str, str] | None = None, dimension_field: str | None = FIELD, vendors=None):
    """The site as a run sees it: Microsoft has its Supplier unless `suppliers` says otherwise."""
    return VendorSite(
        vendors=example_vendors() if vendors is None else vendors,
        suppliers={"Microsoft": "Microsoft"} if suppliers is None else suppliers,
        dimension_field=dimension_field,
        people_present=frozenset(),
        problems=(),
        own_account_ids=frozenset(OWN),
    )


def submit(
    site: _Site,
    name: str,
    transaction: Transaction,
    number: str,
    ctx: PostingContext,
    *,
    vendors: tuple[str | None, str | None] = (None, None),
    ledger_vendors: tuple[str | None, str | None] | None = None,
    linked: bool = True,
    docstatus: int = 1,
    with_ledger_rows: bool = True,
) -> None:
    """A Journal Entry a person submitted, and the GL rows ERPNext made from its lines.

    `vendors` is what each line carries; `ledger_vendors` what each GL row
    carries, the lines' values unless a repost is told to have failed.
    `with_ledger_rows=False` leaves the entry with no live GL rows at all.
    """
    doc = journal_entry(transaction, number, ctx)
    if not linked:
        doc.pop(TRANSACTION_ID_FIELD)
    for index, (line, vendor) in enumerate(zip(doc["accounts"], vendors, strict=True)):
        line["name"] = f"{name}-line-{index}"
        if vendor is not None:
            line[FIELD] = vendor
    site.documents[(JOURNAL_ENTRY, name)] = {**doc, "docstatus": docstatus, "modified": f"{name}-modified"}
    if docstatus != 1 or not with_ledger_rows:
        return
    for index, (line, vendor) in enumerate(zip(doc["accounts"], ledger_vendors or vendors, strict=True)):
        site.documents[(GL_ENTRY, f"GL-{name}-{index}")] = {
            "voucher_type": JOURNAL_ENTRY,
            "voucher_no": name,
            "company": doc["company"],
            "is_cancelled": 0,
            "account": line["account"],
            "debit": line["debit_in_account_currency"],
            "credit": line["credit_in_account_currency"],
            FIELD: vendor,
        }


def reconcile(
    site: _Site, name: str, transaction_id: str | None, entry: str, *, status: str = "Reconciled", docstatus: int = 1
) -> None:
    """A Bank Transaction a person matched to `entry` in the Bank Reconciliation Tool.

    With `transaction_id` None it is a bank line the sync never posted: a hand
    import or a statement upload. ERPNext calls a bank line `Reconciled` only
    once it is fully allocated; a partly allocated one is `Unreconciled`.
    """
    site.documents[("Bank Transaction", name)] = {
        "docstatus": docstatus,
        "status": status,
        TRANSACTION_ID_FIELD: transaction_id,
        "payment_entries": [{"payment_document": JOURNAL_ENTRY, "payment_entry": entry}],
    }


# The company `posting_ctx` drafts for; every entry `submit` stores is its.
COMPANY = "Transpire"


def classify(
    ledger, site_: VendorSite | None = None, lock: LockState = OPEN, transactions=None, company: str = COMPANY
) -> list[EntryVerdict]:
    return classify_entries(
        ledger,
        list(rows().values()) if transactions is None else transactions,
        vendor_site() if site_ is None else site_,
        lock,
        own_account_ids=OWN,
        company=company,
    )


def only(verdicts: list[EntryVerdict]) -> EntryVerdict:
    assert len(verdicts) == 1, verdicts
    return verdicts[0]


def requests_for(site: _Site, doctype: str) -> list[httpx2.Request]:
    return [r for r in site.requests if r.url.path.replace("%20", " ").endswith(f"/{doctype}")]


# --- a vendor to set ----------------------------------------------------------


def test_a_traced_card_charge_with_blank_lines_is_a_vendor_to_set(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.state, verdict.supplier) == (EntryGroup.VENDOR, EntryState.SET, "Microsoft")
    assert verdict.journal_entry == "JE-1"
    assert verdict.posting_date == dt.date(2026, 8, 10)
    assert verdict.transaction_ids == ("txn_card_saas",)
    assert verdict.modified == "JE-1-modified"
    assert [value for _, _, value in verdict.lines] == ["", ""]
    assert [name for name, _, _ in verdict.lines] == ["JE-1-line-0", "JE-1-line-1"]
    assert [value for _, _, value in verdict.ledger_rows] == ["", ""]
    assert {name for name, _, _ in verdict.ledger_rows} == {"GL-JE-1-0", "GL-JE-1-1"}


def test_an_entry_already_tagged_is_already_set(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx, vendors=("Microsoft", "Microsoft"))
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.state) == (EntryGroup.VENDOR, EntryState.SAME)


def test_a_line_naming_another_vendor_is_left(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx, vendors=("JetBrains", None))
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.state) == (EntryGroup.VENDOR, EntryState.OTHER)


def test_a_ledger_row_naming_another_vendor_is_left(posting_ctx, ledger, site) -> None:
    submit(
        site,
        "JE-1",
        rows()["txn_card_saas"],
        "5204",
        posting_ctx,
        vendors=("Microsoft", "Microsoft"),
        ledger_vendors=("Microsoft", "JetBrains"),
    )
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.state) == (EntryGroup.VENDOR, EntryState.OTHER)


def test_lines_tagged_and_a_ledger_row_blank_is_half_done(posting_ctx, ledger, site) -> None:
    # ERPNext reposts a submitted entry's GL rows in a background job; one
    # that failed leaves the lines saying Microsoft and the ledger not.
    submit(
        site,
        "JE-1",
        rows()["txn_card_saas"],
        "5204",
        posting_ctx,
        vendors=("Microsoft", "Microsoft"),
        ledger_vendors=("Microsoft", None),
    )
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.state) == (EntryGroup.VENDOR, EntryState.HALF)
    assert sorted(value for _, _, value in verdict.ledger_rows) == ["", "Microsoft"]


def test_an_entry_reached_only_through_its_reconciled_bank_line_is_traced(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx, linked=False)
    reconcile(site, "BT-1", "txn_card_saas", "JE-1")
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.state, verdict.supplier) == (EntryGroup.VENDOR, EntryState.SET, "Microsoft")
    assert verdict.transaction_ids == ("txn_card_saas",)


def test_a_card_refund_from_a_listed_vendor_is_a_vendor_to_set(posting_ctx, ledger, site) -> None:
    # A refund offsets the charge in Microsoft's total, so it names Microsoft too.
    refund = dataclasses.replace(rows()["txn_card_saas"], id="txn_refund", amount=-rows()["txn_card_saas"].amount)
    submit(site, "JE-1", refund, "5204", posting_ctx)
    verdict = only(classify(ledger, transactions=[refund]))
    assert (verdict.group, verdict.state, verdict.supplier) == (EntryGroup.VENDOR, EntryState.SET, "Microsoft")


def reimbursement(amount_sign: int) -> Transaction:
    """A reimbursement whose memo names JetBrains, a listed merchant, paid out or (sign +1) paid back."""
    row = rows()["txn_card_ai"]
    return dataclasses.replace(
        row,
        id="txn_reimbursement",
        kind="expenseReimbursement",
        amount=amount_sign * abs(row.amount),
        external_memo="Reimbursement for expense at JetBrains s.r.o.",
        counterparty_id="cp_member_1",
        counterparty_name="Member One",
    )


def test_a_reimbursement_naming_a_listed_merchant_is_a_vendor_to_set(posting_ctx, ledger, site) -> None:
    repaid = reimbursement(-1)
    submit(site, "JE-1", repaid, "5204", posting_ctx)
    both = vendor_site(suppliers={"Microsoft": "Microsoft", "JetBrains": "JetBrains Supplier"})
    verdict = only(classify(ledger, both, transactions=[repaid]))
    assert (verdict.group, verdict.state, verdict.supplier) == (
        EntryGroup.VENDOR,
        EntryState.SET,
        "JetBrains Supplier",
    )


def test_money_coming_back_as_a_reimbursement_is_blank_on_purpose(posting_ctx, ledger, site) -> None:
    returned = reimbursement(+1)
    submit(site, "JE-1", returned, "5204", posting_ctx)
    both = vendor_site(suppliers={"Microsoft": "Microsoft", "JetBrains": "JetBrains Supplier"})
    verdict = only(classify(ledger, both, transactions=[returned]))
    assert (verdict.group, verdict.state, verdict.supplier) == (EntryGroup.ON_PURPOSE, None, None)


def test_tagged_lines_with_no_live_ledger_rows_is_half_done(posting_ctx, ledger, site) -> None:
    # A submitted entry always has GL rows. Calling this SET would plan a
    # write that changes nothing, run after run, and nobody would look.
    submit(
        site,
        "JE-1",
        rows()["txn_card_saas"],
        "5204",
        posting_ctx,
        vendors=("Microsoft", "Microsoft"),
        with_ledger_rows=False,
    )
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.state) == (EntryGroup.VENDOR, EntryState.HALF)
    assert verdict.ledger_rows == ()


def test_blank_lines_with_no_live_ledger_rows_is_still_to_set_or_closed(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx, with_ledger_rows=False)
    assert only(classify(ledger)).state == EntryState.SET
    assert only(classify(ledger, lock=CLOSED_AUGUST)).state == EntryState.CLOSED


# --- closed periods -----------------------------------------------------------

CLOSED_AUGUST = LockState(closed_through=dt.date(2026, 8, 31), bypass_role=None)


def test_an_entry_in_a_closed_period_is_listed_as_closed(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    verdict = only(classify(ledger, lock=CLOSED_AUGUST))
    assert verdict.posting_date == dt.date(2026, 8, 10)
    assert (verdict.group, verdict.state) == (EntryGroup.VENDOR, EntryState.CLOSED)


def test_a_fully_tagged_entry_in_a_closed_period_is_already_set(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx, vendors=("Microsoft", "Microsoft"))
    verdict = only(classify(ledger, lock=CLOSED_AUGUST))
    assert (verdict.group, verdict.state) == (EntryGroup.VENDOR, EntryState.SAME)


# --- blank on purpose ---------------------------------------------------------


def test_transfers_and_member_capital_are_blank_on_purpose(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_transfer_out"], "1112", posting_ctx)
    capital = dataclasses.replace(rows()["txn_deposit"], gl_code_name="3110 - Capital Contribution – Member 1")  # noqa: RUF001
    submit(site, "JE-2", capital, "3110", posting_ctx)
    verdicts = {v.journal_entry: v for v in classify(ledger, transactions=[rows()["txn_transfer_out"], capital])}
    assert {name: (v.group, v.state, v.supplier) for name, v in verdicts.items()} == {
        "JE-1": (EntryGroup.ON_PURPOSE, None, None),
        "JE-2": (EntryGroup.ON_PURPOSE, None, None),
    }
    assert verdicts["JE-1"].reason == "internalTransfer: not a card charge or reimbursement"
    assert verdicts["JE-2"].reason == "incomingPayment: not a card charge or reimbursement"


# --- needs a person -----------------------------------------------------------


def test_unlisted_and_untraced_entries_need_a_person(posting_ctx, ledger, site) -> None:
    only_microsoft = parse_vendors(
        '[[vendor]]\nname = "Microsoft"\ncounterparty = ["cp_workspace"]\n', source="vendors.toml"
    )
    submit(site, "JE-1", rows()["txn_card_ai"], "5204", posting_ctx)
    submit(site, "JE-2", rows()["txn_card_saas"], "5204", posting_ctx, linked=False)
    verdicts = {v.journal_entry: v for v in classify(ledger, vendor_site(vendors=only_microsoft))}
    assert {name: (v.group, v.state, v.supplier) for name, v in verdicts.items()} == {
        "JE-1": (EntryGroup.NEEDS_PERSON, None, None),
        "JE-2": (EntryGroup.NEEDS_PERSON, None, None),
    }
    assert "card name not listed: JetBrains" in verdicts["JE-1"].reason
    assert verdicts["JE-2"].reason == "no Mercury transaction reaches it"
    assert verdicts["JE-2"].transaction_ids == ()


def test_a_listed_vendor_without_a_supplier_needs_a_person(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_ai"], "5204", posting_ctx)
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.supplier) == (EntryGroup.NEEDS_PERSON, None)
    assert verdict.reason == "vendors.toml names JetBrains but the site has no Supplier"


def test_transactions_naming_different_vendors_need_a_person(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    reconcile(site, "BT-1", "txn_card_ai", "JE-1")
    both = vendor_site(suppliers={"Microsoft": "Microsoft", "JetBrains": "JetBrains"})
    verdict = only(classify(ledger, both))
    assert (verdict.group, verdict.supplier) == (EntryGroup.NEEDS_PERSON, None)
    assert verdict.reason == "its transactions name different vendors"
    assert verdict.transaction_ids == ("txn_card_ai", "txn_card_saas")


def test_spend_traced_with_a_transfer_needs_a_person(posting_ctx, ledger, site) -> None:
    # Tagging the whole entry Microsoft would name a vendor on the transfer too.
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    reconcile(site, "BT-1", "txn_transfer_out", "JE-1")
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.supplier) == (EntryGroup.NEEDS_PERSON, None)
    assert verdict.reason == "txn_transfer_out is internalTransfer: not a card charge or reimbursement"


def wire_to_microsoft(sign: int = -1) -> Transaction:
    """A wire to (sign -1) or from (+1) the counterparty listed under Microsoft."""
    wire = rows()["txn_wire_payroll"]
    return dataclasses.replace(wire, id="txn_wire_microsoft", counterparty_id="cp_workspace", amount=sign * 500.0)


def test_a_wire_to_a_listed_counterparty_is_a_vendor_to_set(posting_ctx, ledger, site) -> None:
    wire = wire_to_microsoft()
    submit(site, "JE-1", wire, "5204", posting_ctx)
    verdict = only(classify(ledger, transactions=[wire]))
    assert (verdict.group, verdict.state, verdict.supplier) == (EntryGroup.VENDOR, EntryState.SET, "Microsoft")


def test_a_refund_by_wire_from_a_listed_counterparty_is_a_vendor_to_set(posting_ctx, ledger, site) -> None:
    refund = wire_to_microsoft(+1)
    submit(site, "JE-1", refund, "5204", posting_ctx)
    verdict = only(classify(ledger, transactions=[refund]))
    assert (verdict.group, verdict.supplier) == (EntryGroup.VENDOR, "Microsoft")


def test_an_unlisted_wire_is_blank_on_purpose(posting_ctx, ledger, site) -> None:
    # It may be capital, a transfer or payroll; it carries a vendor once the
    # file lists its counterparty, and until then nobody is asked about it.
    wire = rows()["txn_wire_payroll"]
    submit(site, "JE-1", wire, "5204", posting_ctx)
    verdict = only(classify(ledger, transactions=[wire]))
    assert (verdict.group, verdict.state, verdict.supplier) == (EntryGroup.ON_PURPOSE, None, None)


def test_a_listed_wire_traced_with_a_transfer_needs_a_person(posting_ctx, ledger, site) -> None:
    wire = wire_to_microsoft()
    submit(site, "JE-1", wire, "5204", posting_ctx)
    reconcile(site, "BT-1", "txn_transfer_out", "JE-1")
    verdict = only(classify(ledger, transactions=[wire, rows()["txn_transfer_out"]]))
    assert (verdict.group, verdict.supplier) == (EntryGroup.NEEDS_PERSON, None)
    assert verdict.reason == "txn_transfer_out is internalTransfer: not a card charge or reimbursement"


def test_an_own_account_transfer_never_resolves_even_when_its_id_is_listed(posting_ctx, ledger, site) -> None:
    listing_own = parse_vendors(
        '[[vendor]]\nname = "Microsoft"\ncounterparty = ["acct_chk_2"]\n', source="vendors.toml"
    )
    submit(site, "JE-1", rows()["txn_transfer_out"], "1112", posting_ctx)
    verdict = only(classify(ledger, vendor_site(vendors=listing_own), transactions=[rows()["txn_transfer_out"]]))
    assert (verdict.group, verdict.supplier) == (EntryGroup.ON_PURPOSE, None)


def test_an_entry_naming_a_transaction_not_read_needs_a_person(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    verdict = only(classify(ledger, transactions=[]))
    assert (verdict.group, verdict.supplier) == (EntryGroup.NEEDS_PERSON, None)
    assert verdict.reason == "Mercury transaction txn_card_saas was not read"
    assert verdict.transaction_ids == ("txn_card_saas",)


def test_an_entry_paid_by_a_bank_line_the_sync_never_posted_needs_a_person(posting_ctx, ledger, site) -> None:
    # The entry's own id names Microsoft, but a hand-imported bank line is
    # matched to it too, and nothing says what that money was.
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    assert only(classify(ledger)).group == EntryGroup.VENDOR
    reconcile(site, "BT-HAND", None, "JE-1")
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.state, verdict.supplier) == (EntryGroup.NEEDS_PERSON, None, None)
    assert verdict.reason == "bank line BT-HAND has no Mercury transaction"
    assert verdict.transaction_ids == ("txn_card_saas",)


def test_an_entry_reached_only_by_a_bank_line_the_sync_never_posted_needs_a_person(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx, linked=False)
    reconcile(site, "BT-HAND", None, "JE-1")
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.reason) == (EntryGroup.NEEDS_PERSON, "bank line BT-HAND has no Mercury transaction")


# A bank line ERPNext has partly allocated is submitted but not `Reconciled`,
# and it pays the entry it is allocated to all the same.


def test_an_entry_also_paid_by_a_partly_allocated_bank_line_without_an_id_needs_a_person(
    posting_ctx, ledger, site
) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    reconcile(site, "BT-HAND", None, "JE-1", status="Unreconciled")
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.reason) == (EntryGroup.NEEDS_PERSON, "bank line BT-HAND has no Mercury transaction")


def test_an_entry_also_paid_by_a_partly_allocated_bank_line_of_another_vendor_needs_a_person(
    posting_ctx, ledger, site
) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    reconcile(site, "BT-1", "txn_card_ai", "JE-1", status="Unreconciled")
    both = vendor_site(suppliers={"Microsoft": "Microsoft", "JetBrains": "JetBrains"})
    verdict = only(classify(ledger, both))
    assert (verdict.group, verdict.reason) == (EntryGroup.NEEDS_PERSON, "its transactions name different vendors")


def test_a_cancelled_bank_line_pays_no_entry(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    reconcile(site, "BT-HAND", None, "JE-1", status="Cancelled", docstatus=2)
    verdict = only(classify(ledger))
    assert (verdict.group, verdict.state, verdict.supplier) == (EntryGroup.VENDOR, EntryState.SET, "Microsoft")


# --- one company at a time --------------------------------------------------------


def test_another_companys_entry_gets_no_verdict_and_is_never_written(posting_ctx, ledger, site) -> None:
    # Two companies, the other one closed: its entry must not be judged
    # against this company's open books, nor written under this company's lock.
    lock_company(site)
    site.documents[("Company", "Other Co")] = {
        "accounts_frozen_till_date": "2026-12-31",
        "role_allowed_for_frozen_entries": None,
    }
    other = dataclasses.replace(posting_ctx, company="Other Co")
    submit(site, "JE-OURS", rows()["txn_card_saas"], "5204", posting_ctx)
    submit(site, "JE-THEIRS", rows()["txn_card_ai"], "5204", other)
    both = vendor_site(suppliers={"Microsoft": "Microsoft", "JetBrains": "JetBrains"})

    assert [verdict.journal_entry for verdict in classify(ledger, both)] == ["JE-OURS"]

    # A verdict made for the other company, applied as this one, is refused.
    theirs = only(classify(ledger, both, company="Other Co"))
    assert theirs.state == EntryState.SET
    site.requests.clear()
    (write,) = apply(ledger, [theirs])
    assert write.result == "belongs to another company; left"
    assert write.ledger_before == ()
    assert puts(site) == []


# --- every entry, once --------------------------------------------------------


def test_every_submitted_entry_gets_exactly_one_verdict(posting_ctx, ledger, site) -> None:
    submit(site, "JE-3", rows()["txn_card_saas"], "5204", posting_ctx)
    submit(site, "JE-1", rows()["txn_transfer_out"], "1112", posting_ctx)
    submit(site, "JE-2", rows()["txn_card_ai"], "5204", posting_ctx, linked=False)
    submit(site, "JE-4", rows()["txn_card_saas"], "5204", posting_ctx, docstatus=0)
    submit(site, "JE-5", rows()["txn_card_saas"], "5204", posting_ctx, docstatus=2)
    verdicts = classify(ledger)
    submitted = [
        name for (doctype, name), doc in site.documents.items() if doctype == JOURNAL_ENTRY and doc["docstatus"] == 1
    ]
    assert len(verdicts) == len(submitted) == 3
    # Sorted by posting date, then name.
    assert [(v.posting_date, v.journal_entry) for v in verdicts] == [
        (dt.date(2026, 8, 10), "JE-3"),
        (dt.date(2026, 8, 12), "JE-1"),
        (dt.date(2026, 8, 16), "JE-2"),
    ]


def test_ledger_rows_are_read_once_for_every_entry(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    submit(site, "JE-2", rows()["txn_card_ai"], "5204", posting_ctx)
    classify(ledger)
    assert len(requests_for(site, GL_ENTRY)) == 1


def test_a_site_without_the_dimension_classifies_without_reading_the_ledger(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    verdict = only(classify(ledger, vendor_site(dimension_field=None)))
    assert (verdict.group, verdict.state, verdict.supplier) == (EntryGroup.VENDOR, EntryState.SET, "Microsoft")
    assert [value for _, _, value in verdict.lines] == ["", ""]
    assert verdict.ledger_rows == ()
    assert requests_for(site, GL_ENTRY) == []


# --- reading in bulk ------------------------------------------------------------


def single_document_reads(site: _Site) -> list[httpx2.Request]:
    """The GETs of one document by name, `/document/<Doctype>/<name>`."""
    return [
        r for r in site.requests if r.method == "GET" and r.url.path.replace("%20", " ").split("/")[-2] != "document"
    ]


def list_reads(site: _Site) -> list[tuple[str, tuple[str, ...]]]:
    """Each paged list read as (doctype, fields), so two runs can be compared."""
    return [
        (r.url.path.replace("%20", " ").split("/")[-1], tuple(json.loads(r.url.params["fields"])))
        for r in site.requests
        if r.method == "GET" and r.url.path.replace("%20", " ").split("/")[-2] == "document"
    ]


def ledger_of(site: _Site, entries: int, posting_ctx) -> None:
    """`entries` submitted entries, each with a reconciled bank line."""
    for index in range(entries):
        submit(site, f"JE-{index}", rows()["txn_card_saas"], "5204", posting_ctx)
        reconcile(site, f"BT-{index}", f"bank-{index}", f"JE-{index}")


def test_classifying_reads_no_document_by_name_and_the_same_lists_however_many_entries(posting_ctx) -> None:
    reads = {}
    for count in (1, 5):
        fresh = _Site()
        ledger_of(fresh, count, posting_ctx)
        with Client(SITE, transport=httpx2.MockTransport(fresh.handler)) as client:
            verdicts = classify(client)
        assert len(verdicts) == count
        assert single_document_reads(fresh) == []
        reads[count] = list_reads(fresh)
    assert reads[1] == reads[5]
    assert [doctype for doctype, _ in reads[5]] == [
        "Journal Entry",
        "Journal Entry",
        "Bank Transaction",
        "Bank Transaction",
        "GL Entry",
    ]


def test_an_entry_keeps_its_own_modified_and_its_lines_keep_their_names(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx, vendors=("Microsoft", None))
    verdict = only(classify(ledger))
    assert verdict.journal_entry == "JE-1"
    assert verdict.modified == "JE-1-modified"
    assert [(name, vendor) for name, _, vendor in verdict.lines] == [("JE-1-line-0", "Microsoft"), ("JE-1-line-1", "")]
    # `modified` comes from the plain read only: in a joined read a child
    # row's own `modified` could stand in for the entry's.
    joined = [fields for _, fields in list_reads(site) if any("." in field for field in fields)]
    assert joined
    assert not any("modified" in field for fields in joined for field in fields)


def test_a_line_a_shifted_page_sends_twice_is_one_line(posting_ctx, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)

    def handler(request: httpx2.Request) -> httpx2.Response:
        response = site.handler(request)
        fields = request.url.params.get("fields", "")
        if (
            request.method == "GET"
            and request.url.path.replace("%20", " ").endswith("/Journal Entry")
            and "accounts." in fields
        ):
            body = response.json()
            body["data"] = [body["data"][0], *body["data"]]
            return httpx2.Response(200, json=body)
        return response

    with Client(SITE, transport=httpx2.MockTransport(handler)) as client:
        verdict = only(classify(client))
    assert [name for name, _, _ in verdict.lines] == ["JE-1-line-0", "JE-1-line-1"]


def test_lines_come_back_in_the_entrys_own_order_whatever_order_the_site_sends_them(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    first, second = site.documents[(JOURNAL_ENTRY, "JE-1")]["accounts"]
    first["idx"], second["idx"] = 1, 2
    site.documents[(JOURNAL_ENTRY, "JE-1")]["accounts"] = [second, first]
    verdict = only(classify(ledger))
    assert [name for name, _, _ in verdict.lines] == ["JE-1-line-0", "JE-1-line-1"]


@pytest.mark.parametrize("drop", [False, True], ids=["left join keeps a parent with no children", "join drops it"])
def test_an_entry_with_no_lines_and_a_bank_line_with_no_payment_rows_still_classify(
    posting_ctx, ledger, site, drop: bool
) -> None:
    site.drop_childless_parents = drop
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    submit(site, "JE-2", rows()["txn_card_ai"], "5204", posting_ctx)
    site.documents[(JOURNAL_ENTRY, "JE-2")]["accounts"] = []
    reconcile(site, "BT-1", "bank-1", "JE-1")
    site.documents[("Bank Transaction", "BT-2")] = {
        "docstatus": 1,
        "status": "Reconciled",
        TRANSACTION_ID_FIELD: "bank-2",
        "payment_entries": [],
    }
    verdicts = {v.journal_entry: v for v in classify(ledger)}
    assert set(verdicts) == {"JE-1", "JE-2"}
    assert len(verdicts["JE-1"].lines) == 2
    assert "bank-1" in verdicts["JE-1"].transaction_ids
    assert verdicts["JE-2"].lines == ()
    assert verdicts["JE-2"].modified == "JE-2-modified"


def test_a_child_field_named_name_overwrites_the_parents_unless_aliased(posting_ctx, ledger, site) -> None:
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    unaliased = list(ledger.iter_all(JOURNAL_ENTRY, fields=["name", "accounts.name"]))
    assert [row["name"] for row in unaliased] == ["JE-1-line-0", "JE-1-line-1"]
    aliased = list(ledger.iter_all(JOURNAL_ENTRY, fields=["name as entry", "accounts.name as line"]))
    assert [(row["entry"], row["line"]) for row in aliased] == [("JE-1", "JE-1-line-0"), ("JE-1", "JE-1-line-1")]


def test_a_joined_read_paged_across_an_entrys_lines_returns_every_line_once_in_order(site, ledger) -> None:
    for entry in ("JE-1", "JE-2"):
        site.documents[(JOURNAL_ENTRY, entry)] = {
            "docstatus": 1,
            "accounts": [{"name": f"{entry}-line-{position}", "idx": position} for position in (4, 2, 5, 1, 3)],
        }
    rows_read = list(
        ledger.iter_all(
            JOURNAL_ENTRY,
            fields=["name as entry", "accounts.name as line"],
            filters=[["docstatus", "=", 1]],
            order_by="name asc, accounts.idx asc",
            page_size=3,
        )
    )
    assert [(row["entry"], row["line"]) for row in rows_read] == [
        (entry, f"{entry}-line-{position}") for entry in ("JE-1", "JE-2") for position in range(1, 6)
    ]


def test_the_joined_reads_order_by_the_parent_and_the_childs_position(posting_ctx, ledger, site) -> None:
    ledger_of(site, 1, posting_ctx)
    classify(ledger)
    joined = [
        r.url.params["order_by"]
        for r in site.requests
        if r.method == "GET" and any("." in field for field in json.loads(r.url.params["fields"]))
    ]
    assert sorted(joined) == ["name asc, accounts.idx asc", "name asc, payment_entries.idx asc"]


# --- whether the site can repost ------------------------------------------------


def repost_ready(
    site: _Site, *, immutable: int = 0, allowed: tuple[str, ...] = (JOURNAL_ENTRY,), allow_on_submit: int = 1
) -> None:
    """Accounts Settings and the dimension's Custom Fields as an administrator would find them."""
    site.documents[("Accounts Settings", "Accounts Settings")] = {
        "enable_immutable_ledger": immutable,
        "repost_allowed_types": [{"document_type": doctype} for doctype in allowed],
    }
    for doctype in ("Journal Entry Account", GL_ENTRY):
        site.documents[("Custom Field", f"{doctype}-{FIELD}")] = {
            "dt": doctype,
            "fieldname": FIELD,
            "allow_on_submit": allow_on_submit,
        }


def test_a_site_ready_to_repost_has_no_refusals(ledger, site) -> None:
    repost_ready(site)
    assert repost_refusals(ledger, FIELD) == []


@pytest.mark.parametrize(
    ("setup", "words"),
    [
        ({"immutable": 1}, "Enable Immutable Ledger"),
        ({"allowed": ()}, "repost Allowed DocTypes"),
        ({"allow_on_submit": 0}, "after submit"),
    ],
)
def test_each_repost_precondition_is_its_own_refusal(ledger, site, setup: dict, words: str) -> None:
    repost_ready(site, **setup)
    (refusal,) = repost_refusals(ledger, FIELD)
    assert words in refusal


# --- writing the vendor --------------------------------------------------------


def lock_company(site: _Site, closed_through: dt.date | None = None) -> None:
    """The Company whose Books Closed Through each write re-reads."""
    site.documents[("Company", COMPANY)] = {
        "accounts_frozen_till_date": closed_through.isoformat() if closed_through else None,
        "role_allowed_for_frozen_entries": None,
    }


def apply(ledger, verdicts: list[EntryVerdict]) -> list[EntryWrite]:
    return apply_entry_vendors(ledger, verdicts, FIELD, company=COMPANY)


def puts(site: _Site) -> list[httpx2.Request]:
    return [r for r in site.requests if r.method == "PUT"]


def live_gl_rows(site: _Site, entry: str) -> dict[str, dict]:
    return {
        name: doc
        for (doctype, name), doc in site.documents.items()
        if doctype == GL_ENTRY and doc["voucher_no"] == entry and doc["is_cancelled"] == 0
    }


def test_apply_sends_every_line_back_with_only_the_vendor_changed(posting_ctx, ledger, site) -> None:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    read = [dict(line) for line in site.documents[(JOURNAL_ENTRY, "JE-1")]["accounts"]]
    (write,) = apply(ledger, classify(ledger))
    assert write.result == "written"
    (put,) = puts(site)
    assert put.url.path.endswith("/JE-1")
    body = json.loads(put.content)
    assert set(body) == {"accounts", "modified"}
    assert body["modified"] == "JE-1-modified"
    assert body["accounts"] == [{**line, FIELD: "Microsoft"} for line in read]
    assert [line["name"] for line in body["accounts"]] == ["JE-1-line-0", "JE-1-line-1"]


def test_apply_reads_the_ledger_rows_before_it_writes(posting_ctx, ledger, site) -> None:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    expected = sorted(
        (name, doc["account"], Decimal(str(doc["debit"])), Decimal(str(doc["credit"])))
        for name, doc in live_gl_rows(site, "JE-1").items()
    )
    verdicts = classify(ledger)
    site.requests.clear()
    (write,) = apply(ledger, verdicts)
    assert sorted(write.ledger_before) == expected
    assert any(amount != 0 for _, _, debit, credit in expected for amount in (debit, credit))
    gl_reads = [i for i, r in enumerate(site.requests) if r.url.path.replace("%20", " ").endswith(f"/{GL_ENTRY}")]
    (put_at,) = [i for i, r in enumerate(site.requests) if r.method == "PUT"]
    assert gl_reads
    assert max(gl_reads) < put_at


def test_only_vendor_to_set_entries_are_written(posting_ctx, ledger, site) -> None:
    closed = dt.date(2026, 8, 11)
    lock_company(site, closed)
    saas = rows()["txn_card_saas"]  # 2026-08-10, inside the closed period
    submit(site, "JE-SAME", saas, "5204", posting_ctx, vendors=("Microsoft", "Microsoft"))
    submit(site, "JE-OTHER", saas, "5204", posting_ctx, vendors=("JetBrains", None))
    submit(
        site,
        "JE-HALF",
        saas,
        "5204",
        posting_ctx,
        vendors=("Microsoft", "Microsoft"),
        ledger_vendors=("Microsoft", None),
    )
    submit(site, "JE-CLOSED", saas, "5204", posting_ctx)
    submit(site, "JE-PURPOSE", rows()["txn_transfer_out"], "1112", posting_ctx)
    submit(site, "JE-PERSON", saas, "5204", posting_ctx, linked=False)
    submit(site, "JE-SET", rows()["txn_card_ai"], "5204", posting_ctx)  # 2026-08-16, open
    both = vendor_site(suppliers={"Microsoft": "Microsoft", "JetBrains": "JetBrains"})
    verdicts = classify(ledger, both, lock=LockState(closed_through=closed, bypass_role=None))
    assert {v.journal_entry: v.state or v.group for v in verdicts} == {
        "JE-SAME": EntryState.SAME,
        "JE-OTHER": EntryState.OTHER,
        "JE-HALF": EntryState.HALF,
        "JE-CLOSED": EntryState.CLOSED,
        "JE-PURPOSE": EntryGroup.ON_PURPOSE,
        "JE-PERSON": EntryGroup.NEEDS_PERSON,
        "JE-SET": EntryState.SET,
    }
    writes = apply(ledger, verdicts)
    assert [r.url.path.split("/")[-1] for r in puts(site)] == ["JE-SET"]
    results = {write.verdict.journal_entry: write.result for write in writes}
    assert results.pop("JE-SET") == "written"
    assert "written" not in results.values()
    assert len(results) == 6
    assert all(write.ledger_before == () for write in writes if write.result != "written")


def test_an_entry_changed_since_planning_is_left(posting_ctx, ledger, site) -> None:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    verdicts = classify(ledger)
    site.edit_as_a_person(JOURNAL_ENTRY, "JE-1", title="a person's title")
    (write,) = apply(ledger, verdicts)
    assert write.result == "changed since it was read; left"
    assert puts(site) == []


def test_an_entry_cancelled_since_planning_is_left(posting_ctx, ledger, site) -> None:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    verdicts = classify(ledger)
    # The `modified` check alone would catch a real cancel; this keeps it equal
    # so the docstatus check is what refuses.
    site.documents[(JOURNAL_ENTRY, "JE-1")]["docstatus"] = 2
    (write,) = apply(ledger, verdicts)
    assert write.result == "changed since it was read; left"
    assert puts(site) == []


def test_an_entry_closed_since_planning_is_left(posting_ctx, ledger, site) -> None:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    verdicts = classify(ledger)
    assert only(verdicts).state == EntryState.SET
    lock_company(site, dt.date(2026, 8, 31))
    (write,) = apply(ledger, verdicts)
    assert write.result == "closed since it was planned; left"
    assert puts(site) == []


# --- checking the repost -------------------------------------------------------


def repost(site: _Site, entry: str, *, drift: float = 0.0, drop_one: bool = False) -> None:
    """ERPNext's repost job: the entry's live GL rows replaced by new ones made from its lines as they now stand.

    `drift` adds to the first row's debit and `drop_one` loses the last row,
    standing in for a repost that went wrong.
    """
    for name in live_gl_rows(site, entry):
        del site.documents[(GL_ENTRY, name)]
    lines = site.documents[(JOURNAL_ENTRY, entry)]["accounts"]
    for index, line in enumerate(lines[:-1] if drop_one else lines):
        site.documents[(GL_ENTRY, f"GL-{entry}-reposted-{index}")] = {
            "voucher_type": JOURNAL_ENTRY,
            "voucher_no": entry,
            "is_cancelled": 0,
            "account": line["account"],
            "debit": line["debit_in_account_currency"] + (drift if index == 0 else 0.0),
            "credit": line["credit_in_account_currency"],
            FIELD: line.get(FIELD),
        }


def ticking(step: float):
    """A clock that moves `step` seconds every time it is read."""
    return itertools.count(0.0, step).__next__


def written(posting_ctx, ledger, site) -> list[EntryWrite]:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    writes = apply(ledger, classify(ledger))
    assert [write.result for write in writes] == ["written"]
    return writes


def test_half_done_names_an_entry_whose_repost_has_not_run_as_still_queued(posting_ctx, ledger, site) -> None:
    writes = written(posting_ctx, ledger, site)
    # No repost ran: the lines carry the vendor, the GL rows do not. Nothing
    # is known to be wrong, so it is queued, not half done.
    slept: list[float] = []
    result = half_done(ledger, writes, FIELD, sleep=slept.append, clock=ticking(10_000.0))
    assert result == [(writes[0], "repost still queued after 300 s; run the plan again")]
    assert slept == []


def test_half_done_is_clean_when_the_repost_remakes_the_rows_with_the_same_accounts_and_amounts(
    posting_ctx, ledger, site
) -> None:
    writes = written(posting_ctx, ledger, site)
    repost(site, "JE-1")
    assert not {name for name, *_ in writes[0].ledger_before} & set(live_gl_rows(site, "JE-1"))
    assert half_done(ledger, writes, FIELD, sleep=lambda _s: None, clock=ticking(10_000.0)) == []


def test_half_done_reports_a_repost_that_tags_the_rows_but_changes_an_amount(posting_ctx, ledger, site) -> None:
    writes = written(posting_ctx, ledger, site)
    repost(site, "JE-1", drift=0.01)
    result = half_done(ledger, writes, FIELD, sleep=lambda _s: None, clock=ticking(10_000.0))
    assert result == [(writes[0], "ledger rows changed")]


def test_half_done_reports_a_repost_that_loses_a_row(posting_ctx, ledger, site) -> None:
    writes = written(posting_ctx, ledger, site)
    repost(site, "JE-1", drop_one=True)
    result = half_done(ledger, writes, FIELD, sleep=lambda _s: None, clock=ticking(10_000.0))
    assert result == [(writes[0], "ledger rows changed")]


def test_half_done_names_an_entry_whose_lines_lost_the_vendor(posting_ctx, ledger, site) -> None:
    writes = written(posting_ctx, ledger, site)
    repost(site, "JE-1")
    for line in site.documents[(JOURNAL_ENTRY, "JE-1")]["accounts"]:
        line[FIELD] = None
    result = half_done(ledger, writes, FIELD, sleep=lambda _s: None, clock=ticking(10_000.0))
    assert result == [(writes[0], "lines not tagged")]


def test_half_done_waits_for_a_repost_that_lands_later(posting_ctx, ledger, site) -> None:
    writes = written(posting_ctx, ledger, site)
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        repost(site, "JE-1")

    assert half_done(ledger, writes, FIELD, poll_s=15.0, sleep=sleep, clock=ticking(1.0)) == []
    assert slept == [15.0]


def test_half_done_checks_only_entries_that_were_written(posting_ctx, ledger, site) -> None:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    verdicts = classify(ledger)
    site.edit_as_a_person(JOURNAL_ENTRY, "JE-1", title="a person's title")
    writes = apply(ledger, verdicts)
    site.requests.clear()
    assert half_done(ledger, writes, FIELD, sleep=lambda _s: None, clock=ticking(10_000.0)) == []
    assert site.requests == []


def test_half_done_waits_five_minutes_and_polls_every_ten_seconds() -> None:
    # A rehearsal on ERPNext 16 wrote an entry and finished its repost in 44 s;
    # `--wait` lengthens the wait for a busy site.
    parameters = inspect.signature(half_done).parameters
    assert parameters["timeout_s"].default == 300.0
    assert parameters["poll_s"].default == 10.0


def document_gets(site: _Site) -> list[httpx2.Request]:
    """Requests for one whole document: `/document/<doctype>/<name>`, as opposed to a list."""
    return [r for r in site.requests if r.method == "GET" and r.url.path.split("/")[-3] == "document"]


def test_each_poll_costs_two_lists_however_many_entries_are_pending(posting_ctx, ledger, site) -> None:
    lock_company(site)
    for name in ("JE-1", "JE-2", "JE-3"):
        submit(site, name, rows()["txn_card_saas"], "5204", posting_ctx)
    writes = apply(ledger, classify(ledger))
    assert [write.result for write in writes] == ["written"] * 3
    site.requests.clear()
    polls: list[float] = []

    def sleep(seconds: float) -> None:
        polls.append(seconds)
        if len(polls) == 2:
            for name in ("JE-1", "JE-2", "JE-3"):
                repost(site, name)

    assert half_done(ledger, writes, FIELD, sleep=sleep, clock=ticking(1.0)) == []
    assert document_gets(site) == []
    assert len(site.requests) == 2 * (len(polls) + 1) == 6
    # The lines read pages in the order the classification pages them: by the
    # entry, then each line's position, so one entry's lines cannot reorder
    # across a page boundary.
    joined = {
        r.url.params["order_by"]
        for r in site.requests
        if any("." in field for field in json.loads(r.url.params["fields"]))
    }
    assert joined == {"name asc, accounts.idx asc"}


def test_the_check_reads_a_large_backfill_in_chunks_and_checks_every_entry(posting_ctx, ledger, site) -> None:
    # Some 250 names fill an 8 kB query string; past that the site answers 414.
    names = [f"JE-{number:03}" for number in range(1, 151)]
    for name in names:
        submit(site, name, rows()["txn_card_saas"], "5204", posting_ctx, vendors=("Microsoft", "Microsoft"))
    # The last entry's repost left one ledger row untagged: the last chunk is read too.
    site.documents[(GL_ENTRY, f"GL-{names[-1]}-1")][FIELD] = None
    writes = [
        EntryWrite(
            verdict,
            "written",
            tuple(
                (name, doc["account"], Decimal(str(doc["debit"] or 0)), Decimal(str(doc["credit"] or 0)))
                for name, doc in live_gl_rows(site, verdict.journal_entry).items()
            ),
        )
        for verdict in classify(ledger)
    ]
    site.requests.clear()
    result = half_done(ledger, writes, FIELD, sleep=lambda _s: None, clock=ticking(10_000.0))
    assert [(write.verdict.journal_entry, why) for write, why in result] == [
        (names[-1], "repost still queued after 300 s; run the plan again")
    ]
    for doctype, column in ((JOURNAL_ENTRY, "name"), (GL_ENTRY, "voucher_no")):
        asked = [
            next(f[2] for f in json.loads(r.url.params["filters"]) if f[0] == column and f[1] == "in")
            for r in requests_for(site, doctype)
        ]
        assert max(len(chunk) for chunk in asked) <= 100
        assert {name for chunk in asked for name in chunk} == set(names)


# --- a write whose outcome is unknown ---------------------------------------


def answering(site: _Site, put):
    """`site`, with each PUT handed to `put(request)` instead."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "PUT":
            return put(request)
        return site.handler(request)

    return handler


def bad_gateway() -> httpx2.Response:
    return httpx2.Response(502, text="<html>502 Bad Gateway</html>")


def test_a_write_that_commits_then_answers_502_is_written_and_checked(posting_ctx, site) -> None:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)

    def commit_then_fail(request: httpx2.Request) -> httpx2.Response:
        site.handler(request)
        return bad_gateway()

    with Client(SITE, transport=httpx2.MockTransport(answering(site, commit_then_fail)), retry_delays=()) as ledger:
        (write,) = apply(ledger, classify(ledger))
        assert write.result == "written"
        assert len(write.ledger_before) == 2
        assert half_done(ledger, [write], FIELD, sleep=lambda _s: None, clock=ticking(10_000.0)) == [
            (write, "repost still queued after 300 s; run the plan again")
        ]
        repost(site, "JE-1")
        assert half_done(ledger, [write], FIELD, sleep=lambda _s: None, clock=ticking(10_000.0)) == []


def test_a_write_not_seen_when_read_back_keeps_its_snapshot_and_is_checked(posting_ctx, site) -> None:
    # A 502 the server answered before saving, or a 504 while it still is:
    # the read-back cannot tell them apart, so the entry may still land.
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    with Client(
        SITE, transport=httpx2.MockTransport(answering(site, lambda _r: bad_gateway())), retry_delays=()
    ) as ledger:
        (write,) = apply(ledger, classify(ledger))
        assert write.result.startswith("not written when read back: ")
        assert "502" in write.result
        assert len(write.ledger_before) == 2
        assert all(line.get(FIELD) is None for line in site.documents[(JOURNAL_ENTRY, "JE-1")]["accounts"])
        # It never lands: the check says so, in words that are not a failed repost.
        assert half_done(ledger, [write], FIELD, sleep=lambda _s: None, clock=ticking(10_000.0)) == [
            (write, "the write did not land: lines carry no vendor")
        ]


@pytest.mark.parametrize("lands", [True, False], ids=["it landed", "it did not"])
def test_a_success_that_cannot_be_decoded_is_read_back_not_taken_as_a_refusal(posting_ctx, site, lands: bool) -> None:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)

    def garbled(request: httpx2.Request) -> httpx2.Response:
        if lands:
            site.handler(request)
        return httpx2.Response(200, text="<html>saved</html>")

    with Client(SITE, transport=httpx2.MockTransport(answering(site, garbled)), retry_delays=()) as ledger:
        (write,) = apply(ledger, classify(ledger))
    assert len(write.ledger_before) == 2
    if lands:
        assert write.result == "written"
    else:
        assert write.result.startswith("not written when read back: HTTP 200")
        assert may_still_land(write)


def test_a_write_not_seen_stops_being_waited_for_two_polls_after_the_rest_are_confirmed(posting_ctx, site) -> None:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    submit(site, "JE-2", rows()["txn_card_saas"], "5204", posting_ctx)

    def one_lost(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/JE-2"):
            return bad_gateway()
        return site.handler(request)

    with Client(SITE, transport=httpx2.MockTransport(answering(site, one_lost)), retry_delays=()) as ledger:
        writes = apply(ledger, classify(ledger))
        assert [write.result.split(":")[0] for write in writes] == ["written", "not written when read back"]
        slept: list[float] = []

        def reposts_on_first_poll(seconds: float) -> None:
            slept.append(seconds)
            repost(site, "JE-1")

        # The clock never runs out: only the two polls end the wait.
        result = half_done(ledger, writes, FIELD, sleep=reposts_on_first_poll, clock=ticking(0.0))
    assert result == [(writes[1], "the write did not land: lines carry no vendor")]
    # One poll for JE-1's repost, then two more for JE-2 alone.
    assert slept == [10.0, 10.0, 10.0]


def test_a_write_that_lands_during_the_wait_is_verified(posting_ctx, site) -> None:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    in_flight: list[httpx2.Request] = []

    def still_saving(request: httpx2.Request) -> httpx2.Response:
        in_flight.append(request)
        return httpx2.Response(504, text="<html>504 Gateway Time-out</html>")

    def lands_then_reposts(_seconds: float) -> None:
        if in_flight:
            site.handler(in_flight.pop())
            repost(site, "JE-1")

    with Client(SITE, transport=httpx2.MockTransport(answering(site, still_saving)), retry_delays=()) as ledger:
        (write,) = apply(ledger, classify(ledger))
        assert write.result.startswith("not written when read back: HTTP 504")
        assert half_done(ledger, [write], FIELD, sleep=lands_then_reposts, clock=ticking(1.0)) == []
    assert all(line[FIELD] == "Microsoft" for line in site.documents[(JOURNAL_ENTRY, "JE-1")]["accounts"])


def test_a_transport_error_on_the_write_and_on_the_reread_stops_the_run(posting_ctx, site) -> None:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    submit(site, "JE-2", rows()["txn_card_saas"], "5204", posting_ctx)
    broken = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal broken
        if request.method == "PUT" and request.url.path.endswith("/JE-1"):
            broken = True
        if broken:
            site.requests.append(request)
            raise httpx2.ConnectError("connection reset", request=request)
        return site.handler(request)

    with Client(SITE, transport=httpx2.MockTransport(handler), retry_delays=()) as ledger:
        verdicts = classify(ledger)
        with pytest.raises(WriteOutcomeUnknownError) as raised:
            apply(ledger, verdicts)
    assert raised.value.write.verdict.journal_entry == "JE-1"
    assert len(raised.value.write.ledger_before) == 2
    assert "connection reset" in raised.value.reason
    assert [r.url.path.split("/")[-1] for r in puts(site)] == ["JE-1"]


@pytest.mark.parametrize("failing", ["/Company/Transpire", "/GL Entry"])
def test_a_transport_error_before_the_write_is_not_written(posting_ctx, site, failing: str) -> None:
    # The lock read, or the snapshot read: nothing was sent, so nothing can land.
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)
    planned = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        if planned and request.url.path.replace("%20", " ").endswith(failing):
            raise httpx2.ConnectError("connection reset", request=request)
        return site.handler(request)

    with Client(SITE, transport=httpx2.MockTransport(handler), retry_delays=()) as ledger:
        verdicts = classify(ledger)
        planned = True
        (write,) = apply(ledger, verdicts)
    assert write.result == "not written: connection reset"
    assert write.ledger_before == ()
    assert puts(site) == []


def test_a_refusal_reads_as_the_sites_message(posting_ctx, site) -> None:
    lock_company(site)
    submit(site, "JE-1", rows()["txn_card_saas"], "5204", posting_ctx)

    def refuse(_request: httpx2.Request) -> httpx2.Response:
        message = "Not allowed to change <strong>Vendor</strong> after submission"
        return httpx2.Response(417, json={"errors": [{"type": "ValidationError", "message": message}]})

    with Client(SITE, transport=httpx2.MockTransport(answering(site, refuse)), retry_delays=()) as ledger:
        (write,) = apply(ledger, classify(ledger))
    assert write.result == "Not allowed to change Vendor after submission"
