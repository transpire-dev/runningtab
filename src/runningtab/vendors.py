"""`vendors.toml`: which vendor each payment was to, and which person a reimbursement repaid.

A books directory may carry a `vendors.toml`. It is a vocabulary the ledger
posting reads, so it is read as strictly as `books.toml`: an unknown or missing
key is refused by the vendor or person it sits in, and so is anything listed twice, because a
counterparty id that resolved to two vendors would pick one of them silently.

Ids win. A vendor's name is a label; what resolves a row is its Mercury
counterparty id, and what resolves a reimbursement is the merchant its memo
names, compared with case and runs of whitespace ignored.

Two questions decide every vendor, and each has one answer here that every
caller uses -- drafts, bank-line parties, the unlisted report, health and the
backfill alike:

- `Vendors.vendor_for` (and `VendorSite.vendor_for`): which vendor a row
  carries, if any. A row whose counterparty id the file lists carries that
  vendor, whatever its kind or sign: a card charge, a refund, a wire or an
  ACH payment. A reimbursement paid out carries the vendor its memo's
  merchant is listed under. Nothing else does, and a movement between the
  books' own accounts never does.
- `expects_vendor`: whether a row is known to be vendor spend even when no
  vendor resolves, and so is reported until the file names it. Only a card
  row and a reimbursement paid out are; an unlisted wire may be capital, a
  transfer or payroll, so it is left blank and not reported.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import enum
import pathlib
import tomllib
from collections.abc import Iterable, Mapping
from typing import Any

from runningtab.mercury.classify import is_internal_transfer
from runningtab.mercury.models import Transaction

CARD_KIND = "creditCardTransaction"
REIMBURSEMENT_KIND = "expenseReimbursement"
MEMO_PREFIX = "Reimbursement for expense at "


class VendorsError(ValueError):
    """`vendors.toml` is not a vocabulary runningtab can read."""


def normalise(name: str) -> str:
    """Names are compared case-insensitively with runs of whitespace collapsed, as Mercury account names are."""
    return " ".join(name.split()).casefold()


def memo_merchant(memo: str | None) -> str | None:
    """The merchant a reimbursement memo names: the text after the prefix, or None when there is none."""
    if memo is None or not memo.startswith(MEMO_PREFIX):
        return None
    return memo[len(MEMO_PREFIX) :].strip() or None


@dataclasses.dataclass(frozen=True)
class Party:
    """An ERPNext party a person was created as by hand."""

    party_type: str
    party: str


@dataclasses.dataclass(frozen=True)
class Vendors:
    """The vocabulary: vendor names in file order, and what resolves to each."""

    names: tuple[str, ...]
    people: Mapping[str, Party]
    # Counterparty id -> vendor, and normalised memo merchant -> vendor.
    counterparties: Mapping[str, str]
    memos: Mapping[str, str]

    def vendor_for(self, transaction: Transaction, *, own_account_ids: Iterable[str]) -> str | None:
        """The vendor a row carries, or None: the one answer to that question; see the module docstring.

        A reimbursement resolves by its memo alone, and only when money went
        out: its counterparty is the person repaid, never the merchant, and
        money coming back is not a payment to anyone. Any other row resolves
        by its counterparty id, whatever its kind or sign. A movement between
        our own accounts never resolves, even if its id were listed.
        """
        if transaction.amount == 0 or is_internal_transfer(transaction, own_account_ids):
            return None
        if transaction.kind == REIMBURSEMENT_KIND:
            merchant = memo_merchant(transaction.external_memo)
            return self.vendor_for_memo(merchant) if merchant and transaction.amount < 0 else None
        if transaction.counterparty_id is None:
            return None
        return self.counterparties.get(transaction.counterparty_id)

    def person_for(self, transaction: Transaction) -> Party | None:
        """The person a reimbursement repaid, or None for any other row or an unlisted person."""
        if transaction.kind != REIMBURSEMENT_KIND or transaction.counterparty_id is None:
            return None
        return self.people.get(transaction.counterparty_id)

    def vendor_for_memo(self, name: str) -> str | None:
        """The vendor a reimbursement memo's merchant name belongs to."""
        return self.memos.get(normalise(name))

    def counterparty_ids_of(self, vendor: str) -> tuple[str, ...]:
        """The counterparty ids listed under a vendor."""
        return tuple(cid for cid, owner in self.counterparties.items() if owner == vendor)


