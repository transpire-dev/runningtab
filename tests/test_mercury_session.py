"""Assembling a `PostingContext`: the one place Books Closed Through is read.

The ledger side goes through the real `icedcoffee-sync` client over a mock transport,
so what these assert is the request actually sent, not a stand-in's idea of
one -- same rule as every other Mercury test.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import types
from typing import cast

import httpx2
import pytest
from icedcoffee_sync.frappe.client import Client, SiteConfig

from runningtab.access import GRANTS, READER_GRANTS
from runningtab.chart import load_chart_entries
from runningtab.mercury.client import MercuryClient
from runningtab.mercury.mapping import parse_mapping
from runningtab.mercury.session import posting_context, read_vendor_site
from runningtab.period import PeriodError
from runningtab.period.lock import LockState
from runningtab.site import Profile, Target
from runningtab.vendors import Party, parse_vendors
from tests.conftest import EXAMPLE_BOOKS, TEST_MAPPING_TOML, example_vendors
from tests.test_mercury_posting import _Site
from tests.test_mercury_vouchers import OWN_ACCOUNTS as OWN
from tests.test_mercury_vouchers import rows

SITE = SiteConfig(url="https://example.test", api_key="KEY", api_secret="SECRET")  # noqa: S106
COMPANY = "Transpire"


@pytest.fixture
def site() -> _Site:
    return _Site()


@pytest.fixture
def ledger(site: _Site):
    with Client(SITE, transport=httpx2.MockTransport(site.handler)) as client:
        yield client


def test_the_context_carries_the_lock_read_alongside_company(site, ledger) -> None:
    # Read once, from the same Company document `sole_company`/an explicit
    # `--company` already names -- not a second round trip of its own.
    site.documents[("Company", COMPANY)] = {
        "accounts_frozen_till_date": "2026-06-30",
        "role_allowed_for_frozen_entries": None,
    }
    ctx = posting_context(
        ledger,
        company=COMPANY,
        mapping=parse_mapping(TEST_MAPPING_TOML),
        chart=load_chart_entries(EXAMPLE_BOOKS.chart_path),
        bot_user=EXAMPLE_BOOKS.bot.user,
    )
    assert ctx.lock == LockState(closed_through=dt.date(2026, 6, 30), bypass_role=None)


def test_the_context_carries_no_lock_when_the_company_has_none(site, ledger) -> None:
    site.documents[("Company", COMPANY)] = {
        "accounts_frozen_till_date": None,
        "role_allowed_for_frozen_entries": None,
    }
    ctx = posting_context(
        ledger,
        company=COMPANY,
        mapping=parse_mapping(TEST_MAPPING_TOML),
        chart=load_chart_entries(EXAMPLE_BOOKS.chart_path),
        bot_user=EXAMPLE_BOOKS.bot.user,
    )
    assert ctx.lock == LockState(closed_through=None, bypass_role=None)


def test_a_bot_that_cannot_see_the_lock_is_refused_not_told_there_is_none(site, ledger) -> None:
    # Before `access provision --profile bot` grants the bot's permlevel-1
    # Company read (or after a provision that installed the fence and then
    # failed), Frappe deletes both lock fields from what it hands back to
    # this credential. Reading that as "no lock" would draft vouchers into
    # a closed quarter, and ERPNext refuses a frozen date only on submit --
    # the ingest saves drafts -- so nothing downstream would stop it.
    site.documents[("Company", COMPANY)] = {}

    with pytest.raises(PeriodError) as exc:
        posting_context(
            ledger,
            company=COMPANY,
            mapping=parse_mapping(TEST_MAPPING_TOML),
            chart=load_chart_entries(EXAMPLE_BOOKS.chart_path),
            bot_user=EXAMPLE_BOOKS.bot.user,
        )

    message = str(exc.value)
    assert "Books Closed Through" in message
    assert "runningtab access provision --profile bot" in message


def test_the_context_drafts_for_the_account_the_chart_tags_pending_resolution(site, ledger) -> None:
    # The ingest finds the disputed-charges account by its tag. A context built
    # without it would give a charge coded there a category in the bank and
    # then silently never draft its voucher.
    site.documents[("Company", COMPANY)] = {
        "accounts_frozen_till_date": None,
        "role_allowed_for_frozen_entries": None,
    }
    ctx = posting_context(
        ledger,
        company=COMPANY,
        mapping=parse_mapping(TEST_MAPPING_TOML),
        chart=load_chart_entries(EXAMPLE_BOOKS.chart_path),
        bot_user=EXAMPLE_BOOKS.bot.user,
    )
    assert ctx.chart.drafts_a_voucher("1144")
    assert not ctx.chart.drafts_a_voucher("1143")


def _context_paths(site: _Site, ledger, **extra) -> list[str]:
    site.documents[("Company", COMPANY)] = {
        "accounts_frozen_till_date": None,
        "role_allowed_for_frozen_entries": None,
    }
    site.requests.clear()
    posting_context(
        ledger,
        company=COMPANY,
        mapping=parse_mapping(TEST_MAPPING_TOML),
        chart=load_chart_entries(EXAMPLE_BOOKS.chart_path),
        bot_user=EXAMPLE_BOOKS.bot.user,
        **extra,
    )
    return [request.url.path for request in site.requests]


def test_a_books_directory_without_vendors_makes_no_extra_request(site, ledger) -> None:
    without = _context_paths(site, ledger)
    explicit_none = _context_paths(site, ledger, vendors=None)
    assert explicit_none == without
    assert not any(path.endswith(("Supplier", "Shareholder", "Accounting Dimension")) for path in without)


def test_a_context_without_vendors_has_no_vendor_site(site, ledger) -> None:
    site.documents[("Company", COMPANY)] = {"accounts_frozen_till_date": None, "role_allowed_for_frozen_entries": None}
    ctx = posting_context(
        ledger,
        company=COMPANY,
        mapping=parse_mapping(TEST_MAPPING_TOML),
        chart=load_chart_entries(EXAMPLE_BOOKS.chart_path),
        bot_user=EXAMPLE_BOOKS.bot.user,
    )
    assert ctx.vendor_site is None


class _Accounts:
    """The two Mercury account lists `posting_context` reads, and how often each was asked for."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def accounts(self):
        self.asked.append("accounts")
        return [types.SimpleNamespace(id="acct_chk_1", name="Checking")]

    def credit_accounts(self):
        self.asked.append("credit_accounts")
        return [types.SimpleNamespace(id="acct_credit_1")]


