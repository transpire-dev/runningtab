"""Planning and applying the party on bank lines already in the ledger."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import httpx2
import pytest
from icedcoffee_sync.frappe.client import Client, SiteConfig
from icedcoffee_sync.frappe.errors import PermissionError_

from runningtab.mercury.backfill import PartyAction, PartyChange, apply_bank_parties, plan_bank_parties
from runningtab.mercury.posting import TRANSACTION_ID_FIELD, bank_transaction_rows
from runningtab.vendors import Party, VendorSite
from tests.conftest import all_transactions, by_id, example_vendors
from tests.test_mercury_posting import _Site
from tests.test_mercury_vouchers import OWN_ACCOUNTS

SITE = SiteConfig(url="https://example.test", api_key="KEY", api_secret="SECRET", may_submit=True)  # noqa: S106
CARD_CHARGE = "txn_card_saas"
MICROSOFT = Party("Supplier", "Microsoft")
PERSON = Party("Shareholder", "SH-0001")
STAMP = "2026-01-01 00:00:00.000000"


class _SiteRefusingOneWrite(_Site):
    """The stand-in ERPNext, refusing every write to one document in Frappe's own error envelope."""

    def __init__(self, refused: str) -> None:
        super().__init__()
        self.refused = refused

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "PUT" and request.url.path.split("/")[-1] == self.refused:
            self.requests.append(request)
            message = "Not allowed to change <strong>party</strong>"
            return httpx2.Response(417, json={"errors": [{"type": "ValidationError", "message": message}]})
        return super().handler(request)


@pytest.fixture
def site() -> _Site:
    return _Site()


@pytest.fixture
def ledger(site: _Site):
    with Client(SITE, transport=httpx2.MockTransport(site.handler)) as client:
        yield client


def vendor_site(*, people: frozenset[Party] = frozenset()) -> VendorSite:
    return VendorSite(
        vendors=example_vendors(),
        suppliers={"Microsoft": "Microsoft", "JetBrains": "JetBrains"},
        dimension_field=None,
        people_present=people,
        problems=(),
        own_account_ids=frozenset(OWN_ACCOUNTS),
    )


def post_line(site: _Site, transaction_id: str, **fields: Any) -> str:
    """A Bank Transaction as the ingest leaves it: submitted, carrying its Mercury id."""
    name = f"BT-{transaction_id}"
    site.documents[("Bank Transaction", name)] = {
        TRANSACTION_ID_FIELD: transaction_id,
        "docstatus": 1,
        "modified": STAMP,
        **fields,
    }
    return name


def plan_for(ledger, transactions, own_account_ids, **site_args) -> list[PartyChange]:
    return plan_bank_parties(
        transactions, bank_transaction_rows(ledger), vendor_site(**site_args), own_account_ids=own_account_ids
    )


def puts(site: _Site) -> list[dict[str, Any]]:
    return [json.loads(r.content) for r in site.requests if r.method == "PUT"]


def test_a_blank_party_is_planned_with_the_value_it_will_get(ledger, site, own_account_ids) -> None:
    name = post_line(site, CARD_CHARGE, party_type=None, party=None)
    assert plan_for(ledger, all_transactions(), own_account_ids) == [
        PartyChange(
            transaction_id=CARD_CHARGE,
            bank_transaction=name,
            wanted=MICROSOFT,
            current=None,
            action=PartyAction.SET,
            modified=STAMP,
        )
    ]


def test_a_party_a_person_set_is_left_and_listed(ledger, site, own_account_ids) -> None:
    name = post_line(site, CARD_CHARGE, party_type="Customer", party="Acme")
    (change,) = plan_for(ledger, all_transactions(), own_account_ids)
    assert (change.action, change.current, change.wanted) == (PartyAction.OTHER, Party("Customer", "Acme"), MICROSOFT)
    apply_bank_parties(ledger, [change])
    assert puts(site) == []
    assert site.documents[("Bank Transaction", name)]["party"] == "Acme"


def test_the_same_party_is_already_set(ledger, site, own_account_ids) -> None:
    post_line(site, CARD_CHARGE, party_type="Supplier", party="Microsoft")
    (change,) = plan_for(ledger, all_transactions(), own_account_ids)
    assert change.action is PartyAction.SAME
    apply_bank_parties(ledger, [change])
    assert puts(site) == []


def test_a_cancelled_row_is_left(ledger, site, own_account_ids) -> None:
    post_line(site, CARD_CHARGE, docstatus=2, party_type=None, party=None)
    (change,) = plan_for(ledger, all_transactions(), own_account_ids)
    assert change.action is PartyAction.CANCELLED
    apply_bank_parties(ledger, [change])
    assert puts(site) == []


def test_a_transaction_with_no_bank_line_or_no_party_is_not_planned(ledger, site, own_account_ids) -> None:
    assert plan_for(ledger, all_transactions(), own_account_ids) == []
    post_line(site, CARD_CHARGE, party_type=None, party=None)
    unlisted = dataclasses.replace(by_id(all_transactions())[CARD_CHARGE], counterparty_id="cp_unlisted")
    assert plan_for(ledger, [unlisted], own_account_ids) == []


def test_an_internal_transfer_is_not_planned(ledger, site, own_account_ids) -> None:
    post_line(site, CARD_CHARGE, party_type=None, party=None)
    transfer = dataclasses.replace(by_id(all_transactions())[CARD_CHARGE], counterparty_id=own_account_ids[0])
    assert plan_for(ledger, [transfer], own_account_ids) == []


