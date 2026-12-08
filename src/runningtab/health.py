"""Whether the books are actually current: seven checks (eight with a vendors.toml) and one exit code.

The books integration's likeliest failure is not a crash, it is silence -- a
webhook Mercury disabled after repeated delivery failures, a cursor that
stopped advancing, entries a person parked in suspense and never came back
for, a quarter reopened after its books were handed off. Each leaves a ledger
that looks fine and is wrong, and none of them raises anything. This module is
the thing that looks.

Everything here returns data; `runningtab.cli` prints it and picks the exit code.
Six of the seven checks run today. Webhook health needs a webhook the ingest has
not registered, so it never runs. The cursor check runs, but needs the ingest's
state on the machine running the report. Each says so rather than passing
vacuously -- a check that reports success because it did not run is worse than
no check at all.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import enum
import pathlib
import textwrap
import tomllib
from collections.abc import Callable, Iterable, Sequence
from decimal import Decimal
from typing import Any, Protocol

import httpx2
from google.api_core.exceptions import GoogleAPIError
from google.auth.exceptions import GoogleAuthError
from icedcoffee_sync.erpnext.accounts import document_name
from icedcoffee_sync.frappe.errors import FrappeError

from runningtab.chart import ChartError
from runningtab.coa import NoSoleCompanyError
from runningtab.mercury.client import MercuryError
from runningtab.mercury.entries import EntryGroup, EntryState, EntryVerdict
from runningtab.mercury.ingest import BalanceCheck, uncoded_ages
from runningtab.mercury.ingest import reconcile as account_balance
from runningtab.mercury.mapping import MappingError
from runningtab.mercury.models import Account, CreditAccount, Status, Transaction
from runningtab.mercury.state import RETENTION, Cursor
from runningtab.period import PeriodError
from runningtab.site import SiteCredentialError
from runningtab.vendors import Gap, VendorsError, VendorSite, unlisted

# The statuses whose effect on `currentBalance` has actually been measured:
# `sent` counts toward it, `pending` and `failed` do not, on two sandbox
# accounts that then reconciled exactly. `cancelled`, `reversed`, and `blocked`
# are in the bank's enum and occurred in none of those reads, so the arithmetic
# treats them the way `models.UNBALANCED_STATUSES` says -- as counting -- and
# this report says out loud that it saw one. Absorbing an unmeasured status
# silently is how a real discrepancy gets explained away.
MEASURED_STATUSES: frozenset[Status] = frozenset({Status.SENT, Status.PENDING, Status.FAILED})

# How old an uncoded settled row may be before the report fails. A fortnight:
# a row coded within the working week after it settles is the normal state of
# the books, and one still uncoded two weeks on has been forgotten.
UNCODED_LIMIT_DAYS = 14

# How long since the ingest last caught up with the event log before the
# report fails. A week: long enough for a sync run by hand on a weekly rhythm,
# and still far inside the 90 days after which the log cannot be resumed.
CURSOR_LIMIT_DAYS = 7


class Outcome(enum.StrEnum):
    """How a check came out. Only `PASS` and `SKIP` are ever acceptable."""

    PASS = "pass"  # noqa: S105 -- an outcome, not a credential
    FAIL = "fail"
    # The check is not built yet. The only outcome `--strict` promotes, and
    # the only one that means "nothing here has gone wrong".
    SKIP = "n/a"
    # A check that exists could not run: a credential unset or refused, an
    # unreachable site, a missing account, a short read. Never gated behind a
    # flag -- an unanswerable check is out of bounds by definition, because
    # the report cannot say whether the books are current without it.
    ERROR = "error"


@dataclasses.dataclass(frozen=True)
class Check:
    """One named section of the report."""

    key: str
    title: str
    outcome: Outcome
    summary: str
    detail: tuple[str, ...] = ()


def exit_code(checks: Sequence[Check], *, strict: bool) -> int:
    """0 only when nothing is out of bounds.

    A skipped check is not a failure by default: webhook health cannot run
    until a webhook is registered, and the cursor check cannot run where the
    ingest has no state, such as CI; a command that always exits 1 there gets
    wired to nothing. `--strict` is for a machine that runs the ingest, where
    a skip means a regression rather than a known gap.
    """
    if any(check.outcome in (Outcome.FAIL, Outcome.ERROR) for check in checks):
        return 1
    if strict and any(check.outcome is Outcome.SKIP for check in checks):
        return 1
    return 0


def wrapped(text: str) -> tuple[str, ...]:
    """One explanatory sentence as indented report lines."""
    return tuple(f"  {line}" for line in textwrap.wrap(text, width=94))


def skipped(key: str, title: str, needs: str) -> Check:
    """A check that has nothing to run against yet, and says what it is waiting for.

    The summary is the same sentence for all three, so the detail line carries
    the part that differs: what specifically has to exist before this one can
    run. Three identical "not available" lines would tell a reader nothing
    about which is closest to being real.
    """
    return Check(
        key=key,
        title=title,
        outcome=Outcome.SKIP,
        summary="not available: needs the Mercury ingest",
        detail=wrapped(needs),
    )


# --- the balance invariant ------------------------------------------------


@dataclasses.dataclass(frozen=True)
class AccountLedger:
    """One account's reported balance next to the transactions behind it."""

    account_id: str
    label: str
    current_balance: Decimal
    transactions: tuple[Transaction, ...]


