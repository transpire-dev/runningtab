"""Every submitted Journal Entry, sorted by what its vendor should be.

New drafts carry their vendor from the start. Entries a person submitted before
the vendor dimension existed do not, and this module decides, for each one,
which of three things it is: a vendor to set, blank on purpose, or spend a
person has to look at. `classify_entries` only reads. `apply_entry_vendors`
writes the vendor on the entries to set, as an administrator, and `half_done`
checks that ERPNext's repost carried it into the ledger rows and changed no
account or amount.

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

Requests, however many entries and submitted Bank Transactions there are, and
no `get` at all: five paged list reads. Two read the company's submitted
entries -- one for which exist, one asking for their lines as child-table
fields -- two read the submitted Bank Transactions the same way, for which
exist and for their payment rows, and one reads the company's live Journal
Entry GL rows. With no vendor dimension on the site there is no field to read,
and the GL read is skipped, leaving four.

One company at a time: an entry is judged against its own company's Books
Closed Through, so another company's entries get no verdict from a run.
"""

from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import enum
import re
import time
from collections.abc import Callable, Iterable
from decimal import Decimal
from typing import Any

import httpx2
from icedcoffee_sync.frappe.errors import FrappeError, PermissionError_, RateLimitError, TimestampMismatchError

from runningtab.dimension import dimension_fields
from runningtab.mercury.models import Transaction
from runningtab.mercury.posting import (
    BANK_TRANSACTION,
    JOURNAL_ENTRY,
    PAGE_ORDER,
    TRANSACTION_ID_FIELD,
    Ledger,
    plain_message,
)
from runningtab.period.lock import LockState, read_lock
from runningtab.vendors import Gap, VendorSite, expects_vendor, unlisted

GL_ENTRY = "GL Entry"

UNTRACED = "no Mercury transaction reaches it"
DIFFERENT_VENDORS = "its transactions name different vendors"
NOT_SPEND = "not a card charge or reimbursement"

WRITTEN = "written"
CHANGED = "changed since it was read; left"
CLOSED_SINCE = "closed since it was planned; left"
OTHER_COMPANY = "belongs to another company; left"
NOT_WRITTEN = "not written"
NOT_WRITTEN_WHEN_READ = "not written when read back"
DID_NOT_LAND = "the write did not land"
# What a write is while it is on its way: sent or about to be, answer not yet in.
OUTCOME_UNKNOWN = "outcome unknown"
REPOST_QUEUED = "repost still queued"
# Names per `in` filter. `runningtab.period.documents` uses the same bound;
# its constant is private to that module, so it is not imported.
IN_CHUNK = 100
_ANY_TAG = re.compile(r"<[^>]+>")
_REFUSED = 400
_SERVER_ERROR = 500
# Polls a write never seen on the site is still waited for once every other
# entry is confirmed: a lost answer that did land shows within a poll or two.
_NOT_LANDED_POLLS = 2

LINES_NOT_TAGGED = "lines not tagged"
ROWS_CHANGED = "ledger rows changed"
ROWS_NOT_TAGGED = "ledger rows not tagged"

_ACCOUNTS_SETTINGS = "Accounts Settings"
_JOURNAL_ENTRY_ACCOUNT = "Journal Entry Account"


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


@dataclasses.dataclass(frozen=True)
class EntryWrite:
    """What became of one verdict when the plan was applied.

    `ledger_before` is the entry's live GL rows as (row name, account, debit,
    credit), read just before its write; empty for an entry not written. It
    is what `half_done` holds the repost to.
    """

    verdict: EntryVerdict
    result: str
    ledger_before: tuple[tuple[str, str, Decimal, Decimal], ...]


class WriteOutcomeUnknownError(RuntimeError):
    """A write whose answer never came, and the entry could not be read back to see whether it landed.

    `write` carries the ledger rows read before the write, so a person can
    still compare by hand. Every remaining entry would be no better off, so
    the run stops here.
    """

    def __init__(self, write: EntryWrite, reason: str) -> None:
        super().__init__(f"{write.verdict.journal_entry}: {reason}")
        self.write = write
        self.reason = reason