def test_the_context_carries_the_vendor_site_it_was_given_vendors_for(site, ledger) -> None:
    _install_dimension(site)
    mercury = _Accounts()
    paths = _context_paths(site, ledger, vendors=example_vendors(), mercury=mercury)
    assert any(path.endswith("Supplier") for path in paths)


def test_the_vendor_site_knows_every_own_account_credit_included(site, ledger) -> None:
    # A card autopay moves money between checking and the credit account;
    # `/accounts` omits the credit account, so it is asked for separately.
    _install_dimension(site)
    site.documents[("Company", COMPANY)] = {"accounts_frozen_till_date": None, "role_allowed_for_frozen_entries": None}
    ctx = posting_context(
        ledger,
        company=COMPANY,
        mapping=parse_mapping(TEST_MAPPING_TOML),
        chart=load_chart_entries(EXAMPLE_BOOKS.chart_path),
        bot_user=EXAMPLE_BOOKS.bot.user,
        mercury=cast(MercuryClient, _Accounts()),
        vendors=example_vendors(),
    )
    assert ctx.vendor_site is not None
    assert ctx.vendor_site.own_account_ids == {"acct_chk_1", "acct_credit_1"}


def test_without_vendors_the_context_asks_mercury_for_no_credit_accounts(site, ledger) -> None:
    mercury = _Accounts()
    _context_paths(site, ledger, mercury=mercury)
    assert mercury.asked == ["accounts"]


def test_vendors_without_the_mercury_accounts_are_refused(site, ledger) -> None:
    with pytest.raises(ValueError, match="Mercury accounts"):
        _context_paths(site, ledger, vendors=example_vendors())


def _install_dimension(site: _Site) -> None:
    site.documents[("Accounting Dimension", "Supplier")] = {
        "document_type": "Supplier",
        "fieldname": "vendor",
        "disabled": 0,
    }
    for doctype in ("Journal Entry Account", "GL Entry"):
        site.documents[("Custom Field", f"{doctype}-vendor")] = {"dt": doctype, "fieldname": "vendor"}