@dataclasses.dataclass(frozen=True)
class Reconciliation:
    """What one account's arithmetic came to."""

    # The arithmetic itself is the ingest's, not a second copy: one client
    # reads the bank and one function sums it, so the number this report
    # prints is the number the ingest acts on.
    balance: BalanceCheck
    settled_count: int
    # The three counts are disjoint and cover the account: `currentBalance`
    # counts the settled ones, is known not to count the unsettled ones, and
    # nothing has established what it does with the unclassified ones. That
    # last group is the one the check exists to surface, so it is counted on
    # its own rather than folded into either measured side.
    unsettled_count: int
    unclassified_count: int

    @property
    def label(self) -> str:
        """What a person reading the report calls this account."""
        return self.balance.label

    @property
    def account_id(self) -> str:
        return self.balance.account_id

    @property
    def current_balance(self) -> Decimal:
        """The balance the bank reports."""
        return self.balance.reported

    @property
    def settled_total(self) -> Decimal:
        """The sum of the rows `currentBalance` counts."""
        return self.balance.computed

    @property
    def delta(self) -> Decimal:
        """Settled sum minus the balance the bank reports. Zero, or something is wrong."""
        return self.balance.difference

    @property
    def reconciles(self) -> bool:
        """Exact equality. There is no tolerance to set: both sides are exact decimals."""
        return self.balance.ok


def unclassified(transaction: Transaction) -> bool:
    """Whether nobody has measured what `currentBalance` does with this row's status."""
    return transaction.status not in MEASURED_STATUSES


def settled_total(transactions: Iterable[Transaction]) -> Decimal:
    """Sum of the transactions `currentBalance` counts -- everything but pending and failed."""
    return account_balance("", "", Decimal(0), transactions).computed


def reconcile(ledgers: Iterable[AccountLedger]) -> list[Reconciliation]:
    """The invariant, per account. Exact and free, and it catches a short read."""
    results = []
    for ledger in ledgers:
        settled = [t for t in ledger.transactions if t.is_postable]
        unsettled = [t for t in ledger.transactions if not t.counts_toward_balance]
        unmeasured = [t for t in ledger.transactions if unclassified(t)]
        results.append(
            Reconciliation(
                balance=account_balance(ledger.account_id, ledger.label, ledger.current_balance, ledger.transactions),
                settled_count=len(settled),
                unsettled_count=len(unsettled),
                unclassified_count=len(unmeasured),
            )
        )
    return results


def _amount(value: Decimal) -> str:
    return f"{value:,.2f}"


def unclassified_statuses(ledgers: Iterable[AccountLedger]) -> dict[str, int]:
    """Transaction statuses whose effect on `currentBalance` has never been established, and how many carry them.

    The sum counts them, which is a guess, so the report says so rather than
    letting the guess ride. Whichever way one of these actually behaves,
    absorbing it silently is how a real discrepancy gets explained away.

    Counted by `raw_status`, not by the parsed enum: a status Mercury adds
    later parses to `blocked`, and reporting it under that name would name the
    wrong thing to go and decide about.
    """
    counts: dict[str, int] = {}
    for ledger in ledgers:
        for transaction in ledger.transactions:
            if unclassified(transaction):
                counts[transaction.raw_status] = counts.get(transaction.raw_status, 0) + 1
    return dict(sorted(counts.items()))