def classify_entries(
    ledger: Ledger,
    transactions: Iterable[Transaction],
    site: VendorSite,
    lock: LockState,
    *,
    own_account_ids: Iterable[str],
    company: str,
) -> list[EntryVerdict]:
    """One verdict per submitted Journal Entry of `company`, sorted by posting date and then name.

    `lock` is that company's Books Closed Through; another company's entries
    are not read, so none is judged against a lock that is not its own.
    """
    own = set(own_account_ids)
    known = {transaction.id: transaction for transaction in transactions}
    field = site.dimension_field
    submitted = [["docstatus", "=", 1], ["company", "=", company]]
    entries = list(
        ledger.iter_all(
            JOURNAL_ENTRY,
            fields=["name", "posting_date", "modified", TRANSACTION_ID_FIELD],
            filters=submitted,
            order_by=PAGE_ORDER,
        )
    )
    lines_of = _entry_lines(ledger, field, submitted)
    reached, untraceable = _reached_by_bank_lines(ledger)
    ledger_rows = _live_ledger_rows(ledger, field, company) if field is not None else {}
    verdicts = []
    for entry in entries:
        name = str(entry["name"])
        lines = lines_of.get(name, ())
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


def _entry_lines(
    ledger: Ledger, field: str | None, filters: list[list[Any]]
) -> dict[str, tuple[tuple[str, str, str], ...]]:
    """Entry name -> its lines in the entry's own order, from one paged read of the submitted entries' lines.

    A field list can name a child table's fields (`accounts.account`), and the
    site answers with one row per line. Whether an entry with no lines comes
    back as one row of nulls or not at all is not known, so this says nothing
    about which entries exist -- the caller's own read of them does -- and
    skips a row with no line. The entry's `name` and each line's are both
    `name`, so they are aliased apart: unaliased, the line's would replace the
    entry's. A line's `idx` is its position in the entry. Lines are kept by
    their own name, so a row a shifted page sends twice is one line.
    """
    fields = ["name as entry", "accounts.name as line", "accounts.account", "accounts.idx as position"]
    if field is not None:
        fields.append(f"accounts.{field} as vendor")
    found: dict[str, dict[str, tuple[int, tuple[str, str, str]]]] = {}
    for row in ledger.iter_all(
        JOURNAL_ENTRY, fields=fields, filters=filters, order_by=f"{PAGE_ORDER}, accounts.idx asc"
    ):
        if not row.get("line"):
            continue
        line = (str(row["line"]), str(row.get("account") or ""), str(row.get("vendor") or ""))
        found.setdefault(str(row["entry"]), {})[line[0]] = (int(row.get("position") or 0), line)
    return {
        entry: tuple(line for _, line in sorted(lines.values(), key=lambda pair: pair[0]))
        for entry, lines in found.items()
    }


def _reached_by_bank_lines(ledger: Ledger) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """For each entry, the Mercury ids of the bank lines allocated to it, and the bank lines without an id.

    The match lives in a Bank Transaction's `payment_entries` child table.
    One paged read says which submitted bank lines exist and another, asking
    for the child table's fields, gives their payment rows; a bank line with
    no payment rows reaches no entry. Every submitted bank line is read,
    whatever its status: ERPNext calls one Reconciled only once it is fully
    allocated, and a partly allocated one pays an entry just the same. A
    cancelled one pays nothing and stays out. A row with no Mercury id did
    not come from the sync -- a hand import, a statement upload -- so the
    money it moved is unknown, and an entry it is matched to cannot be traced
    whatever else reaches it.
    """
    reached: dict[str, list[str]] = {}
    untraceable: dict[str, list[str]] = {}
    payments: dict[str, list[dict[str, Any]]] = {}
    for payment in ledger.iter_all(
        BANK_TRANSACTION,
        fields=["name", "payment_entries.payment_document", "payment_entries.payment_entry"],
        filters=[["docstatus", "=", 1]],
        order_by=f"{PAGE_ORDER}, payment_entries.idx asc",
    ):
        payments.setdefault(str(payment["name"]), []).append(payment)
    for row in ledger.iter_all(
        BANK_TRANSACTION,
        fields=["name", TRANSACTION_ID_FIELD],
        filters=[["docstatus", "=", 1]],
        order_by=PAGE_ORDER,
    ):
        bank_line = str(row["name"])
        transaction_id = row.get(TRANSACTION_ID_FIELD)
        for payment in payments.get(bank_line, ()):
            if payment.get("payment_document") != JOURNAL_ENTRY or not payment.get("payment_entry"):
                continue
            entry = str(payment["payment_entry"])
            if transaction_id:
                reached.setdefault(entry, []).append(str(transaction_id))
            else:
                untraceable.setdefault(entry, []).append(bank_line)
    return reached, untraceable