def test_a_reimbursement_without_its_person_is_not_planned(ledger, site, own_account_ids) -> None:
    post_line(site, CARD_CHARGE, party_type=None, party=None)
    reimbursement = dataclasses.replace(
        by_id(all_transactions())[CARD_CHARGE],
        kind="expenseReimbursement",
        counterparty_id="cp_member_1",
        external_memo="Reimbursement: Microsoft",
    )
    assert plan_for(ledger, [reimbursement], own_account_ids) == []
    (change,) = plan_for(ledger, [reimbursement], own_account_ids, people=frozenset({PERSON}))
    assert (change.wanted, change.action) == (PERSON, PartyAction.SET)


def test_apply_writes_only_the_party_of_a_planned_set(ledger, site, own_account_ids) -> None:
    name = post_line(site, CARD_CHARGE, party_type=None, party=None)
    changes = plan_for(ledger, all_transactions(), own_account_ids)
    assert [result for _, result in apply_bank_parties(ledger, changes)] == ["set"]
    (body,) = puts(site)
    assert sorted(body) == ["modified", "party", "party_type"]
    stored = site.documents[("Bank Transaction", name)]
    assert (stored["party_type"], stored["party"]) == ("Supplier", "Microsoft")


def test_apply_is_compare_and_set(ledger, site, own_account_ids) -> None:
    name = post_line(site, CARD_CHARGE, party_type=None, party=None)
    changes = plan_for(ledger, all_transactions(), own_account_ids)
    site.edit_as_a_person("Bank Transaction", name, party_type="Customer", party="Acme")
    results = apply_bank_parties(ledger, changes)
    assert [result for _, result in results] == ["changed since it was read; left"]
    assert site.documents[("Bank Transaction", name)]["party"] == "Acme"


def test_a_refusal_is_that_rows_result_and_the_rest_go_on(own_account_ids) -> None:
    site = _SiteRefusingOneWrite("BT-" + CARD_CHARGE)
    refused = post_line(site, CARD_CHARGE, party_type=None, party=None)
    other = post_line(site, "txn_card_ai", party_type=None, party=None)
    with Client(SITE, transport=httpx2.MockTransport(site.handler)) as ledger:
        transactions = [by_id(all_transactions())[CARD_CHARGE], by_id(all_transactions())["txn_card_ai"]]
        changes = plan_for(ledger, transactions, own_account_ids)
        results = apply_bank_parties(ledger, changes)
    assert [(c.bank_transaction, result) for c, result in results] == [
        (refused, "Not allowed to change party"),
        (other, "set"),
    ]
    assert site.documents[("Bank Transaction", other)]["party"] == "JetBrains"
    assert site.documents[("Bank Transaction", refused)]["party"] is None


def test_a_draft_row_is_listed_and_never_written(ledger, site, own_account_ids) -> None:
    post_line(site, CARD_CHARGE, docstatus=0, party_type=None, party=None)
    (change,) = plan_for(ledger, all_transactions(), own_account_ids)
    assert change.action is PartyAction.DRAFT
    assert [result for _, result in apply_bank_parties(ledger, [change])] == ["left: not submitted"]
    assert puts(site) == []


@pytest.mark.parametrize("half", [{"party_type": "Customer", "party": None}, {"party_type": None, "party": "Acme"}])
def test_a_half_set_party_is_left_as_another_party(ledger, site, own_account_ids, half) -> None:
    post_line(site, CARD_CHARGE, **half)
    (change,) = plan_for(ledger, all_transactions(), own_account_ids)
    assert change.action is PartyAction.OTHER
    apply_bank_parties(ledger, [change])
    assert puts(site) == []


def test_a_duplicated_transaction_is_one_listed_change_and_the_rest_are_planned(ledger, site, own_account_ids) -> None:
    post_line(site, CARD_CHARGE, party_type=None, party=None)
    site.documents[("Bank Transaction", "BT-AAA")] = {
        **site.documents[("Bank Transaction", f"BT-{CARD_CHARGE}")],
        "docstatus": 2,
    }
    other = post_line(site, "txn_card_ai", party_type=None, party=None)
    transactions = [by_id(all_transactions())[CARD_CHARGE], by_id(all_transactions())["txn_card_ai"]]
    duplicate, planned = plan_for(ledger, transactions, own_account_ids)
    assert duplicate == PartyChange(
        transaction_id=CARD_CHARGE,
        bank_transaction=f"BT-AAA, BT-{CARD_CHARGE}",
        wanted=MICROSOFT,
        current=None,
        action=PartyAction.DUPLICATE,
        modified=None,
    )
    assert (planned.bank_transaction, planned.action) == (other, PartyAction.SET)
    results = apply_bank_parties(ledger, [duplicate, planned])
    assert [result for _, result in results] == ["left: more than one bank line", "set"]
    assert [r.url.path.split("/")[-1] for r in site.requests if r.method == "PUT"] == [other]


class _SiteRefusingTheCredential(_Site):
    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "PUT":
            self.requests.append(request)
            message = "Not permitted to write <strong>Bank Transaction</strong>"
            return httpx2.Response(403, json={"errors": [{"type": "PermissionError", "message": message}]})
        return super().handler(request)


def test_a_refused_credential_stops_the_loop_and_propagates(own_account_ids) -> None:
    site = _SiteRefusingTheCredential()
    post_line(site, CARD_CHARGE, party_type=None, party=None)
    post_line(site, "txn_card_ai", party_type=None, party=None)
    with Client(SITE, transport=httpx2.MockTransport(site.handler)) as ledger:
        transactions = [by_id(all_transactions())[CARD_CHARGE], by_id(all_transactions())["txn_card_ai"]]
        changes = plan_for(ledger, transactions, own_account_ids)
        with pytest.raises(PermissionError_):
            apply_bank_parties(ledger, changes)
    assert len([r for r in site.requests if r.method == "PUT"]) == 1