def check_balance_invariant(ledgers: Sequence[AccountLedger]) -> Check:
    """For each account, the settled transactions must sum to `currentBalance`."""
    title = "balance invariant"
    if not ledgers:
        return Check(
            key="balance-invariant",
            title=title,
            outcome=Outcome.ERROR,
            summary="no accounts read",
            detail=wrapped("Mercury returned no accounts at all, which is not a state this organisation can be in"),
        )
    results = reconcile(ledgers)
    detail = []
    for result in results:
        mark = "ok " if result.reconciles else "OFF"
        counts = f"{result.settled_count} settled, {result.unsettled_count} pending/failed"
        if result.unclassified_count:
            counts += f", {result.unclassified_count} unclassified"
        line = (
            f"  {mark} {result.label}: settled {_amount(result.settled_total)} "
            f"vs currentBalance {_amount(result.current_balance)} "
            f"({counts})"
        )
        if not result.reconciles:
            line += f" -- off by {_amount(result.delta)}"
        detail.append(line)

    unclassified = unclassified_statuses(ledgers)
    if unclassified:
        detail.extend(
            wrapped(
                "counted in every sum above, because nothing has established whether currentBalance counts "
                "them: " + ", ".join(f"{count} {status}" for status, count in unclassified.items()) + ". "
                "Decide from a real account and put the status on the right side of "
                "runningtab.mercury.models.UNBALANCED_STATUSES."
            )
        )

    off = [r for r in results if not r.reconciles]
    if off or unclassified:
        problems = []
        if off:
            problems.append(f"{len(off)} of {len(results)} accounts do not reconcile")
        if unclassified:
            problems.append(f"{sum(unclassified.values())} transactions carry an unclassified status")
        return Check(
            key="balance-invariant",
            title=title,
            outcome=Outcome.FAIL,
            summary="; ".join(problems),
            detail=tuple(detail),
        )
    return Check(
        key="balance-invariant",
        title=title,
        outcome=Outcome.PASS,
        summary=f"{len(results)} accounts reconcile exactly",
        detail=tuple(detail),
    )


# --- suspense contents ----------------------------------------------------

# The ledger holds submitted documents only: ERPNext writes GL Entries in
# `on_submit`, so a draft against the suspense account has none of them and
# this check does not see it. That is fine now that nothing machine-made lands
# there: the Mercury ingest posts Bank Transactions, which reach the general
# ledger only when a person reconciles them, so an entry against 5299 is one a
# person made -- a voucher they reconciled a statement line to because they
# could not yet say where it belongs -- and a person's voucher is submitted.
SUSPENSE_DOCTYPE = "GL Entry"
_SUSPENSE_FIELDS = ["posting_date", "debit", "credit", "voucher_type", "voucher_no", "remarks", "creation"]


@dataclasses.dataclass(frozen=True)
class SuspenseEntry:
    """One ledger entry against the suspense account."""

    posting_date: dt.date
    creation: str
    amount: Decimal
    voucher_type: str
    voucher_no: str
    remarks: str


@dataclasses.dataclass(frozen=True)
class SuspenseState:
    """What sits in suspense, and since when."""

    balance: Decimal
    entry_count: int
    # The posting date on which the balance last left zero -- None when the
    # account is empty. Not simply the oldest entry: after a clear-out the
    # oldest entry is ancient and the account is fine.
    open_since: dt.date | None
    age_days: int
    # The entries that make up the current balance, in ledger order. Carried
    # here rather than recovered afterwards by date: a clear-out and a refill
    # on the same day are two runs that a date cannot separate, and the walk
    # below already knows where one ended.
    outstanding: tuple[SuspenseEntry, ...]

    @property
    def is_empty(self) -> bool:
        """Whether the account nets to nothing. A balance of zero is the only acceptable state."""
        return self.balance == 0


def _entry_order(entry: SuspenseEntry) -> tuple[dt.date, str]:
    return (entry.posting_date, entry.creation)


def suspense_state(entries: Sequence[SuspenseEntry], as_of: dt.date) -> SuspenseState:
    """Aggregate the suspense account, ageing from the last time it was empty.

    Walking a running balance rather than taking the oldest entry: a
    reclassification leaves the original entry in place with an opposite one
    beside it, so an account that was emptied last week would otherwise report
    the age of the first thing that ever landed in it.

    The balance returning to zero is the only evidence available that a run
    ended -- no ledger field links a reclassification back to what it
    reverses, or a refund back to its charge -- so two unrelated entries of
    opposite sign and equal amount read as a clear-out. The closing balance is
    right either way; the age, the open date and the listing are not. For a
    caller whose outcome is the balance alone, as the suspense check's is,
    that costs only the report. For a caller whose outcome depends on the age,
    it can turn a fail into a pass. Separating the two needs provenance
    nothing writes yet.
    """
    balance = Decimal(0)
    open_since: dt.date | None = None
    outstanding: list[SuspenseEntry] = []
    for entry in sorted(entries, key=_entry_order):
        was_empty = balance == 0
        balance += entry.amount
        outstanding.append(entry)
        if balance == 0:
            open_since = None
            outstanding.clear()
        elif was_empty:
            open_since = entry.posting_date
    age = (as_of - open_since).days if open_since is not None else 0
    return SuspenseState(
        balance=balance,
        entry_count=len(entries),
        open_since=open_since,
        age_days=age,
        outstanding=tuple(outstanding),
    )