def _site_with_everything(site: _Site) -> None:
    site.documents[("Supplier", "Microsoft")] = {"supplier_name": "Microsoft", "disabled": 0}
    site.documents[("Shareholder", "SH-0001")] = {}
    _install_dimension(site)


def test_the_vendor_site_maps_suppliers_people_and_the_dimension(site, ledger) -> None:
    _site_with_everything(site)
    vendor_site = read_vendor_site(ledger, example_vendors(), own_account_ids=OWN)
    assert vendor_site.suppliers == {"Microsoft": "Microsoft"}
    assert vendor_site.dimension_field == "vendor"
    assert vendor_site.people_present == {Party("Shareholder", "SH-0001")}
    assert len(vendor_site.problems) == 1
    assert "JetBrains" in vendor_site.problems[0]
    assert "runningtab vendors apply" in vendor_site.problems[0]


def test_a_missing_dimension_and_person_are_problems_not_errors(site, ledger) -> None:
    site.documents[("Supplier", "Microsoft")] = {"supplier_name": "Microsoft", "disabled": 0}
    site.documents[("Supplier", "JetBrains")] = {"supplier_name": "JetBrains", "disabled": 0}
    vendor_site = read_vendor_site(ledger, example_vendors(), own_account_ids=OWN)
    assert vendor_site.dimension_field is None
    assert vendor_site.people_present == frozenset()
    assert len(vendor_site.problems) == 2
    assert "install-dimension" in vendor_site.problems[0]
    assert "SH-0001" in vendor_site.problems[1]


def test_an_enabled_dimension_without_its_custom_fields_is_not_ready(site, ledger) -> None:
    _site_with_everything(site)
    del site.documents[("Custom Field", "GL Entry-vendor")]
    vendor_site = read_vendor_site(ledger, example_vendors(), own_account_ids=OWN)
    assert vendor_site.dimension_field is None
    [dimension_problem] = [line for line in vendor_site.problems if "install-dimension" in line]
    assert "GL Entry" in dimension_problem
    # The bank line's party does not depend on the dimension.
    assert vendor_site.party_for(rows()["txn_card_saas"]) == Party("Supplier", "Microsoft")


def test_two_enabled_supplier_dimensions_are_a_problem_not_an_exception(site, ledger) -> None:
    _site_with_everything(site)
    site.documents[("Accounting Dimension", "Supplier 2")] = {
        "document_type": "Supplier",
        "fieldname": "payee",
        "disabled": 0,
    }
    vendor_site = read_vendor_site(ledger, example_vendors(), own_account_ids=OWN)
    assert vendor_site.dimension_field is None
    assert any("2 enabled Supplier accounting dimensions" in line for line in vendor_site.problems)


class _SiteRefusingShareholders(_Site):
    def handler(self, request):
        if request.url.path.endswith("/Shareholder"):
            self.requests.append(request)
            return httpx2.Response(403, json={"errors": [{"type": "PermissionError", "message": "no"}]})
        return super().handler(request)


def test_a_party_type_the_bot_cannot_read_is_a_problem_naming_the_fix() -> None:
    refusing = _SiteRefusingShareholders()
    _site_with_everything(refusing)
    with Client(SITE, transport=httpx2.MockTransport(refusing.handler)) as client:
        vendor_site = read_vendor_site(client, example_vendors(), own_account_ids=OWN)
    assert vendor_site.people_present == frozenset()
    assert any("Shareholder" in line and "runningtab access provision" in line for line in vendor_site.problems)
    assert not any("SH-0001 is not on the site" in line for line in vendor_site.problems)


class _SiteLackingDoctype(_Site):
    """A site answering Frappe's not-found error for every list of one doctype."""

    def __init__(self, doctype: str) -> None:
        super().__init__()
        self.lacking = doctype

    def handler(self, request):
        if request.url.path.endswith(f"/{self.lacking}"):
            self.requests.append(request)
            return httpx2.Response(404, json={"errors": [{"type": "DoesNotExistError", "message": "not found"}]})
        return super().handler(request)