_VENDOR_KEYS = ("name", "counterparty", "reimbursement")
# The key `counterparty` replaced; refused by name so a file written for it says what to change.
_RENAMED_KEYS = {"card": "counterparty"}
_PERSON_KEYS = ("counterparty", "party_type", "party")
# The old file shapes, each refused with what to write instead.
_OLD_SHAPES = {
    "vendors": "vendors are written as `[[vendor]]` tables with a `name`",
    "people": "people are written as `[[person]]` tables with a `counterparty`",
}


def _strings(value: Any, where: str, problems: list[str]) -> list[str]:
    if isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value):
        return value
    problems.append(f"{where}: must be a list of strings")
    return []


def _tables(data: dict[str, Any], key: str, problems: list[str]) -> list[Any]:
    """The `[[key]]` tables of the file; a `[key]` table or a plain value is refused."""
    value = data.get(key, [])
    if isinstance(value, list):
        return value
    problems.append(f"{key}: must be an array of `[[{key}]]` tables")
    return []


def _parse_people(tables: list[Any], problems: list[str]) -> dict[str, Party]:
    people: dict[str, Party] = {}
    for position, entry in enumerate(tables, start=1):
        counterparty = entry.get("counterparty") if isinstance(entry, dict) else None
        named = isinstance(counterparty, str) and counterparty.strip()
        where = f"person {counterparty!r}" if named else f"person {position}"
        if not isinstance(entry, dict):
            problems.append(f"{where}: must be a table")
            continue
        problems.extend(f"{where}: {key}: unknown key" for key in sorted(entry.keys() - set(_PERSON_KEYS)))
        values: dict[str, str] = {}
        for key in _PERSON_KEYS:
            value = entry.get(key)
            if key not in entry:
                problems.append(f"{where}: {key}: missing")
            elif not (isinstance(value, str) and value.strip()):
                problems.append(f"{where}: {key}: must be a string, not empty")
            else:
                values[key] = value
        if len(values) < len(_PERSON_KEYS):
            continue
        if values["counterparty"] in people:
            problems.append(f"{where}: counterparty id {values['counterparty']!r} is listed twice")
        else:
            people[values["counterparty"]] = Party(values["party_type"], values["party"])
    return people


def _twice(where: str, what: str, value: str, first: str, second: str) -> str:
    if first == second:
        return f"{where}: {what} {value!r} is listed twice"
    return f"{where}: {what} {value!r} is listed under both {first} and {second}"


def _unknown_keys(entry: dict[str, Any], where: str) -> list[str]:
    """A problem line per key a vendor table may not carry; a renamed key names its new name."""
    return [
        f"{where}: {key}: renamed; list these ids under `{_RENAMED_KEYS[key]}`"
        if key in _RENAMED_KEYS
        else f"{where}: {key}: unknown key"
        for key in sorted(entry.keys() - set(_VENDOR_KEYS))
    ]


