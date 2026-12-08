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

import httpx2
import pytest
from icedcoffee_sync.frappe.client import Client

from runningtab.mercury.entries import EntryGroup, EntryState, EntryVerdict, classify_entries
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
            "is_cancelled": 0,
            "account": line["account"],
            FIELD: vendor,
        }


def reconcile(site: _Site, name: str, transaction_id: str | None, entry: str) -> None:
    """A Bank Transaction a person matched to `entry` in the Bank Reconciliation Tool.

    With `transaction_id` None it is a bank line the sync never posted: a hand
    import or a statement upload.
    """
    site.documents[("Bank Transaction", name)] = {
        "docstatus": 1,
        "status": "Reconciled",
        TRANSACTION_ID_FIELD: transaction_id,
        "payment_entries": [{"payment_document": JOURNAL_ENTRY, "payment_entry": entry}],
    }


def classify(ledger, site_: VendorSite | None = None, lock: LockState = OPEN, transactions=None) -> list[EntryVerdict]:
    return classify_entries(
        ledger,
        list(rows().values()) if transactions is None else transactions,
        vendor_site() if site_ is None else site_,
        lock,
        own_account_ids=OWN,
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
    only_microsoft = parse_vendors('[vendors.Microsoft]\ncard = ["cp_workspace"]\n', source="vendors.toml")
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
