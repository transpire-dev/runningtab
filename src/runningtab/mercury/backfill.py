"""Giving the bank lines already in the ledger the party they were never given.

A bank line posted before `vendors.toml` existed has no party. This plans
which of them would get one and applies exactly that plan, so a person sees each
line and the party it would receive before anything is written.

A party a person set is theirs: a line that already names another party is
listed and left, never overwritten. Only a blank party is filled, and the write
is compare-and-set against the `modified` the plan read (`posting.as_read`), so
a person's edit made between planning and applying wins.
"""

from __future__ import annotations

import dataclasses
import enum
from collections.abc import Iterable

from icedcoffee_sync.frappe.errors import FrappeError, PermissionError_, RateLimitError, TimestampMismatchError

from runningtab.mercury.classify import classify, is_internal_transfer
from runningtab.mercury.models import Transaction
from runningtab.mercury.posting import BANK_TRANSACTION, Ledger, LedgerRows, as_read, plain_message
from runningtab.vendors import Party, VendorSite

_DRAFT, _CANCELLED = 0, 2


class PartyAction(enum.StrEnum):
    """What the backfill does, or why it leaves a line, as a report reads it."""

    SET = "set"
    SAME = "already set"
    OTHER = "left: it already names another party"
    CANCELLED = "left: cancelled"
    DRAFT = "left: not submitted"
    DUPLICATE = "left: more than one bank line"


@dataclasses.dataclass(frozen=True)
class PartyChange:
    """One bank line, the party it would get, and what the backfill does about it.

    `modified` is the row's timestamp as the plan read it, the guard the write
    is made against.
    """

    transaction_id: str
    bank_transaction: str
    wanted: Party
    current: Party | None
    action: PartyAction
    modified: str | None


def _current_party(row: dict) -> Party | None:
    party_type, party = row.get("party_type"), row.get("party")
    if not party_type and not party:
        return None
    return Party(str(party_type or ""), str(party or ""))


def _action(row: dict, current: Party | None, wanted: Party) -> PartyAction:
    docstatus = int(row.get("docstatus") or 0)
    if docstatus == _CANCELLED:
        return PartyAction.CANCELLED
    # A draft is a row a person imported by hand; the sync's own lines are submitted.
    if docstatus == _DRAFT:
        return PartyAction.DRAFT
    if current is None:
        return PartyAction.SET
    return PartyAction.SAME if current == wanted else PartyAction.OTHER


def plan_bank_parties(
    transactions: Iterable[Transaction],
    posted: LedgerRows,
    site: VendorSite,
    *,
    own_account_ids: Iterable[str],
) -> list[PartyChange]:
    """Each posted bank line that has a party to get, in the order of `transactions`.

    A transaction with two Bank Transactions is listed once as a duplicate.
    A transaction with no Bank Transaction, one that is not posted as a bank
    line, an internal transfer, or one whose party the site cannot name is not
    listed: there is nothing to say about it.
    """
    own = tuple(own_account_ids)
    changes: list[PartyChange] = []
    for transaction in transactions:
        if not classify(transaction).posts or is_internal_transfer(transaction, own):
            continue
        rows = posted.of(transaction.id)
        wanted = site.party_for(transaction)
        if not rows or wanted is None:
            continue
        if len(rows) > 1:
            # Posting counts a cancelled row too (the id is unique on Bank
            # Transaction), so any second row is a duplicate a person resolves.
            changes.append(
                PartyChange(
                    transaction_id=transaction.id,
                    bank_transaction=", ".join(sorted(str(r["name"]) for r in rows)),
                    wanted=wanted,
                    current=None,
                    action=PartyAction.DUPLICATE,
                    modified=None,
                )
            )
            continue
        (row,) = rows
        current = _current_party(row)
        changes.append(
            PartyChange(
                transaction_id=transaction.id,
                bank_transaction=str(row["name"]),
                wanted=wanted,
                current=current,
                action=_action(row, current, wanted),
                modified=row.get("modified"),
            )
        )
    return changes


def apply_bank_parties(ledger: Ledger, changes: Iterable[PartyChange]) -> list[tuple[PartyChange, str]]:
    """Write the planned `SET` changes, and report each change with what became of it.

    Only the two party fields are written, guarded by the `modified` the plan
    read. A refusal of one line is that line's result and the rest go on; a
    site that is throttling or has revoked the credential ends the run, since
    every remaining line would be told the same thing.
    """
    results: list[tuple[PartyChange, str]] = []
    for change in changes:
        if change.action is not PartyAction.SET:
            results.append((change, str(change.action)))
            continue
        body = {
            "party_type": change.wanted.party_type,
            "party": change.wanted.party,
            **as_read({"modified": change.modified}),
        }
        try:
            ledger.update(BANK_TRANSACTION, change.bank_transaction, body)
        except RateLimitError, PermissionError_:
            raise
        except TimestampMismatchError:
            results.append((change, "changed since it was read; left"))
        except FrappeError as exc:
            results.append((change, plain_message(str(exc))))
        else:
            results.append((change, "set"))
    return results