TWO_PARTY_TYPES = parse_vendors(
    """\
[[vendor]]
name = "Microsoft"
counterparty = ["cp_workspace"]

[[person]]
counterparty = "cp_member_1"
party_type = "Shareholder"
party = "SH-0001"

[[person]]
counterparty = "cp_member_2"
party_type = "Employee"
party = "EMP-0001"
""",
    source="vendors.toml",
)


def test_a_party_type_the_site_lacks_is_a_problem_and_the_rest_is_still_read() -> None:
    lacking = _SiteLackingDoctype("Employee")
    _site_with_everything(lacking)
    with Client(SITE, transport=httpx2.MockTransport(lacking.handler)) as client:
        vendor_site = read_vendor_site(client, TWO_PARTY_TYPES, own_account_ids=OWN)
    assert vendor_site.people_present == {Party("Shareholder", "SH-0001")}
    assert vendor_site.suppliers == {"Microsoft": "Microsoft"}
    [line] = vendor_site.problems
    assert "Employee" in line
    assert "vendors.toml" in line


def test_one_refused_party_type_leaves_the_others_intact() -> None:
    refusing = _SiteRefusingShareholders()
    _site_with_everything(refusing)
    refusing.documents[("Employee", "EMP-0001")] = {}
    with Client(SITE, transport=httpx2.MockTransport(refusing.handler)) as client:
        vendor_site = read_vendor_site(client, TWO_PARTY_TYPES, own_account_ids=OWN)
    assert vendor_site.people_present == {Party("Employee", "EMP-0001")}
    [line] = vendor_site.problems
    assert "Shareholder" in line
    assert "runningtab access provision" in line


def test_a_disabled_supplier_is_a_problem_and_resolves_to_no_supplier(site, ledger) -> None:
    _site_with_everything(site)
    site.documents[("Supplier", "Microsoft")]["disabled"] = 1
    vendor_site = read_vendor_site(ledger, example_vendors(), own_account_ids=OWN)
    assert vendor_site.supplier_for(rows()["txn_card_saas"]) is None
    assert vendor_site.party_for(rows()["txn_card_saas"]) is None
    assert any("Microsoft" in line and "disabled" in line for line in vendor_site.problems)


def _reimbursement():
    return dataclasses.replace(
        rows()["txn_card_ai"],
        kind="expenseReimbursement",
        external_memo="Reimbursement for expense at JetBrains s.r.o.",
        counterparty_id="cp_member_1",
        counterparty_name="Member One",
    )


def test_party_for_a_card_row_is_its_supplier_and_a_reimbursement_its_person(site, ledger) -> None:
    _site_with_everything(site)
    vendor_site = read_vendor_site(ledger, example_vendors(), own_account_ids=OWN)
    assert vendor_site.party_for(rows()["txn_card_saas"]) == Party("Supplier", "Microsoft")
    assert vendor_site.party_for(_reimbursement()) == Party("Shareholder", "SH-0001")


def test_a_reimbursement_never_falls_back_to_its_merchants_supplier(site, ledger) -> None:
    _site_with_everything(site)
    site.documents[("Supplier", "JetBrains")] = {"supplier_name": "JetBrains", "disabled": 0}
    del site.documents[("Shareholder", "SH-0001")]
    vendor_site = read_vendor_site(ledger, example_vendors(), own_account_ids=OWN)
    assert vendor_site.party_for(_reimbursement()) is None
    # The journal entry's vendor is still the merchant.
    assert vendor_site.supplier_for(_reimbursement()) == "JetBrains"


def test_the_bank_line_party_follows_the_one_rule(site, ledger) -> None:
    _site_with_everything(site)
    vendor_site = read_vendor_site(ledger, example_vendors(), own_account_ids=OWN)
    payroll = rows()["txn_wire_payroll"]
    listed_wire = dataclasses.replace(payroll, counterparty_id="cp_workspace")
    assert vendor_site.party_for(listed_wire) == Party("Supplier", "Microsoft")
    assert vendor_site.party_for(payroll) is None
    # A reimbursement paid back names the person who paid it, not a vendor.
    paid_back = dataclasses.replace(_reimbursement(), amount=abs(_reimbursement().amount))
    assert vendor_site.party_for(paid_back) == Party("Shareholder", "SH-0001")
    assert vendor_site.supplier_for(paid_back) is None