def check_suspense(state: SuspenseState, account: str) -> Check:
    """Anything left in suspense is unfinished bookkeeping, so a balance fails."""
    title = "suspense contents"
    if state.is_empty:
        return Check(
            key="suspense-contents",
            title=title,
            outcome=Outcome.PASS,
            summary=f"{account} is empty ({state.entry_count} historical entries, all cleared)",
        )
    return Check(
        key="suspense-contents",
        title=title,
        outcome=Outcome.FAIL,
        summary=f"{_amount(state.balance)} sitting in {account}, oldest {state.age_days} days",
        detail=_outstanding_lines(state),
    )


def _outstanding_lines(state: SuspenseState) -> tuple[str, ...]:
    """When the open run began and each entry in it, as report lines.

    Shared by every check that ages a ledger account, so a person reads the
    same line for an entry whichever section lists it.
    """
    lines = [f"  open since {state.open_since} ({state.age_days} days)"]
    for entry in state.outstanding:
        remarks = entry.remarks.strip().replace("\n", " ")
        if len(remarks) > 80:
            remarks = remarks[:77] + "..."
        lines.append(
            f"  {entry.posting_date} {_amount(entry.amount):>14}  {entry.voucher_type} {entry.voucher_no}"
            + (f"  {remarks}" if remarks else "")
        )
    return tuple(lines)


# --- pending resolution ---------------------------------------------------

# How long a contested charge may sit in the pending-resolution account. A
# dispute with the card issuer takes weeks, so an open balance is expected and
# listed; one still open after a quarter has been forgotten, not worked.
PENDING_RESOLUTION_LIMIT_DAYS = 90
_PENDING_RESOLUTION_KEY = "pending-resolution"
_PENDING_RESOLUTION_TITLE = "pending resolution, aged"


def check_pending_resolution(
    state: SuspenseState, account: str, *, limit_days: int = PENDING_RESOLUTION_LIMIT_DAYS
) -> Check:
    """An open balance passes while it is young and fails once it is older than `limit_days`.

    The same ledger read and ageing as the suspense check, a different rule:
    there an open balance is unfinished bookkeeping, here it is a charge the
    company is contesting and is waiting on someone else to settle. A credit
    balance is aged the same way: it is a refund coded here whose charge was
    not, and just as much someone's to resolve. Because the outcome rests on
    the age, an unrelated refund coded here for exactly a disputed charge's
    amount reads as that dispute cleared, so the section can pass, or report
    a younger account, while the dispute is still open (see `suspense_state`).
    """
    if state.is_empty:
        return Check(
            key=_PENDING_RESOLUTION_KEY,
            title=_PENDING_RESOLUTION_TITLE,
            outcome=Outcome.PASS,
            summary=f"{account} is empty ({state.entry_count} historical entries, all cleared)",
        )
    held = f"{state.balance:+,.2f} in {account}"
    if state.age_days > limit_days:
        return Check(
            key=_PENDING_RESOLUTION_KEY,
            title=_PENDING_RESOLUTION_TITLE,
            outcome=Outcome.FAIL,
            summary=f"{held}, open {state.age_days} days, over the {limit_days}-day limit",
            detail=_outstanding_lines(state),
        )
    return Check(
        key=_PENDING_RESOLUTION_KEY,
        title=_PENDING_RESOLUTION_TITLE,
        outcome=Outcome.PASS,
        summary=f"{held}, open {state.age_days} days",
        detail=_outstanding_lines(state),
    )


def no_pending_resolution_account() -> Check:
    """The chart tags no account `pending-resolution`, so there is nothing to age.

    A pass, not a skip: a chart that holds no disputes is a complete state,
    and `--strict` would count a skip as a failure.
    """
    return Check(
        key=_PENDING_RESOLUTION_KEY,
        title=_PENDING_RESOLUTION_TITLE,
        outcome=Outcome.PASS,
        summary="the chart tags no account pending-resolution; nothing to age",
    )


class _Reader(Protocol):
    """The slice of the Frappe client the suspense read needs."""

    def iter_all(self, doctype: str, **kwargs: Any) -> Any: ...


