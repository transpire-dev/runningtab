"""Every submitted Journal Entry, sorted by what its vendor should be.

New drafts carry their vendor from the start. Entries a person submitted before
the vendor dimension existed do not, and this module decides, for each one,
which of three things it is: a vendor to set, blank on purpose, or spend a
person has to look at. It only reads; a later step writes the ones to set.

Two rules shape it. Every submitted entry gets exactly one verdict, because an
entry missing from the plan is one nobody will ever look at. And a wrong vendor
is worse than a blank one, so anything not established -- an entry no Mercury
transaction reaches, a vendor `vendors.toml` does not list, two transactions
naming different vendors -- needs a person rather than a guess.

"Tagged" means the entry's lines and its live GL rows. ERPNext copies each
line's vendor onto the GL Entry rows it makes from it, and when a submitted
entry's vendor is changed it reposts those rows in a background job. That job
can fail, leaving the lines saying one thing and the ledger another, which is
what `EntryState.HALF` reports.

Requests for N submitted entries and R reconciled Bank Transactions: one paged
read of the entries, one `get` per entry for its lines,
one paged read of reconciled Bank Transactions and one `get` each for its
payment rows, and one paged read of every live Journal Entry GL row -- that is
N + R `get`s plus three paged reads, whatever N is. With no vendor dimension on
the site there is no field to read, and the GL read is skipped.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import enum
from collections.abc import Iterable
from typing import Any

from runningtab.mercury.models import Transaction
from runningtab.mercury.posting import BANK_TRANSACTION, JOURNAL_ENTRY, PAGE_ORDER, TRANSACTION_ID_FIELD, Ledger
from runningtab.mercury.vouchers import RECONCILED
from runningtab.period.lock import LockState
from runningtab.vendors import Gap, VendorSite, is_vendor_spend, unlisted

GL_ENTRY = "GL Entry"

UNTRACED = "no Mercury transaction reaches it"
DIFFERENT_VENDORS = "its transactions name different vendors"
NOT_SPEND = "not a card charge or reimbursement"


class EntryGroup(enum.StrEnum):
    """Which of the three groups a submitted entry belongs to."""

    VENDOR = "vendor to set"
    ON_PURPOSE = "blank on purpose"
    NEEDS_PERSON = "needs a person"


class EntryState(enum.StrEnum):
    """Where a `VENDOR` entry stands, decided in the order `_state` checks them."""

    SET = "set"
    SAME = "already set"
    OTHER = "left: a line names another vendor"
    HALF = "left: lines carry the vendor, ledger rows do not"
    CLOSED = "left: dated on or before Books Closed Through"


@dataclasses.dataclass(frozen=True)
class EntryVerdict:
    """One submitted entry's verdict.

    `lines` are the entry's Journal Entry Account rows and `ledger_rows` its
    live GL Entry rows, each as (row name, account, vendor or ""). `state` and
    `supplier` are set for `VENDOR` entries only. `modified` is the entry's
    as read, so a write can apply only to the entry this verdict describes.
    """

    journal_entry: str
    posting_date: dt.date
    transaction_ids: tuple[str, ...]
    group: EntryGroup
    state: EntryState | None
    supplier: str | None
    reason: str
    lines: tuple[tuple[str, str, str], ...]
    modified: str
    ledger_rows: tuple[tuple[str, str, str], ...]


def classify_entries(
    ledger: Ledger,
    transactions: Iterable[Transaction],
    site: VendorSite,
    lock: LockState,
    *,
    own_account_ids: Iterable[str],
) -> list[EntryVerdict]:
    """One verdict per submitted Journal Entry on the site, sorted by posting date and then name."""
    own = set(own_account_ids)
    known = {transaction.id: transaction for transaction in transactions}
    field = site.dimension_field
    entries = list(
        ledger.iter_all(
            JOURNAL_ENTRY,
            fields=["name", "posting_date", "modified", TRANSACTION_ID_FIELD],
            filters=[["docstatus", "=", 1]],
            order_by=PAGE_ORDER,
        )
    )
    reached, untraceable = _reached_by_bank_lines(ledger)
    ledger_rows = _live_ledger_rows(ledger, field) if field is not None else {}
    verdicts = []
    for entry in entries:
        name = str(entry["name"])
        doc = ledger.get(JOURNAL_ENTRY, name)
        lines = tuple(_row(line, field) for line in doc.get("accounts") or ())
        ids = {*reached.get(name, ()), *([str(entry[TRANSACTION_ID_FIELD])] if entry.get(TRANSACTION_ID_FIELD) else [])}
        posting_date = dt.date.fromisoformat(str(entry["posting_date"]))
        group, supplier, reason = _group(sorted(ids), untraceable.get(name, []), known, site, own)
        rows_of_entry = tuple(ledger_rows.get(name, ()))
        state = _state(lines, rows_of_entry, supplier, posting_date, lock) if supplier is not None else None
        verdicts.append(
            EntryVerdict(
                journal_entry=name,
                posting_date=posting_date,
                transaction_ids=tuple(sorted(ids)),
                group=group,
                state=state,
                supplier=supplier,
                reason=reason,
                lines=lines,
                modified=str(entry.get("modified") or ""),
                ledger_rows=rows_of_entry,
            )
        )
    return sorted(verdicts, key=lambda verdict: (verdict.posting_date, verdict.journal_entry))


def _row(row: dict[str, Any], field: str | None) -> tuple[str, str, str]:
    """(row name, account, vendor or ""); with no vendor field there is nothing to read, so ""."""
    vendor = str(row.get(field) or "") if field is not None else ""
    return str(row.get("name") or ""), str(row.get("account") or ""), vendor


def _reached_by_bank_lines(ledger: Ledger) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """For each entry, the Mercury ids of the reconciled Bank Transactions matched to it, and the ones without an id.

    The match lives in a Bank Transaction's `payment_entries` child table,
    which a field list cannot return, so each reconciled row is read whole.
    A row with no Mercury id did not come from the sync -- a hand import, a
    statement upload -- so the money it moved is unknown, and an entry it is
    matched to cannot be traced whatever else reaches it.
    """
    reached: dict[str, list[str]] = {}
    untraceable: dict[str, list[str]] = {}
    for row in ledger.iter_all(
        BANK_TRANSACTION,
        fields=["name", TRANSACTION_ID_FIELD],
        filters=[["status", "=", RECONCILED]],
        order_by=PAGE_ORDER,
    ):
        bank_line = str(row["name"])
        transaction_id = row.get(TRANSACTION_ID_FIELD)
        doc = ledger.get(BANK_TRANSACTION, bank_line)
        for payment in doc.get("payment_entries") or ():
            if payment.get("payment_document") != JOURNAL_ENTRY or not payment.get("payment_entry"):
                continue
            entry = str(payment["payment_entry"])
            if transaction_id:
                reached.setdefault(entry, []).append(str(transaction_id))
            else:
                untraceable.setdefault(entry, []).append(bank_line)
    return reached, untraceable


def _live_ledger_rows(ledger: Ledger, field: str) -> dict[str, list[tuple[str, str, str]]]:
    """Entry name -> its live GL rows, from one paged read of every Journal Entry's."""
    rows: dict[str, list[tuple[str, str, str]]] = {}
    for row in ledger.iter_all(
        GL_ENTRY,
        fields=["name", "account", "voucher_no", field],
        filters=[["voucher_type", "=", JOURNAL_ENTRY], ["is_cancelled", "=", 0]],
        order_by=PAGE_ORDER,
    ):
        rows.setdefault(str(row.get("voucher_no") or ""), []).append(_row(row, field))
    return rows