def _parse_vendor_tables(
    tables: list[Any], problems: list[str]
) -> tuple[tuple[str, ...], dict[str, str], dict[str, str]]:
    """Vendor names in file order, counterparty id -> vendor, and normalised reimbursement name -> vendor."""
    names: list[str] = []
    # Normalised name -> (position, name as written) of the first vendor so called.
    seen_names: dict[str, tuple[int, str]] = {}
    counterparties: dict[str, str] = {}
    memos: dict[str, str] = {}
    for position, entry in enumerate(tables, start=1):
        if not isinstance(entry, dict):
            problems.append(f"vendor {position}: must be a table")
            continue
        raw_name = entry.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        where = f"vendor {name!r}" if name else f"vendor {position}"
        problems.extend(_unknown_keys(entry, where))
        if "name" not in entry:
            problems.append(f"{where}: name: missing")
        elif not name:
            problems.append(f"{where}: name: must be a string, not empty")
        elif normalise(name) in seen_names:
            first_position, first_name = seen_names[normalise(name)]
            problems.append(
                f"vendor {position}: name {raw_name!r} is the same vendor as vendor {first_position}, {first_name!r}"
            )
            continue
        else:
            seen_names[normalise(name)] = (position, name)
            names.append(name)
        for cid in _strings(entry.get("counterparty", []), f"{where}: counterparty", problems):
            if cid in counterparties:
                problems.append(_twice(where, "counterparty id", cid, counterparties[cid], name))
            else:
                counterparties[cid] = name
        for memo in _strings(entry.get("reimbursement", []), f"{where}: reimbursement", problems):
            key = normalise(memo)
            if key in memos:
                problems.append(_twice(where, "reimbursement name", memo, memos[key], name))
            else:
                memos[key] = name
    return tuple(names), counterparties, memos


def parse_vendors(text: str, *, source: str) -> Vendors:
    """Parse `vendors.toml` text; every problem found is named by vendor or person, one per line, under `source`."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise VendorsError(f"{source}: not valid TOML: {error}") from error
    problems: list[str] = []
    for key in sorted(data.keys() & _OLD_SHAPES.keys()):
        problems.append(f"{key}: {_OLD_SHAPES[key]}")
    problems.extend(f"{key}: unknown key" for key in sorted(data.keys() - {"vendor", "person"} - _OLD_SHAPES.keys()))
    people = _parse_people(_tables(data, "person", problems), problems)
    names, counterparties, memos = _parse_vendor_tables(_tables(data, "vendor", problems), problems)
    for cid in sorted(counterparties.keys() & people.keys()):
        problems.append(f"person {cid!r}: {cid!r} is both a vendor's counterparty id and a person")
    if problems:
        raise VendorsError("\n".join(f"{source}: {problem}" for problem in problems))
    return Vendors(names=names, people=people, counterparties=counterparties, memos=memos)


def load_vendors(path: pathlib.Path) -> Vendors | None:
    """The vocabulary at `path`, or None when the books directory has no `vendors.toml`."""
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise VendorsError(f"{path}: not valid UTF-8 ({exc.reason} at byte {exc.start})") from exc
    return parse_vendors(text, source=str(path))


@dataclasses.dataclass(frozen=True)
class VendorSite:
    """What the site holds that vendor logic asks about, read once per run.

    `suppliers` maps a vendor to its Supplier document's name; `dimension_field`
    is the vendor dimension's fieldname once it is enabled and present on every
    doctype that carries it, else None; `people_present` is the `[[person]]`
    parties whose records exist. `problems` is one line per gap, each naming its
    fix. A gap never fails a run: what it blocks is left blank.
    `own_account_ids` are the books' own Mercury accounts, so a movement
    between them never resolves to a vendor.
    """

    vendors: Vendors
    suppliers: Mapping[str, str]
    dimension_field: str | None
    people_present: frozenset[Party]
    problems: tuple[str, ...]
    own_account_ids: frozenset[str]

    def vendor_for(self, transaction: Transaction) -> str | None:
        """`Vendors.vendor_for` with this run's own accounts."""
        return self.vendors.vendor_for(transaction, own_account_ids=self.own_account_ids)

    def supplier_for(self, transaction: Transaction) -> str | None:
        """The Supplier document a row's vendor is, or None when the vendor or its Supplier is unknown."""
        vendor = self.vendor_for(transaction)
        return self.suppliers.get(vendor) if vendor is not None else None

    def party_for(self, transaction: Transaction) -> Party | None:
        """The party a row's bank line names.

        A reimbursement paid its person, never the merchant, so its party is
        that person when their record is on the site and otherwise None. That
        holds whatever its sign: the person is the counterparty Mercury names,
        not a vendor read from a memo, so a reimbursement paid back to us
        names the same person. Any other row's party is its vendor's Supplier.
        """
        if transaction.kind == REIMBURSEMENT_KIND:
            person = self.vendors.person_for(transaction)
            return person if person in self.people_present else None
        supplier = self.supplier_for(transaction)
        return Party("Supplier", supplier) if supplier is not None else None