class MercuryReader(Protocol):
    """The slice of the Mercury client the balance invariant needs."""

    def accounts(self) -> list[Account]: ...
    def credit_accounts(self) -> list[CreditAccount]: ...
    def account_transactions(self, account_id: str, *, start: dt.datetime | None = None) -> list[Transaction]: ...


def _gl_money(value: object) -> Decimal:
    """A GL Entry amount as an exact decimal.

    The Frappe client parses responses with the standard library's defaults,
    so debit and credit arrive as floats. `str()` first: `Decimal(float)`
    would carry the binary representation's tail into the ledger arithmetic.
    """
    if value in (None, ""):
        return Decimal(0)
    return Decimal(str(value))


def read_suspense_entries(client: _Reader, company: str, account: str) -> list[SuspenseEntry]:
    """Every live ledger entry against the suspense account.

    Paged through `iter_all`, never a capped `list`: a short read here would
    report a full suspense account as empty, which is precisely the silence
    this command exists to break. Cancelled entries are excluded -- they no
    longer affect the balance.
    """
    rows = client.iter_all(
        SUSPENSE_DOCTYPE,
        fields=_SUSPENSE_FIELDS,
        filters=[["account", "=", account], ["company", "=", company], ["is_cancelled", "=", 0]],
        order_by="posting_date asc",
    )
    return [
        SuspenseEntry(
            posting_date=dt.date.fromisoformat(str(row["posting_date"])),
            creation=str(row.get("creation") or ""),
            amount=_gl_money(row.get("debit")) - _gl_money(row.get("credit")),
            voucher_type=str(row.get("voucher_type") or ""),
            voucher_no=str(row.get("voucher_no") or ""),
            remarks=str(row.get("remarks") or ""),
        )
        for row in rows
    ]


def suspense_account_name(number: str, name: str, abbr: str) -> str:
    """The suspense account's ERPNext document name, derived the way ERPNext derives it."""
    return document_name(name, abbr, number)


# --- the report -----------------------------------------------------------


def _days(count: int) -> str:
    return f"{count} day" if count == 1 else f"{count} days"


def uncoded_spend(ledgers: Sequence[AccountLedger], now: dt.datetime, *, limit_days: int = UNCODED_LIMIT_DAYS) -> Check:
    """Settled, non-transfer transactions carrying no GL code at Mercury, aged by days since posting.

    The GL code is the one hint the person reconciling a Bank Transaction gets
    about which account it belongs in; a row without one has to be coded
    somewhere. Computed from the same read the balance invariant makes, by the
    same rule the ingest's own `uncoded` line uses, so the two never disagree
    about which rows they mean. A row uncoded for less than `limit_days` is a
    working week, not a lapse, and passes; the count still shows.
    """
    rows = uncoded_ages(
        [transaction for ledger in ledgers for transaction in ledger.transactions],
        now,
        own_account_ids=[ledger.account_id for ledger in ledgers],
    )
    if not rows:
        return Check(
            key="uncoded-spend",
            title="uncoded spend, aged",
            outcome=Outcome.PASS,
            summary="every settled row carries a GL code",
        )
    late = [(transaction_id, age) for transaction_id, age in rows if age > limit_days]
    if not late:
        noun = "row" if len(rows) == 1 else "rows"
        return Check(
            key="uncoded-spend",
            title="uncoded spend, aged",
            outcome=Outcome.PASS,
            summary=f"{len(rows)} uncoded {noun}, none older than {_days(limit_days)}",
        )
    return Check(
        key="uncoded-spend",
        title="uncoded spend, aged",
        outcome=Outcome.FAIL,
        summary=f"{len(late)} of {len(rows)} uncoded rows are older than {_days(limit_days)}",
        detail=tuple(f"  {transaction_id}  {age}d" for transaction_id, age in late),
    )


_UNTAGGED_KEY = "untagged-spend"
_UNTAGGED_TITLE = "spend without a vendor, aged"