def _group(
    ids: list[str], untraceable: list[str], known: dict[str, Transaction], site: VendorSite, own: set[str]
) -> tuple[EntryGroup, str | None, str]:
    """The group, the Supplier for a `VENDOR` entry, and the reason.

    `untraceable` names the reconciled bank lines with no Mercury id matched
    to the entry; any one of them sends it to a person, even when its own id
    names a listed vendor.
    """
    if untraceable:
        reason = "; ".join(f"bank line {line} has no Mercury transaction" for line in sorted(untraceable))
        return EntryGroup.NEEDS_PERSON, None, reason
    if not ids:
        return EntryGroup.NEEDS_PERSON, None, UNTRACED
    missing = [transaction_id for transaction_id in ids if transaction_id not in known]
    if missing:
        return EntryGroup.NEEDS_PERSON, None, "; ".join(f"Mercury transaction {m} was not read" for m in missing)
    traced = [known[transaction_id] for transaction_id in ids]
    spend = [transaction for transaction in traced if is_vendor_spend(transaction, own)]
    if not spend:
        kinds = ", ".join(sorted({transaction.kind for transaction in traced}))
        return EntryGroup.ON_PURPOSE, None, f"{kinds}: {NOT_SPEND}"
    # Every traced transaction has to give the Supplier, not only the spend:
    # an entry that also carries a transfer would put the vendor on it too.
    gaps = [_gap(transaction, site, own) for transaction in traced if site.supplier_for(transaction) is None]
    if gaps:
        return EntryGroup.NEEDS_PERSON, None, "; ".join(gaps)
    suppliers = {site.supplier_for(transaction) for transaction in traced}
    if len(suppliers) > 1:
        return EntryGroup.NEEDS_PERSON, None, DIFFERENT_VENDORS
    supplier = suppliers.pop()
    return EntryGroup.VENDOR, supplier, f"{supplier} from {', '.join(ids)}"