class Gap(enum.StrEnum):
    """What a spend row names that `vendors.toml` does not."""

    CARD_NAME = "card name not listed"
    MEMO_NAME = "reimbursement name not listed"
    MEMO_UNREADABLE = "reimbursement memo names no merchant"
    PERSON = "no `[[person]]` table for this id"


@dataclasses.dataclass(frozen=True)
class Unlisted:
    """One name the file should list, with the rows that need it."""

    gap: Gap
    name: str
    counterparty_id: str | None
    transaction_ids: tuple[str, ...]
    oldest_days: int


def expects_vendor(transaction: Transaction, own_account_ids: Iterable[str]) -> bool:
    """Whether a row is known to need a vendor even when none resolves; see the module docstring.

    A card row of either sign counts: a refund from a vendor offsets its
    charge in that vendor's total. A reimbursement counts only when money
    went out. A movement between our own accounts never counts. A wire or
    ACH payment does not: it may be capital, a transfer or payroll, and it
    carries a vendor only once the file lists its counterparty.
    """
    if transaction.amount == 0 or is_internal_transfer(transaction, own_account_ids):
        return False
    if transaction.kind == CARD_KIND:
        return True
    return transaction.kind == REIMBURSEMENT_KIND and transaction.amount < 0


def unlisted(
    transactions: Iterable[Transaction],
    vendors: Vendors,
    now: dt.datetime,
    *,
    own_account_ids: Iterable[str],
) -> list[Unlisted]:
    """Spend `vendors` does not name, grouped by what to paste into the file, oldest first.

    What counts is `expects_vendor`: a card refund needs its vendor named
    just as the charge does, and an unlisted wire is not reported.

    A reimbursement can yield both a memo gap and a person gap: the file may
    know the merchant but not who was repaid, or the reverse.
    """
    own = set(own_account_ids)
    # (gap, normalised name, id) -> (name as first seen, row ids, oldest age)
    found: dict[tuple[Gap, str, str | None], tuple[str, list[str], int]] = {}

    def note(gap: Gap, name: str, counterparty_id: str | None, transaction: Transaction) -> None:
        age = (now - (transaction.posted_at or transaction.created_at)).days
        key = (gap, normalise(name), counterparty_id)
        first, ids, oldest = found.get(key, (name, [], age))
        found[key] = (first, [*ids, transaction.id], max(oldest, age))

    for transaction in transactions:
        if not transaction.is_postable or not expects_vendor(transaction, own):
            continue
        if transaction.kind == CARD_KIND:
            if vendors.vendor_for(transaction, own_account_ids=own) is None:
                label = transaction.counterparty_name or transaction.bank_description or "(unnamed)"
                note(Gap.CARD_NAME, label, transaction.counterparty_id, transaction)
            continue
        merchant = memo_merchant(transaction.external_memo)
        if merchant is None:
            note(Gap.MEMO_UNREADABLE, (transaction.external_memo or "").strip() or "(no memo)", None, transaction)
        elif vendors.vendor_for(transaction, own_account_ids=own) is None:
            note(Gap.MEMO_NAME, merchant, None, transaction)
        if vendors.person_for(transaction) is None:
            label = transaction.counterparty_name or transaction.counterparty_id or "(unnamed)"
            note(Gap.PERSON, label, transaction.counterparty_id, transaction)
    result = [
        Unlisted(gap, name, counterparty_id, tuple(ids), oldest)
        for (gap, _, counterparty_id), (name, ids, oldest) in found.items()
    ]
    return sorted(result, key=lambda item: -item.oldest_days)