def untagged_spend(
    ledgers: Sequence[AccountLedger],
    site: VendorSite,
    verdicts: Sequence[EntryVerdict],
    now: dt.datetime,
    *,
    limit_days: int = UNCODED_LIMIT_DAYS,
) -> Check:
    """Spend whose ledger entry carries no vendor, aged by its oldest transaction.

    Health measures coverage: does the ledger carry the vendor. An item is
    a name `vendors.toml` does not list, or a submitted entry that does not
    carry its vendor in both its lines and the ledger. Listing a name later
    does not clear an entry submitted blank; only tagging the entry does, so
    a vendor report cannot stay silently short. A tagged entry in a closed
    period is `SAME`, and no item.

    An entry a person must decide (`NEEDS_PERSON`) is an item only when it
    traces to a transaction no unlisted name already counts, so one row is
    never reported twice. An untraced entry is not known to be spend and
    stays out; the backfill plan names it.
    """
    if site.dimension_field is None:
        # The site's own words: the dimension may be absent, doubled, missing
        # its fields, or unreadable to this credential, and each has its own fix.
        return Check(
            key=_UNTAGGED_KEY,
            title=_UNTAGGED_TITLE,
            outcome=Outcome.ERROR,
            summary="; ".join(site.problems) or "the site's vendor dimension cannot be used",
        )
    transactions = {t.id: t for ledger in ledgers for t in ledger.transactions}
    items: list[tuple[int, str]] = []

    gaps = unlisted(transactions.values(), site.vendors, now, own_account_ids=[ledger.account_id for ledger in ledgers])
    # Only a vendor-name gap speaks for an entry's own problem: a missing
    # person is the bank line's party, and must not hide what is wrong with
    # the entry.
    counted = {transaction_id for gap in gaps if gap.gap is not Gap.PERSON for transaction_id in gap.transaction_ids}
    for gap in gaps:
        named = f"  id {gap.counterparty_id}" if gap.counterparty_id is not None else ""
        items.append((gap.oldest_days, f"{gap.gap}: {gap.name}{named} ({len(gap.transaction_ids)} rows)"))

    for verdict in verdicts:
        text = _entry_item(verdict, counted)
        if text is not None:
            items.append((_entry_age(verdict, transactions, now), text))

    if not items:
        return Check(
            key=_UNTAGGED_KEY,
            title=_UNTAGGED_TITLE,
            outcome=Outcome.PASS,
            summary="every card charge and reimbursement carries its vendor",
        )
    items.sort(key=lambda item: -item[0])
    detail = tuple(f"  {text}  {age}d" for age, text in items)
    late = sum(1 for age, _ in items if age > limit_days)
    if not late:
        noun = "item" if len(items) == 1 else "items"
        return Check(
            key=_UNTAGGED_KEY,
            title=_UNTAGGED_TITLE,
            outcome=Outcome.PASS,
            summary=f"{len(items)} {noun}, none older than {_days(limit_days)}",
            detail=detail,
        )
    return Check(
        key=_UNTAGGED_KEY,
        title=_UNTAGGED_TITLE,
        outcome=Outcome.FAIL,
        summary=f"{late} of {len(items)} items are older than {_days(limit_days)}",
        detail=detail,
    )


def _entry_item(verdict: EntryVerdict, counted: set[str]) -> str | None:
    """The item line for a submitted entry, or None when the entry is no item."""
    entry, supplier = verdict.journal_entry, verdict.supplier
    if verdict.group is EntryGroup.VENDOR:
        match verdict.state:
            case EntryState.SET:
                return f"{entry} submitted without its vendor {supplier}; run runningtab vendors backfill-entries"
            case EntryState.HALF:
                return (
                    f"{entry} has its vendor {supplier} on its lines but not in the ledger; "
                    "the repost did not finish (see /app/repost-accounting-ledger)"
                )
            case EntryState.OTHER:
                return f"{entry} names another vendor than {supplier}; a person decides which"
            case EntryState.CLOSED:
                return (
                    f"{entry} submitted without its vendor {supplier}, in a closed period; "
                    "waits for the reopen procedure"
                )
        return None
    if verdict.group is EntryGroup.NEEDS_PERSON and set(verdict.transaction_ids) - counted:
        return f"{entry} needs a person: {verdict.reason}"
    return None


def _entry_age(verdict: EntryVerdict, transactions: dict[str, Transaction], now: dt.datetime) -> int:
    """Days since the entry's oldest transaction posted, or since the entry's own date when none is on hand."""
    ages = [(now - (t.posted_at or t.created_at)).days for i in verdict.transaction_ids if (t := transactions.get(i))]
    if ages:
        return max(ages)
    return (now.date() - verdict.posting_date).days


