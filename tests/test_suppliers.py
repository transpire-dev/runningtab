"""Planning and applying one Supplier per vendor in `vendors.toml`."""

from __future__ import annotations

import json

import httpx2
import pytest
from icedcoffee_sync.frappe.client import Client, SiteConfig
from icedcoffee_sync.frappe.errors import FrappeError

from runningtab.suppliers import SupplierPlan, apply_suppliers, plan_suppliers, read_suppliers
from tests.conftest import example_vendors
from tests.test_mercury_posting import _Site


def _supplier(site: _Site, name: str, supplier_name: str, *, disabled: int = 0) -> None:
    site.documents[("Supplier", name)] = {"supplier_name": supplier_name, "disabled": disabled}


def _client(site: _Site) -> Client:
    config = SiteConfig(url="https://x.test", api_key="k", api_secret="s")  # noqa: S106
    return Client(config, transport=httpx2.MockTransport(site.handler))


def _posts(site: _Site) -> list[dict]:
    return [json.loads(r.content) for r in site.requests if r.method == "POST"]


def _plan(site: _Site) -> SupplierPlan:
    with _client(site) as client:
        return plan_suppliers(example_vendors(), read_suppliers(client))


def test_each_vendor_without_a_supplier_is_created() -> None:
    site = _Site()
    _supplier(site, "Microsoft", "Microsoft")
    plan = _plan(site)
    assert plan.creates == ("JetBrains",)
    assert plan.present == {"Microsoft": "Microsoft"}
    assert not plan.is_empty
    assert plan.is_applyable
    with _client(site) as client:
        created = apply_suppliers(client, plan)
    assert _posts(site) == [{"supplier_name": "JetBrains", "supplier_type": "Company"}]
    assert [vendor for vendor, _name in created] == ["JetBrains"]
    assert ("Supplier", created[0][1]) in site.documents


def test_a_site_with_every_supplier_has_an_empty_plan() -> None:
    site = _Site()
    _supplier(site, "Microsoft", "Microsoft")
    _supplier(site, "JetBrains", "JetBrains")
    plan = _plan(site)
    assert plan.is_empty
    assert plan.creates == ()


def test_a_supplier_named_by_series_is_matched_by_its_supplier_name() -> None:
    site = _Site()
    _supplier(site, "SUP-2026-00001", "Microsoft")
    plan = _plan(site)
    assert plan.present["Microsoft"] == "SUP-2026-00001"
    assert "Microsoft" not in plan.creates


def test_a_supplier_matches_its_vendor_by_exact_name_only() -> None:
    site = _Site()
    _supplier(site, "Microsoft Corp", "Microsoft Corp")
    _supplier(site, "Jet Brains", "Jet Brains")
    plan = _plan(site)
    assert plan.creates == ("Microsoft", "JetBrains")
    assert plan.present == {}
    assert plan.extras == ("Microsoft Corp", "Jet Brains")


def test_a_supplier_whose_case_and_spacing_differ_is_the_same_vendor() -> None:
    site = _Site()
    _supplier(site, "SUP-1", "  microsoft ")
    assert _plan(site).present == {"Microsoft": "SUP-1"}


def test_suppliers_not_in_the_file_are_listed_and_left() -> None:
    site = _Site()
    _supplier(site, "Microsoft", "Microsoft")
    _supplier(site, "Acme", "Acme")
    plan = _plan(site)
    assert plan.extras == ("Acme",)
    with _client(site) as client:
        apply_suppliers(client, plan)
    assert site.documents[("Supplier", "Acme")] == {"supplier_name": "Acme", "disabled": 0}
    assert [r.method for r in site.requests if r.method in {"PUT", "DELETE"}] == []


def test_a_disabled_supplier_is_refused_and_not_created_again() -> None:
    site = _Site()
    _supplier(site, "Microsoft", "Microsoft", disabled=1)
    plan = _plan(site)
    assert not plan.is_applyable
    assert len(plan.refusals) == 1
    assert "Microsoft" in plan.refusals[0]
    assert "Microsoft" not in plan.creates


def test_two_suppliers_sharing_a_vendors_name_are_refused() -> None:
    site = _Site()
    _supplier(site, "SUP-1", "JetBrains")
    _supplier(site, "SUP-2", "jetbrains")
    plan = _plan(site)
    assert not plan.is_applyable
    assert len(plan.refusals) == 1
    assert "JetBrains" in plan.refusals[0]
    assert "JetBrains" not in plan.present


def test_each_supplier_is_reported_as_it_is_made_even_when_a_later_one_is_refused() -> None:
    site = _Site()
    plan = _plan(site)
    assert plan.creates == ("Microsoft", "JetBrains")
    posts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal posts
        if request.method == "POST":
            posts += 1
            if posts == 2:
                return httpx2.Response(409, json={"errors": [{"type": "DuplicateEntryError", "message": "exists"}]})
        return site.handler(request)

    config = SiteConfig(url="https://x.test", api_key="k", api_secret="s")  # noqa: S106
    reported: list[str] = []
    with Client(config, transport=httpx2.MockTransport(handler)) as client, pytest.raises(FrappeError):
        apply_suppliers(client, plan, on_created=lambda vendor, _name: reported.append(vendor))
    assert reported == ["Microsoft"]
