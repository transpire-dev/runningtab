"""The Vendor accounting dimension: a site setting that links ledger lines to a Supplier.

An administrator creates it once. ERPNext then adds the dimension's field to
other document types in a background job, so the field appears some time after
the insert returns.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable

from runningtab.mercury.posting import Ledger

SUPPLIER = "Supplier"
DIMENSION_LABEL = "Vendor"
# Not `supplier`: purchase documents already carry a field of that name.
DIMENSION_FIELD = "vendor"
DIMENSION_DOCTYPES = ("Journal Entry Account", "GL Entry")

_ACCOUNTING_DIMENSION = "Accounting Dimension"
_ACCOUNTS_SETTINGS = "Accounts Settings"
_CUSTOM_FIELD = "Custom Field"
_JOURNAL_ENTRY = "Journal Entry"
_JOURNAL_ENTRY_ACCOUNT = "Journal Entry Account"


class DimensionError(RuntimeError):
    """The dimension cannot be installed or verified; the message says what to do."""


@dataclasses.dataclass(frozen=True)
class DimensionReport:
    created: bool
    fieldname: str
    # Whether a submitted Journal Entry's vendor can be changed by repost.
    editable_after_submit: bool


def _supplier_dimensions(ledger: Ledger) -> list[dict]:
    return ledger.list(
        _ACCOUNTING_DIMENSION,
        fields=["name", "fieldname", "disabled"],
        filters=[["document_type", "=", SUPPLIER]],
    )


def vendor_dimension_field(ledger: Ledger) -> str | None:
    """The fieldname of the enabled Supplier dimension on this site, or None."""
    for row in _supplier_dimensions(ledger):
        if not row.get("disabled"):
            return str(row["fieldname"])
    return None


def _dimension_fields(ledger: Ledger, fieldname: str) -> dict[str, dict]:
    found: dict[str, dict] = {}
    for doctype in DIMENSION_DOCTYPES:
        rows = ledger.list(
            _CUSTOM_FIELD,
            fields=["name", "dt", "fieldname", "allow_on_submit"],
            filters=[["dt", "=", doctype], ["fieldname", "=", fieldname]],
            limit=1,
        )
        if rows:
            found[doctype] = rows[0]
    return found


def install_vendor_dimension(
    admin: Ledger,
    *,
    timeout_s: float = 300.0,
    poll_s: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> DimensionReport:
    """Create the Supplier dimension if absent, then wait for its fields to exist.

    Journal Entry must already be in Accounts Settings' repost Allowed DocTypes:
    ERPNext decides once, when the dimension is created, whether its field can
    change on a submitted entry.
    """
    settings = admin.get(_ACCOUNTS_SETTINGS, _ACCOUNTS_SETTINGS)
    if not any(row.get("document_type") == _JOURNAL_ENTRY for row in settings.get("repost_allowed_types") or []):
        raise DimensionError(
            "add Journal Entry to Accounts Settings' repost Allowed DocTypes first: "
            "ERPNext decides once, when the dimension is created, whether its field can change on a submitted entry"
        )

    existing = _supplier_dimensions(admin)
    created = not existing
    if existing:
        if all(row.get("disabled") for row in existing):
            raise DimensionError(f"the {SUPPLIER} accounting dimension exists but is disabled; enable it in the desk")
        fieldname = next(str(row["fieldname"]) for row in existing if not row.get("disabled"))
    else:
        fieldname = DIMENSION_FIELD
        admin.insert(
            _ACCOUNTING_DIMENSION,
            {"document_type": SUPPLIER, "label": DIMENSION_LABEL, "fieldname": fieldname},
        )

    deadline = clock() + timeout_s
    while True:
        fields = _dimension_fields(admin, fieldname)
        missing = [doctype for doctype in DIMENSION_DOCTYPES if doctype not in fields]
        if not missing:
            break
        if clock() >= deadline:
            raise DimensionError(
                f"the {fieldname} field is still missing on {', '.join(missing)} after {timeout_s:.0f}s; "
                "ERPNext creates it in a background job, so check the site's scheduler and run this again"
            )
        sleep(poll_s)

    return DimensionReport(
        created=created,
        fieldname=fieldname,
        editable_after_submit=fields[_JOURNAL_ENTRY_ACCOUNT].get("allow_on_submit") == 1,
    )