def event_cursor_age(cursor: Cursor | None, now: dt.datetime, *, limit_days: int = CURSOR_LIMIT_DAYS) -> Check:
    """How long since the ingest last caught up with Mercury's event log.

    `synced_at` moves only when a sync applied everything it read, so a held
    cursor ages here exactly as an abandoned one does -- both mean the ledger
    stopped hearing from the bank. Past Mercury's retention the log can no
    longer be resumed at all, and the fix is a different command.
    """
    key, title = "event-cursor-age", "event cursor age"
    if cursor is None:
        return Check(
            key=key,
            title=title,
            outcome=Outcome.FAIL,
            summary="the ingest state holds no cursor",
            detail=wrapped("run `runningtab mercury snapshot` to establish one"),
        )
    age = (now - cursor.synced_at).days
    if age > RETENTION.days:
        return Check(
            key=key,
            title=title,
            outcome=Outcome.FAIL,
            summary=f"last synced {_days(age)} ago, past Mercury's {RETENTION.days}-day retention",
            detail=wrapped("the log cannot be resumed from here; re-snapshot with `runningtab mercury snapshot`"),
        )
    if age > limit_days:
        return Check(
            key=key,
            title=title,
            outcome=Outcome.FAIL,
            summary=f"last synced {_days(age)} ago, more than {limit_days}",
            detail=wrapped("run `runningtab mercury sync`; if it holds again, its ATTENTION lines say why"),
        )
    return Check(key=key, title=title, outcome=Outcome.PASS, summary=f"last synced {_days(age)} ago")


def no_ingest_state(path: pathlib.Path) -> Check:
    """The cursor check on a machine where the ingest has never run, such as CI."""
    check = skipped(
        "event-cursor-age",
        "event cursor age",
        "no ingest state on this machine; the ingest keeps its cursor where `runningtab mercury sync` runs. Looked in:",
    )
    # The path on a line of its own: wrapping would break it at a hyphen.
    return dataclasses.replace(check, detail=(*check.detail, f"  {path}"))


def webhook_subscription_placeholder() -> Check:
    """Mercury disables a webhook after consecutive delivery failures, invisibly from our side."""
    return skipped(
        "webhook-subscriptions",
        "webhook subscription health",
        "needs the ingest's webhook subscription to exist; there is nothing registered to report the status of",
    )


def guarded(key: str, title: str, run: Callable[[], Check]) -> Check:
    """Run one check, turning the ways it can fail to answer into the report itself.

    Every one of these is an `ERROR`, including a credential that is simply
    not configured. `SKIP` is reserved for the three checks that are not built
    yet; a check that exists and did not run leaves the report unable to say
    whether the books are current, and reporting success on that is the
    failure this command exists to prevent. The messages say what to set or
    create, so an `ERROR` is actionable rather than merely loud.

    The closed-periods check reaches further than the other two that run
    today -- the chart, the record bucket, a Mercury mapping file -- so its
    own refusals (`PeriodError`, `ChartError`, `MappingError`, a bad TOML
    file, and the two Google exceptions a missing or expired ADC credential
    can raise) are caught here too, the same list `runningtab.cli`'s `period
    close` and `period export` already refuse by name.

    `LookupError` and `OSError` are caught in a second clause, with the
    exception's own type name prefixed to the summary. Both are generic
    enough to come from a genuine bug -- `company_abbr`'s deliberate
    `LookupError` writes a full sentence, but its sibling `KeyError` from a
    typo'd dict key anywhere in the rebuild carries only the repr of the
    missing key, with no context at all -- and every other caught type here
    already writes a hand-composed, self-explaining message, so prefixing
    those would only be noise.
    """
    try:
        return run()
    except (
        # Every Mercury credential this command uses is fetched by
        # `runningtab.site`, so an unset token and a refused secret both arrive as
        # a `SiteCredentialError`. `MercuryError` covers the reads themselves:
        # an error status, a body the client cannot read, and a short read are
        # all subclasses, and all mean the same thing here -- no answer.
        SiteCredentialError,
        MercuryError,
        FrappeError,
        NoSoleCompanyError,
        httpx2.HTTPError,
        PeriodError,
        ChartError,
        MappingError,
        VendorsError,
        tomllib.TOMLDecodeError,
        GoogleAPIError,
        # ADC expiring or missing (constructing the record bucket client, or a
        # revoked/expired token discovered on a read) raises from google.auth,
        # not google.api_core -- GoogleAuthError is not a GoogleAPIError
        # subclass, so it needs naming here too or it crashes instead of
        # refusing.
        GoogleAuthError,
    ) as exc:
        return Check(key=key, title=title, outcome=Outcome.ERROR, summary=f"could not run: {exc}")
    except (
        # `company_abbr` raises LookupError for a company the site does not
        # have, or one with no abbreviation -- an operator naming the wrong
        # `--company` should read a line, not a stack. But `LookupError`'s
        # own subclass `KeyError` (and `IndexError`) is just as likely to be
        # a programming bug in the rebuild path, whose bare text alone is
        # useless -- the type name is what a reader needs to tell the two
        # apart.
        LookupError,
        OSError,
    ) as exc:
        return Check(key=key, title=title, outcome=Outcome.ERROR, summary=f"could not run: {type(exc).__name__}: {exc}")