def test_an_own_account_movement_has_no_party_even_when_its_id_is_listed(site, ledger) -> None:
    _site_with_everything(site)
    listing_own = parse_vendors('[[vendor]]\nname = "Microsoft"\ncounterparty = ["acct_chk_2"]', source="vendors.toml")
    vendor_site = read_vendor_site(ledger, listing_own, own_account_ids=OWN)
    assert vendor_site.party_for(rows()["txn_transfer_out"]) is None


def _doctypes_listed(site: _Site) -> set[str]:
    """The doctypes the requests so far listed: `/api/v2/document/<doctype>`."""
    paths = [request.url.path.replace("%20", " ").split("/") for request in site.requests if request.method == "GET"]
    return {parts[-1] for parts in paths if parts[-2] == "document"}


def test_every_doctype_the_vendor_side_reads_is_granted_read_to_the_bot_and_the_reader(site, ledger) -> None:
    # Derived from the requests, so a read added later without a grant fails
    # here rather than on a real site, where it would leave every draft blank.
    _site_with_everything(site)
    site.requests.clear()
    read_vendor_site(ledger, example_vendors(), own_account_ids=OWN)
    doctypes = _doctypes_listed(site)
    assert {"Supplier", "Accounting Dimension", "Custom Field", "Shareholder"} <= doctypes
    for grants in (GRANTS, READER_GRANTS):
        readable = {g.doctype for g in grants if "read" in g.ptypes and g.permlevel == 0}
        assert doctypes <= readable, doctypes - readable


class _SiteRefusing(_Site):
    """A site answering Frappe's permission error for every list of one doctype."""

    def __init__(self, doctype: str) -> None:
        super().__init__()
        self.refusing = doctype

    def handler(self, request):
        if request.url.path.replace("%20", " ").endswith(f"/{self.refusing}"):
            self.requests.append(request)
            return httpx2.Response(403, json={"errors": [{"type": "PermissionError", "message": "no"}]})
        return super().handler(request)


@pytest.mark.parametrize(
    ("profile", "command"),
    [
        (Profile.BOT, "the books bot may not read Custom Field; run `runningtab access provision --target test`"),
        (
            Profile.READER,
            "the reader may not read Custom Field; run `runningtab access provision --target test --profile reader`",
        ),
    ],
)
def test_a_refused_custom_field_read_names_the_grant_not_the_install(profile, command) -> None:
    refusing = _SiteRefusing("Custom Field")
    _site_with_everything(refusing)
    with Client(SITE, transport=httpx2.MockTransport(refusing.handler)) as client:
        vendor_site = read_vendor_site(
            client, example_vendors(), own_account_ids=OWN, target=Target.TEST, profile=profile
        )
    assert vendor_site.dimension_field is None
    [line] = [line for line in vendor_site.problems if "Custom Field" in line]
    assert line.startswith(command)
    assert not any("install-dimension" in line for line in vendor_site.problems)


def test_a_refused_accounting_dimension_read_names_that_doctype() -> None:
    refusing = _SiteRefusing("Accounting Dimension")
    _site_with_everything(refusing)
    with Client(SITE, transport=httpx2.MockTransport(refusing.handler)) as client:
        vendor_site = read_vendor_site(client, example_vendors(), own_account_ids=OWN, target=Target.BOOKS)
    expected = "the books bot may not read Accounting Dimension; run `runningtab access provision --target books`"
    assert any(line.startswith(expected) for line in vendor_site.problems)


def test_a_refused_party_type_other_than_shareholder_names_the_policy_not_provisioning() -> None:
    # Provisioning grants read on Shareholder alone, so telling a person to
    # run it for an Employee party would send them round in a circle.
    refusing = _SiteRefusing("Employee")
    _site_with_everything(refusing)
    with Client(SITE, transport=httpx2.MockTransport(refusing.handler)) as client:
        vendor_site = read_vendor_site(client, TWO_PARTY_TYPES, own_account_ids=OWN, target=Target.TEST)
    [line] = vendor_site.problems
    assert "Employee" in line
    assert "granted read on Shareholder only" in line
    assert "access policy" in line
    assert "runningtab access provision" not in line
