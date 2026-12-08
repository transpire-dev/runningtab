"""The Vendor accounting dimension: created once by an administrator, then verified."""

from __future__ import annotations

import json
from typing import Any

import pytest

from runningtab.dimension import (
    DIMENSION_DOCTYPES,
    DimensionError,
    DimensionIncompleteError,
    DimensionReport,
    install_vendor_dimension,
    vendor_dimension_field,
)
from tests.test_mercury_posting import _Site, ledger, site  # noqa: F401

REPOSTABLE = {"repost_allowed_types": [{"document_type": "Journal Entry"}]}
EXISTING_DIMENSION = {"document_type": "Supplier", "fieldname": "vendor", "disabled": 0}


def _allow_repost(fake: _Site) -> None:
    fake.documents[("Accounts Settings", "Accounts Settings")] = dict(REPOSTABLE)


def _add_dimension_fields(fake: _Site, *, allow_on_submit: int = 1) -> None:
    """What ERPNext's background job does some time after the dimension is inserted."""
    for doctype in DIMENSION_DOCTYPES:
        fake.documents[("Custom Field", f"{doctype}-vendor")] = {
            "dt": doctype,
            "fieldname": "vendor",
            "allow_on_submit": allow_on_submit if doctype == "Journal Entry Account" else 0,
        }


def _dimension_inserts(fake: _Site) -> list[dict[str, Any]]:
    return [
        json.loads(r.content)
        for r in fake.requests
        if r.method == "POST" and r.url.path.rsplit("/", 1)[-1].replace("%20", " ") == "Accounting Dimension"
    ]


def test_a_site_without_the_dimension_gets_one_named_vendor(site: _Site, ledger) -> None:  # noqa: F811
    _allow_repost(site)
    report = install_vendor_dimension(ledger, sleep=lambda _s: _add_dimension_fields(site))
    assert _dimension_inserts(site) == [{"document_type": "Supplier", "label": "Vendor", "fieldname": "vendor"}]
    assert report == DimensionReport(created=True, fieldname="vendor", editable_after_submit=True)


def test_an_existing_dimension_is_verified_not_recreated(site: _Site, ledger) -> None:  # noqa: F811
    _allow_repost(site)
    site.documents[("Accounting Dimension", "Supplier")] = dict(EXISTING_DIMENSION)
    _add_dimension_fields(site)
    report = install_vendor_dimension(ledger, sleep=lambda _s: pytest.fail("the fields already exist"))
    assert _dimension_inserts(site) == []
    assert report == DimensionReport(created=False, fieldname="vendor", editable_after_submit=True)


def test_a_journal_entry_field_not_editable_after_submit_is_reported(site: _Site, ledger) -> None:  # noqa: F811
    _allow_repost(site)
    site.documents[("Accounting Dimension", "Supplier")] = dict(EXISTING_DIMENSION)
    _add_dimension_fields(site, allow_on_submit=0)
    assert install_vendor_dimension(ledger).editable_after_submit is False


def test_a_disabled_dimension_is_an_error_not_a_second_one(site: _Site, ledger) -> None:  # noqa: F811
    _allow_repost(site)
    site.documents[("Accounting Dimension", "Supplier")] = {**EXISTING_DIMENSION, "disabled": 1}
    with pytest.raises(DimensionError, match="enable it in the desk"):
        install_vendor_dimension(ledger)
    assert _dimension_inserts(site) == []


def test_without_journal_entry_in_repost_types_nothing_is_created(site: _Site, ledger) -> None:  # noqa: F811
    site.documents[("Accounts Settings", "Accounts Settings")] = {
        "repost_allowed_types": [{"document_type": "Sales Invoice"}]
    }
    with pytest.raises(DimensionError, match="repost"):
        install_vendor_dimension(ledger)
    assert _dimension_inserts(site) == []


def test_fields_that_never_appear_are_an_error_naming_them(site: _Site, ledger) -> None:  # noqa: F811
    _allow_repost(site)
    now = [0.0]

    def clock() -> float:
        now[0] += 100.0
        return now[0]

    with pytest.raises(DimensionError) as exc:
        install_vendor_dimension(ledger, sleep=lambda _s: None, clock=clock)
    assert "GL Entry" in str(exc.value)
    assert "Journal Entry Account" in str(exc.value)
    assert "background job" in str(exc.value)


def test_vendor_dimension_field_reads_the_sites_fieldname(site: _Site, ledger) -> None:  # noqa: F811
    assert vendor_dimension_field(ledger) is None
    site.documents[("Accounting Dimension", "Supplier")] = {**EXISTING_DIMENSION, "fieldname": "vendor_x"}
    assert vendor_dimension_field(ledger) == "vendor_x"
    site.documents[("Accounting Dimension", "Supplier")]["disabled"] = 1
    assert vendor_dimension_field(ledger) is None


def test_two_enabled_supplier_dimensions_are_refused_by_both_entry_points(site: _Site, ledger) -> None:  # noqa: F811
    _allow_repost(site)
    site.documents[("Accounting Dimension", "Supplier")] = dict(EXISTING_DIMENSION)
    site.documents[("Accounting Dimension", "Supplier 2")] = {**EXISTING_DIMENSION, "fieldname": "payee"}
    with pytest.raises(DimensionError, match="'vendor' and 'payee'"):
        vendor_dimension_field(ledger)
    with pytest.raises(DimensionError, match="'vendor' and 'payee'"):
        install_vendor_dimension(ledger)
    assert _dimension_inserts(site) == []


def test_a_timeout_after_creating_says_the_dimension_exists(site: _Site, ledger) -> None:  # noqa: F811
    _allow_repost(site)
    now = [0.0]

    def clock() -> float:
        now[0] += 100.0
        return now[0]

    with pytest.raises(DimensionIncompleteError, match="was created"):
        install_vendor_dimension(ledger, sleep=lambda _s: None, clock=clock)
    assert len(_dimension_inserts(site)) == 1