def read_ledgers(
    client: MercuryReader,
    *,
    accounts: Sequence[Account] | None = None,
    credit_accounts: Sequence[CreditAccount] | None = None,
) -> list[AccountLedger]:
    """Every account, deposit and credit, with every transaction since it opened.

    Read per account rather than through the org-wide `/transactions`
    endpoint: only the per-account response carries a `total`, and without one
    a short read is undetectable. `/accounts` omits credit accounts entirely,
    so both endpoints are read or the card account is silently skipped.

    `accounts`/`credit_accounts` are optional so a caller that already has
    the account lists -- `runningtab.period.bank.read_ledgers`, checking
    `created_at` before this runs -- passes them straight through instead
    of this function fetching them a second time. `runningtab health` passes
    neither, so its own behaviour (one fetch, done here) is unchanged.
    """
    ledgers: list[AccountLedger] = []
    for account in accounts if accounts is not None else client.accounts():
        ledgers.append(
            AccountLedger(
                account_id=account.id,
                label=account.label,
                current_balance=account.current_balance,
                transactions=tuple(client.account_transactions(account.id, start=account.created_at)),
            )
        )
    for credit in credit_accounts if credit_accounts is not None else client.credit_accounts():
        ledgers.append(
            AccountLedger(
                account_id=credit.id,
                label=credit.label,
                current_balance=credit.current_balance,
                transactions=tuple(client.account_transactions(credit.id, start=credit.created_at)),
            )
        )
    return ledgers


def suspense_contents(client: Any, company: str, account: str, as_of: dt.date) -> Check:
    """What is in the suspense account, and how long it has been there."""
    if not client.list("Account", fields=["name"], filters=[["name", "=", account]], limit=1):
        return Check(
            key="suspense-contents",
            title="suspense contents",
            outcome=Outcome.ERROR,
            summary=f"{account} is not on this site",
            detail=wrapped(
                "the chart declares the suspense account; run `runningtab coa apply` so entries have somewhere to land"
            ),
        )
    entries = read_suspense_entries(client, company, account)
    return check_suspense(suspense_state(entries, as_of), account)


def pending_resolution_contents(client: Any, company: str, account: str, as_of: dt.date) -> Check:
    """What is in the pending-resolution account, and how long it has been there."""
    if not client.list("Account", fields=["name"], filters=[["name", "=", account]], limit=1):
        return Check(
            key=_PENDING_RESOLUTION_KEY,
            title=_PENDING_RESOLUTION_TITLE,
            outcome=Outcome.ERROR,
            summary=f"{account} is not on this site",
            detail=wrapped(
                "the chart tags this account pending-resolution; run `runningtab coa apply` so disputed charges "
                "have somewhere to land"
            ),
        )
    entries = read_suspense_entries(client, company, account)
    return check_pending_resolution(suspense_state(entries, as_of), account)


def report(
    balance: Check,
    uncoded: Check,
    suspense: Check,
    pending: Check,
    cursor: Check,
    closed_periods: Check,
    untagged: Check | None = None,
) -> list[Check]:
    """The seven sections, in the one order the report ever prints them.

    A books directory with a `vendors.toml` adds an eighth, `untagged`, right
    after `uncoded`; without one the section is absent, not "not available",
    so `--strict` does not count a feature the books never use.

    Assembled here rather than in the CLI so that "all seven, always, in this
    order" is a property of the report and not of one call site. Arithmetic
    first, then what the arithmetic cannot see, then whether a closed
    quarter is still closed.
    """
    return [
        balance,
        uncoded,
        *([untagged] if untagged is not None else []),
        suspense,
        pending,
        webhook_subscription_placeholder(),
        cursor,
        closed_periods,
    ]


def render(checks: Sequence[Check]) -> list[str]:
    """The report as lines. Human-readable first; the exit code is the contract."""
    width = max(len(check.title) for check in checks)
    lines = []
    for check in checks:
        lines.append(f"{check.title.ljust(width)}  {check.outcome.value.upper():<5}  {check.summary}")
        lines.extend(check.detail)
    counts = {outcome: sum(1 for c in checks if c.outcome is outcome) for outcome in Outcome}
    lines.append("")
    lines.append(
        f"{counts[Outcome.PASS]} passed, {counts[Outcome.FAIL]} failed, "
        f"{counts[Outcome.ERROR]} could not run, {counts[Outcome.SKIP]} not available"
    )
    return lines
