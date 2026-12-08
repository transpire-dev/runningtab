"""One Supplier per vendor in `vendors.toml`: plan what is missing, then make it.

Every vendor in the file exists as a Supplier on the site, and nothing else
makes one. A Supplier matches a vendor by its `supplier_name` alone, compared
as the file compares names (case and runs of whitespace ignored); there is no
nearer-match. A Supplier a person made is never renamed, disabled or deleted:
one the file does not name is listed and left, and a vendor whose Supplier is
disabled or doubled is a refusal for a person to settle in the desk.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from typing import Any

from runningtab.dimension import SUPPLIER
from runningtab.mercury.posting import PAGE_ORDER, Ledger
from runningtab.vendors import Vendors, _normalise


def read_suppliers(ledger: Ledger) -> list[dict[str, Any]]:
    """Every Supplier on the site, paged so a short read cannot look like a missing Supplier."""
    return list(
        ledger.iter_all(SUPPLIER, fields=["name", "supplier_name", "disabled"], order_by=PAGE_ORDER),
    )


@dataclasses.dataclass(frozen=True)
class SupplierPlan:
    """What the site lacks, what it has, what it has that the file does not name, and what blocks applying."""

    creates: tuple[str, ...]
    # Vendor -> the Supplier document's `name`, which is not its `supplier_name` when the site names by series.
    present: Mapping[str, str]
    extras: tuple[str, ...]
    refusals: tuple[str, ...]

    @property
    def is_empty(self) -> bool:
        return not self.creates

    @property
    def is_applyable(self) -> bool:
        return not self.refusals


def plan_suppliers(vendors: Vendors, rows: list[dict[str, Any]]) -> SupplierPlan:
    by_name: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_name.setdefault(_normalise(str(row.get("supplier_name") or "")), []).append(row)
    creates: list[str] = []
    present: dict[str, str] = {}
    refusals: list[str] = []
    for vendor in vendors.names:
        matches = by_name.get(_normalise(vendor), [])
        if not matches:
            creates.append(vendor)
        elif len(matches) > 1:
            names = " and ".join(str(row["name"]) for row in matches)
            refusals.append(f"{vendor}: {len(matches)} Suppliers carry that name ({names}); keep one in the desk")
        elif matches[0].get("disabled"):
            refusals.append(f"{vendor}: its Supplier {matches[0]['name']} is disabled; enable it in the desk")
        else:
            present[vendor] = str(matches[0]["name"])
    wanted = {_normalise(vendor) for vendor in vendors.names}
    extras = tuple(
        str(row.get("supplier_name") or row["name"])
        for row in rows
        if _normalise(str(row.get("supplier_name") or "")) not in wanted
    )
    return SupplierPlan(tuple(creates), present, extras, tuple(refusals))


def apply_suppliers(
    ledger: Ledger,
    plan: SupplierPlan,
    *,
    on_created: Callable[[str, str], None] | None = None,
) -> list[tuple[str, str]]:
    """Create each Supplier the plan lacks, in order; returns (vendor, document name) for each.

    `on_created` is called right after each insert, so a caller can report a
    Supplier that exists even when a later insert is refused and the list is
    never returned. The vendor that failed is `plan.creates[number reported]`.
    """
    created: list[tuple[str, str]] = []
    for vendor in plan.creates:
        document = ledger.insert(SUPPLIER, {"supplier_name": vendor, "supplier_type": "Company"})
        name = str(document.get("name", "")) if isinstance(document, dict) else ""
        created.append((vendor, name))
        if on_created is not None:
            on_created(vendor, name)
    return created