def _gap(transaction: Transaction, site: VendorSite, own: set[str]) -> str:
    """Why a traced transaction gives no Supplier, in the words `vendors unlisted` uses."""
    if not is_vendor_spend(transaction, own):
        return f"{transaction.id} is {transaction.kind}: {NOT_SPEND}"
    vendor = site.vendors.vendor_for(transaction)
    if vendor is not None:
        return f"vendors.toml names {vendor} but the site has no Supplier"
    # `now` only ages the gap, which a reason does not show.
    found = unlisted([transaction], site.vendors, dt.datetime.now(dt.UTC), own_account_ids=own)
    names = [f"{item.gap}: {item.name}" for item in found if item.gap != Gap.PERSON]
    return "; ".join(names) or f"{transaction.id} names no vendor vendors.toml lists"


def _state(
    lines: tuple[tuple[str, str, str], ...],
    ledger_rows: tuple[tuple[str, str, str], ...],
    supplier: str,
    posting_date: dt.date,
    lock: LockState,
) -> EntryState:
    """Where a `VENDOR` entry stands, in this order.

    Fully tagged is checked first, so a done entry in a closed period reads as
    done. With no GL rows read an entry is never fully tagged: its ledger
    cannot be shown to agree. With no vendor dimension its lines read blank,
    so it is never tagged either.
    """
    line_values = [value for _, _, value in lines]
    row_values = [value for _, _, value in ledger_rows]
    lines_tagged = bool(line_values) and all(value == supplier for value in line_values)
    if lines_tagged and row_values and all(value == supplier for value in row_values):
        return EntryState.SAME
    if any(value and value != supplier for value in [*line_values, *row_values]):
        return EntryState.OTHER
    # Tagged lines with no live GL rows at all is HALF too: a submitted entry
    # always has ledger rows, so their absence is an exception for a person,
    # and calling it SET would plan a write that changes nothing, every run.
    if lines_tagged:
        return EntryState.HALF
    if lock.closed_through is not None and posting_date <= lock.closed_through:
        return EntryState.CLOSED
    return EntryState.SET