def _live_ledger_rows(ledger: Ledger, field: str, company: str) -> dict[str, list[tuple[str, str, str]]]:
    """Entry name -> its live GL rows, from one paged read of every Journal Entry's of `company`."""
    rows: dict[str, list[tuple[str, str, str]]] = {}
    for row in ledger.iter_all(
        GL_ENTRY,
        fields=["name", "account", "voucher_no", field],
        filters=[["voucher_type", "=", JOURNAL_ENTRY], ["is_cancelled", "=", 0], ["company", "=", company]],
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
    vendor_of = {transaction.id: site.vendors.vendor_for(transaction, own_account_ids=own) for transaction in traced}
    if not any(vendor_of.values()) and not any(expects_vendor(transaction, own) for transaction in traced):
        kinds = ", ".join(sorted({transaction.kind for transaction in traced}))
        return EntryGroup.ON_PURPOSE, None, f"{kinds}: {NOT_SPEND}"
    # Every traced transaction has to give the Supplier, not only some: an
    # entry that also carries a transfer would put the vendor on it too.
    gaps = [
        _gap(transaction, vendor_of[transaction.id], site, own)
        for transaction in traced
        if site.suppliers.get(vendor_of[transaction.id] or "") is None
    ]
    if gaps:
        return EntryGroup.NEEDS_PERSON, None, "; ".join(gaps)
    suppliers = {site.suppliers[vendor] for vendor in vendor_of.values() if vendor is not None}
    if len(suppliers) > 1:
        return EntryGroup.NEEDS_PERSON, None, DIFFERENT_VENDORS
    supplier = suppliers.pop()
    return EntryGroup.VENDOR, supplier, f"{supplier} from {', '.join(ids)}"


def _gap(transaction: Transaction, vendor: str | None, site: VendorSite, own: set[str]) -> str:
    """Why a traced transaction gives no Supplier, in the words `vendors unlisted` uses."""
    if vendor is not None:
        return f"vendors.toml names {vendor} but the site has no Supplier"
    if not expects_vendor(transaction, own):
        # Another movement in an entry with vendor spend in it.
        return f"{transaction.id} is {transaction.kind}: {NOT_SPEND}"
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


# --- writing the vendor on submitted entries ----------------------------------


def repost_refusals(admin: Ledger, field: str) -> list[str]:
    """Why a vendor written on a submitted entry would not reach its ledger rows; empty when it would.

    ERPNext reposts a submitted Journal Entry's GL rows when a dimension on
    its lines changes, but only if Journal Entry is a repost Allowed DocType,
    and the line field can change after submit only if the dimension was
    created while it was one. With the immutable ledger on this command
    rewrites nothing: that setting says the ledger's past rows stay as they are.
    """
    settings = admin.get(_ACCOUNTS_SETTINGS, _ACCOUNTS_SETTINGS)
    refusals = []
    if int(settings.get("enable_immutable_ledger") or 0) == 1:
        refusals.append(
            "Accounts Settings has Enable Immutable Ledger on; "
            "this command does not rewrite a submitted entry's ledger rows while it is"
        )
    if not any(row.get("document_type") == JOURNAL_ENTRY for row in settings.get("repost_allowed_types") or []):
        refusals.append(
            "Journal Entry is not in Accounts Settings' repost Allowed DocTypes, "
            "so ERPNext would refuse to repost a submitted entry's ledger rows"
        )
    line_field = dimension_fields(admin, field).get(_JOURNAL_ENTRY_ACCOUNT)
    if line_field is None:
        refusals.append(
            f"{_JOURNAL_ENTRY_ACCOUNT} has no {field} field; run `runningtab vendors install-dimension` first"
        )
    elif int(line_field.get("allow_on_submit") or 0) != 1:
        refusals.append(
            f"the {field} field on {_JOURNAL_ENTRY_ACCOUNT} cannot change after submit; "
            "ERPNext decided that when the dimension was created"
        )
    return refusals


def apply_entry_vendors(
    admin: Ledger,
    verdicts: Iterable[EntryVerdict],
    field: str,
    *,
    company: str,
    sending: Callable[[EntryWrite], None] | None = None,
) -> list[EntryWrite]:
    """Write the vendor on each `SET` entry, and report every verdict with what became of it.

    Each line goes back exactly as read with only `field` changed -- its name
    too, so ERPNext edits the rows it has rather than replacing them -- and
    the save carries the `modified` the plan read, so an entry a person
    touched since is refused, not overwritten. ERPNext sees a dimension
    change on a submitted entry and queues the repost of its GL rows itself.

    Each entry is read fresh first, and one of another company is left.
    Then Books Closed Through is read again, one Company read per entry: a
    quarter closed while the run sat at its prompt must not have its ledger
    rows rewritten. The entry's live GL rows are read next, so `half_done`
    can prove the repost kept every account and amount. `sending`, when
    given, is handed each entry with those rows just before its write goes
    out, so a caller interrupted mid-write still holds what to compare.

    A refusal of one entry is that entry's result and the rest go on; a site
    throttling us or refusing the credential ends the run, since every
    remaining entry would be told the same thing. A failure before the write
    is sent leaves the entry `not written`. A write whose answer is a 5xx, a
    success that could not be decoded, or a dropped connection may still have
    been committed, so the entry is read back: its lines say whether it was
    written, and when that read fails too the run stops with
    `WriteOutcomeUnknownError`.
    """
    writes: list[EntryWrite] = []
    for verdict in verdicts:
        if verdict.group is not EntryGroup.VENDOR or verdict.state is not EntryState.SET:
            writes.append(EntryWrite(verdict, str(verdict.state or verdict.group), ()))
            continue
        try:
            writes.append(_write_vendor(admin, verdict, field, company, sending))
        except RateLimitError, PermissionError_:
            raise
        except TimestampMismatchError:
            writes.append(EntryWrite(verdict, CHANGED, ()))
        except FrappeError as exc:
            writes.append(EntryWrite(verdict, plain_message(exc.message), ()))
        except httpx2.TransportError as exc:
            writes.append(EntryWrite(verdict, f"{NOT_WRITTEN}: {_transport_reason(exc)}", ()))
    return writes


def _write_vendor(
    admin: Ledger,
    verdict: EntryVerdict,
    field: str,
    company: str,
    sending: Callable[[EntryWrite], None] | None,
) -> EntryWrite:
    doc = admin.get(JOURNAL_ENTRY, verdict.journal_entry)
    # Before the lock: `company`'s Books Closed Through says nothing about
    # another company's entry.
    if str(doc.get("company") or "") != company:
        return EntryWrite(verdict, OTHER_COMPANY, ())
    lock = read_lock(admin, company)
    if lock.closed_through is not None and verdict.posting_date <= lock.closed_through:
        return EntryWrite(verdict, CLOSED_SINCE, ())
    if int(doc.get("docstatus") or 0) != 1 or str(doc.get("modified") or "") != verdict.modified:
        return EntryWrite(verdict, CHANGED, ())
    before = tuple(
        (str(row.get("name") or ""), *_amounts(row)) for row in _entry_ledger_rows(admin, verdict.journal_entry)
    )
    lines = [{**line, field: verdict.supplier} for line in doc.get("accounts") or ()]
    if sending is not None:
        sending(EntryWrite(verdict, OUTCOME_UNKNOWN, before))
    try:
        admin.update(JOURNAL_ENTRY, verdict.journal_entry, {"accounts": lines, "modified": verdict.modified})
    except FrappeError as exc:
        # A 4xx is the site refusing this document, and nothing was saved. A
        # 5xx can come from the proxy after ERPNext committed the save, and a
        # success whose body could not be decoded is a save that answered.
        if exc.status is not None and _REFUSED <= exc.status < _SERVER_ERROR:
            raise
        return _read_back(admin, EntryWrite(verdict, WRITTEN, before), field, _server_reason(exc))
    except httpx2.TransportError as exc:
        return _read_back(admin, EntryWrite(verdict, WRITTEN, before), field, _transport_reason(exc))
    return EntryWrite(verdict, WRITTEN, before)


def _read_back(admin: Ledger, write: EntryWrite, field: str, reason: str) -> EntryWrite:
    """Whether a write whose answer was lost landed: `written` when the entry's lines now carry the Supplier."""
    try:
        doc = admin.get(JOURNAL_ENTRY, write.verdict.journal_entry)
    except (FrappeError, httpx2.TransportError) as exc:
        reread = plain_message(exc.message) if isinstance(exc, FrappeError) else _transport_reason(exc)
        raise WriteOutcomeUnknownError(
            dataclasses.replace(write, result=f"outcome unknown: {reason}"),
            f"{reason}; reading the entry back failed: {reread}",
        ) from exc
    lines = doc.get("accounts") or []
    if lines and all(line.get(field) == write.verdict.supplier for line in lines):
        return write
    # A proxy can answer 504 while the server is still saving, so the write
    # may land after this read. The snapshot stays, for `half_done` to check.
    return dataclasses.replace(write, result=f"{NOT_WRITTEN_WHEN_READ}: {reason}")


def may_still_land(write: EntryWrite) -> bool:
    """A write that was sent, whose answer was lost, and that the read-back did not see."""
    return write.result.startswith(f"{NOT_WRITTEN_WHEN_READ}: ")


def _transport_reason(exc: httpx2.TransportError) -> str:
    return str(exc) or type(exc).__name__


def _server_reason(exc: FrappeError) -> str:
    """A 5xx, or a success that could not be decoded, in one line: often HTML, so tags go and length is capped."""
    text = " ".join(_ANY_TAG.sub(" ", exc.message).split())
    return f"HTTP {exc.status}: {text[:120]}" if text else f"HTTP {exc.status}"


def half_done(
    admin: Ledger,
    written: Iterable[EntryWrite],
    field: str,
    *,
    timeout_s: float = 300.0,
    poll_s: float = 10.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[tuple[EntryWrite, str]]:
    """The written entries the repost has not finished, each with what is wrong, once `timeout_s` runs out.

    ERPNext reposts in a background job, so this asks again every `poll_s`
    until every entry's lines and live GL rows all carry its Supplier and
    those rows hold the same accounts and amounts as before the write. Rows
    are compared by (account, debit, credit) and never by name: a repost
    replaces the rows, so their names change. A write that may still land
    (`may_still_land`) is watched too, and one that never does is reported
    as `DID_NOT_LAND`; any other write that is not `WRITTEN` changed
    nothing and is not checked. Once every other entry is confirmed, a
    write still not seen on the site is waited for `_NOT_LANDED_POLLS` more
    polls, not the whole timeout.

    At the timeout, an entry whose lines carry the vendor and whose rows
    kept every amount but are not tagged yet is reported as `REPOST_QUEUED`:
    nothing is known to be wrong, the repost has not run. An entry proven
    wrong -- rows changed, lines untagged -- keeps what is wrong with it.

    A rehearsal on ERPNext 16 finished the write and its repost in under a
    minute, so the default wait is five minutes. Each poll is two paged
    lists per `IN_CHUNK` entries, their lines and their GL rows.
    """
    pending = [write for write in written if write.result == WRITTEN or may_still_land(write)]
    deadline = clock() + timeout_s
    not_landed_polls = 0
    while pending:
        wrong = _what_is_wrong(admin, pending, field)
        if not wrong:
            return []
        if all(why.startswith(DID_NOT_LAND) for _, why in wrong):
            if not_landed_polls >= _NOT_LANDED_POLLS:
                return wrong
            not_landed_polls += 1
        else:
            not_landed_polls = 0
        if clock() >= deadline:
            return [(write, _at_timeout(why, timeout_s)) for write, why in wrong]
        pending = [write for write, _ in wrong]
        sleep(poll_s)
    return []


def _at_timeout(why: str, timeout_s: float) -> str:
    """What to say of an entry still unconfirmed when the wait ran out."""
    if why == ROWS_NOT_TAGGED:
        return f"{REPOST_QUEUED} after {timeout_s:.0f} s; run the plan again"
    return why


def _what_is_wrong(admin: Ledger, pending: list[EntryWrite], field: str) -> list[tuple[EntryWrite, str]]:
    """Each pending entry not yet done, with each thing wrong joined by "; ".

    A line counts as tagged only when it is one of the lines the plan read
    and it carries the Supplier, so a line a paged read skipped reads as not
    tagged and is asked about again on the next poll.
    """
    names = [write.verdict.journal_entry for write in pending]
    vendor_of_line: dict[tuple[str, str], str] = {}
    rows_of: dict[str, list[dict[str, Any]]] = {}
    # In chunks, as `runningtab.period.documents` reads by name: some 250
    # names fill an 8 kB query string, and past that the site answers 414.
    for start in range(0, len(names), IN_CHUNK):
        chunk = names[start : start + IN_CHUNK]
        for row in admin.iter_all(
            JOURNAL_ENTRY,
            # Frappe's v2 list returns one row per child row for `accounts.*`
            # fields; an un-aliased child `name` would overwrite the entry's.
            fields=["name as entry", "accounts.name as line", f"accounts.{field} as vendor"],
            filters=[["name", "in", chunk]],
            # The classification's order: by entry, then line position, so one
            # entry's lines hold still across a page boundary.
            order_by=f"{PAGE_ORDER}, accounts.idx asc",
        ):
            key = (str(row.get("entry") or ""), str(row.get("line") or ""))
            vendor_of_line[key] = str(row.get("vendor") or "")
        for row in admin.iter_all(
            GL_ENTRY,
            fields=["name", "account", "debit", "credit", "voucher_no", field],
            filters=[["voucher_type", "=", JOURNAL_ENTRY], ["voucher_no", "in", chunk], ["is_cancelled", "=", 0]],
            order_by=PAGE_ORDER,
        ):
            rows_of.setdefault(str(row.get("voucher_no") or ""), []).append(row)
    wrong = []
    for write in pending:
        entry, supplier = write.verdict.journal_entry, write.verdict.supplier
        lines = [line for line, _, _ in write.verdict.lines]
        rows = rows_of.get(entry, [])
        reasons = []
        if not lines or any(vendor_of_line.get((entry, line)) != supplier for line in lines):
            reasons.append(LINES_NOT_TAGGED)
        before = collections.Counter((account, debit, credit) for _, account, debit, credit in write.ledger_before)
        if collections.Counter(_amounts(row) for row in rows) != before:
            reasons.append(ROWS_CHANGED)
        if not rows or any(row.get(field) != supplier for row in rows):
            reasons.append(ROWS_NOT_TAGGED)
        if reasons == [LINES_NOT_TAGGED, ROWS_NOT_TAGGED] and may_still_land(write):
            # Nothing of the write is on the site: it never landed, which is
            # not a repost that failed.
            wrong.append((write, f"{DID_NOT_LAND}: lines carry no vendor"))
        elif reasons:
            wrong.append((write, "; ".join(reasons)))
    return wrong


def _entry_ledger_rows(ledger: Ledger, entry: str, *fields: str) -> Iterable[dict[str, Any]]:
    """One entry's live GL rows, with their accounts and amounts and any `fields` asked for."""
    return ledger.iter_all(
        GL_ENTRY,
        fields=["name", "account", "debit", "credit", *fields],
        filters=[["voucher_type", "=", JOURNAL_ENTRY], ["voucher_no", "=", entry], ["is_cancelled", "=", 0]],
        order_by=PAGE_ORDER,
    )


def _amounts(row: dict[str, Any]) -> tuple[str, Decimal, Decimal]:
    """(account, debit, credit); the site sends amounts as JSON numbers, read through `str` so 41.99 stays 41.99."""
    return str(row.get("account") or ""), Decimal(str(row.get("debit") or 0)), Decimal(str(row.get("credit") or 0))
