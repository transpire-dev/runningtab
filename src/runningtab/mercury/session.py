"""Assembling a `PostingContext` from a live site, the chart, and the mapping.

Kept out of `runningtab.cli` so the wiring is testable without a terminal, and out of
`posting.py` so that module stays pure enough to exercise against captured
payloads alone.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable
from typing import Any

from icedcoffee_sync.erpnext.accounts import read_chart
from icedcoffee_sync.frappe.client import Client
from icedcoffee_sync.frappe.errors import DoesNotExistError, PermissionError_

from runningtab.chart import ChartEntry, pending_resolution_account
from runningtab.coa import sole_company
from runningtab.dimension import DimensionError, missing_dimension_doctypes, vendor_dimension_field
from runningtab.mercury.client import MercuryClient
from runningtab.mercury.mapping import Mapping, MappingError, validate_against_chart
from runningtab.mercury.posting import PAGE_ORDER, PostingContext
from runningtab.mercury.vouchers import Chart
from runningtab.period.lock import read_visible_lock
from runningtab.site import Profile, Target
from runningtab.suppliers import SupplierPlan, plan_suppliers, read_suppliers
from runningtab.vendors import Party, Vendors, VendorSite


def posting_context(
    ledger: Client,
    *,
    mapping: Mapping,
    chart: list[ChartEntry],
    bot_user: str,
    mercury: MercuryClient | None = None,
    company: str | None = None,
    vendors: Vendors | None = None,
    target: Target | None = None,
) -> PostingContext:
    """Everything a Bank Transaction needs that is not on the transaction.

    Account document names come from the **live site**, not from rendering the
    chart: an account's document name derives from its number and title, so a
    site whose chart has not been applied yet would otherwise produce links that
    look right and resolve to nothing.

    Books Closed Through is read here too, alongside Company -- the one read
    this module already makes -- so the voucher pass can leave a closed
    quarter's rows to a person. A bot that cannot see the permlevel-1 lock
    fields (never re-provisioned with its Company read grant, or a provision
    that installed the fence and then failed) is refused by name, before
    anything is posted: Frappe deletes the fields rather than returning them
    empty, so reading on would treat a closed quarter as open. Nothing else
    would catch that. ERPNext checks the frozen date only when GL entries
    are made, on submit, and the ingest saves its vouchers as drafts.

    The chart arrives with its tags, not as bare accounts: the voucher pass
    finds the account holding disputed charges by its `pending-resolution`
    tag, and a context built without it would offer that account in the bank
    and then never draft a voucher for it.

    `target` only names the site in the `access provision` command a vendor
    problem line gives; see `read_vendor_site`.
    """
    accounts = [entry.account for entry in chart]
    unknown = validate_against_chart(mapping, {a.number for a in accounts})
    if unknown:
        raise MappingError(f"mercury.toml names accounts the chart does not have: {', '.join(unknown)}")
    company = company or sole_company(ledger)
    # First, so a bot that cannot see the lock is refused before any other read.
    lock = read_visible_lock(ledger, company, Profile.BOT)
    account_names = {a.number: a.document_name for a in read_chart(ledger, company) if a.number}
    mercury_names = {a.id: a.name for a in mercury.accounts()} if mercury is not None else {}
    vendor_site = None
    if vendors is not None:
        if mercury is None:
            raise ValueError("vendors need the Mercury accounts, so a movement between them never names a vendor")
        # The credit accounts too: `/accounts` omits them, and a card autopay
        # moves money between checking and one of them.
        own = [*mercury_names, *(credit.id for credit in mercury.credit_accounts())]
        vendor_site = read_vendor_site(ledger, vendors, own_account_ids=own, target=target)
    pending = pending_resolution_account(chart)
    return PostingContext(
        company=company,
        account_names=account_names,
        mapping=mapping,
        bot_user=bot_user,
        chart=Chart.load(accounts, pending_resolution=pending.number if pending is not None else None),
        mercury_account_names=mercury_names,
        lock=lock,
        vendor_site=vendor_site,
    )


_NOT_ON_SITE = "{what} does not exist on the site; correct its name in `vendors.toml` or install the doctype"
# The policy grants read on this party type and no other; see `runningtab.access`.
_GRANTED_PARTY_TYPE = "Shareholder"

# Only the site's refusals and absences are problem lines. A transport error
# (connection, timeout) is left to propagate: a sync that cannot reach the site
# should stop, not report each read as missing setup.


@dataclasses.dataclass(frozen=True)
class _Reader:
    """Which credential reads the vendor side, so a refusal names the command that grants the read."""

    target: Target | None
    profile: Profile

    def refused(self, doctype: str) -> str:
        """The problem line for a read of `doctype` the site refused this credential."""
        reader = self.profile is Profile.READER
        flags = f" --target {self.target.value}" if self.target is not None else ""
        flags += " --profile reader" if reader else ""
        who = "reader" if reader else "books bot"
        return f"the {who} may not read {doctype}; run `runningtab access provision{flags}`"

    def refused_party_type(self, party_type: str) -> str:
        """A refused `[[person]]` party type: provisioning fixes only the one type the policy grants."""
        if party_type == _GRANTED_PARTY_TYPE:
            return self.refused(party_type)
        who = "reader" if self.profile is Profile.READER else "books bot"
        return (
            f"the {who} may not read {party_type}: its role is granted read on {_GRANTED_PARTY_TYPE} only, "
            f"so a `[[person]]` party of type {party_type} needs a read grant added to runningtab's access policy"
        )


def _read_or_problem[**P](
    read: Callable[P, Any], refused: str, what: str, problems: list[str], *args: P.args, **kwargs: P.kwargs
) -> Any | None:
    """The result of `read(*args, **kwargs)`, or None with a problem line when the site refuses it or lacks `what`."""
    try:
        return read(*args, **kwargs)
    except PermissionError_:
        problems.append(refused)
    except DoesNotExistError:
        problems.append(_NOT_ON_SITE.format(what=what))
    return None


def _read_dimension_field(ledger: Client, problems: list[str], reader: _Reader) -> str | None:
    """The vendor dimension's fieldname when it is enabled and its fields exist on every doctype, else None.

    The site's API silently drops a field its doctype lacks, so an enabled
    dimension row alone does not mean a vendor can be written. A refusal names
    the doctype refused and is told apart from a dimension that is not
    installed: provisioning fixes the one, an administrator's install the other.
    """
    install = "`runningtab vendors install-dimension` as an administrator"
    doctype = "Accounting Dimension"
    try:
        field = vendor_dimension_field(ledger)
        doctype = "Custom Field"
        missing = missing_dimension_doctypes(ledger, field) if field is not None else []
    except DimensionError as error:
        problems.append(f"{error}; drafts carry no vendor")
        return None
    except PermissionError_:
        problems.append(f"{reader.refused(doctype)}; drafts carry no vendor")
        return None
    except DoesNotExistError:
        problems.append(_NOT_ON_SITE.format(what=f"the {doctype} doctype") + "; drafts carry no vendor")
        return None
    if field is None:
        problems.append(f"no enabled Supplier accounting dimension, so drafts carry no vendor; run {install}")
        return None
    if missing:
        problems.append(
            f"the vendor dimension's {field!r} field is missing on {', '.join(missing)}, so drafts carry no "
            f"vendor; the setup is incomplete, re-run {install}"
        )
        return None
    return field


def _list_names(ledger: Client, doctype: str) -> list[dict[str, Any]]:
    return list(ledger.iter_all(doctype, fields=["name"], order_by=PAGE_ORDER))


def _read_people(ledger: Client, vendors: Vendors, problems: list[str], reader: _Reader) -> frozenset[Party]:
    """The `[[person]]` parties whose records exist on the site, with a problem line for each that does not."""
    wanted = sorted(set(vendors.people.values()), key=lambda party: (party.party_type, party.party))
    present: set[Party] = set()
    for party_type in sorted({party.party_type for party in wanted}):
        rows = _read_or_problem(
            _list_names,
            reader.refused_party_type(party_type),
            f"the {party_type} doctype",
            problems,
            ledger,
            party_type,
        )
        if rows is None:
            continue
        names = {str(row["name"]) for row in rows}
        for party in wanted:
            if party.party_type != party_type:
                continue
            if party.party in names:
                present.add(party)
            else:
                problems.append(f"{party_type} {party.party} is not on the site; a person creates it in the desk")
    return frozenset(present)


def read_vendor_site(
    ledger: Client,
    vendors: Vendors,
    *,
    own_account_ids: Iterable[str],
    target: Target | None = None,
    profile: Profile = Profile.BOT,
) -> VendorSite:
    """Everything the vendor logic needs from the site, read once so no later step asks again.

    Missing setup is a problem line, never an error: posting carries on and
    leaves the vendor blank where it cannot be established. `own_account_ids`
    are the books' Mercury accounts, every one, credit accounts included: a
    movement between them never names a vendor. `target` and `profile` say
    which credential is reading, so a refused read names the
    `access provision` command that grants it.
    """
    reader = _Reader(target, profile)
    problems: list[str] = []
    rows = _read_or_problem(
        lambda: read_suppliers(ledger), reader.refused("Supplier"), "the Supplier doctype", problems
    )
    plan = plan_suppliers(vendors, rows) if rows is not None else SupplierPlan((), {}, (), ())
    problems.extend(f"{vendor} has no Supplier on the site; run `runningtab vendors apply`" for vendor in plan.creates)
    problems.extend(plan.refusals)
    dimension_field = _read_dimension_field(ledger, problems, reader)
    people = _read_people(ledger, vendors, problems, reader)
    return VendorSite(
        vendors=vendors,
        suppliers=dict(plan.present),
        dimension_field=dimension_field,
        people_present=people,
        problems=tuple(problems),
        own_account_ids=frozenset(own_account_ids),
    )
