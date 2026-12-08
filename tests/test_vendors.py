"""Reading `vendors.toml` and finding the spend it does not name."""

from __future__ import annotations

import dataclasses
import datetime as dt
import re

import pytest

from runningtab.mercury.models import Status
from runningtab.vendors import (
    Gap,
    Party,
    Unlisted,
    VendorsError,
    expects_vendor,
    load_vendors,
    memo_merchant,
    parse_vendors,
    unlisted,
)
from tests.conftest import VENDORS_TOML, example_vendors
from tests.test_mercury_vouchers import rows

NOW = dt.datetime(2026, 9, 1, tzinfo=dt.UTC)
OWN = {"acct_chk_1", "acct_chk_2", "acct_credit_1"}


def reimbursement(memo: str | None, **fields):
    return dataclasses.replace(
        rows()["txn_card_ai"],
        kind="expenseReimbursement",
        external_memo=memo,
        counterparty_id="cp_member_1",
        counterparty_name="Member One",
        **fields,
    )


def test_a_card_row_resolves_by_its_counterparty_id():
    assert example_vendors().vendor_for(rows()["txn_card_saas"], own_account_ids=OWN) == "Microsoft"


def test_a_reimbursement_resolves_by_its_memo_whatever_its_case_and_spacing():
    row = reimbursement("Reimbursement for expense at  jetbrains S.R.O.")
    assert example_vendors().vendor_for(row, own_account_ids=OWN) == "JetBrains"


def test_a_reimbursement_names_its_person():
    row = reimbursement("Reimbursement for expense at JetBrains s.r.o.")
    assert example_vendors().person_for(row) == Party("Shareholder", "SH-0001")


def test_a_card_row_has_no_person():
    assert example_vendors().person_for(rows()["txn_card_saas"]) is None


def test_a_vendor_lists_its_card_ids_and_the_file_keeps_its_order():
    assert example_vendors().counterparty_ids_of("JetBrains") == ("cp_jetbrains",)
    assert example_vendors().names == ("Microsoft", "JetBrains")


def test_a_memo_without_the_prefix_has_no_merchant():
    assert memo_merchant("Expense at JetBrains") is None
    assert memo_merchant("Reimbursement for expense at ") is None
    assert memo_merchant(None) is None


def test_no_file_is_no_vendors(tmp_path):
    assert load_vendors(tmp_path / "vendors.toml") is None


def test_a_file_on_disk_is_read(tmp_path):
    path = tmp_path / "vendors.toml"
    path.write_text(VENDORS_TOML)
    assert load_vendors(path) == example_vendors()


@pytest.mark.parametrize(
    "text, words",
    [
        (
            '[[vendor]]\nname="A"\ncounterparty=["x"]\n[[vendor]]\nname="B"\ncounterparty=["x"]',
            "vendor 'B': counterparty id 'x' is listed under both A and B",
        ),
        (
            '[[vendor]]\nname="A"\nreimbursement=["Acme"]\n[[vendor]]\nname="B"\nreimbursement=["ACME "]',
            "vendor 'B': reimbursement name 'ACME ' is listed under both A and B",
        ),
        ('[[vendor]]\nname="A"\ncounterparty=["x","x"]', "vendor 'A': counterparty id 'x' is listed twice"),
        (
            '[[vendor]]\nname="A"\ncounterparty=["x"]\n[[person]]\ncounterparty="x"\nparty_type="Shareholder"\nparty="S"',
            "person 'x': 'x' is both a vendor's counterparty id and a person",
        ),
        (
            '[[person]]\ncounterparty="x"\nparty_type="Shareholder"\nparty="S"\n'
            '[[person]]\ncounterparty="x"\nparty_type="Shareholder"\nparty="T"',
            "person 'x': counterparty id 'x' is listed twice",
        ),
        ('[[vendor]]\nname="A"\ncards=["x"]', "vendor 'A': cards: unknown key"),
        # The key's old name: refused, naming the new one.
        ('[[vendor]]\nname="A"\ncard=["x"]', "vendor 'A': card: renamed; list these ids under `counterparty`"),
        ('[[vendor]]\nname="A"\ncounterparty="x"', "vendor 'A': counterparty: must be a list of strings"),
        ('[[vendor]]\nname="A"\nreimbursement=[1]', "vendor 'A': reimbursement: must be a list of strings"),
        ('[[person]]\ncounterparty="x"\nparty_type="Shareholder"', "person 'x': party: missing"),
        ('[[person]]\nparty_type="Shareholder"\nparty="S"', "person 1: counterparty: missing"),
        (
            '[[person]]\ncounterparty=" "\nparty_type="S"\nparty="S"',
            "person 1: counterparty: must be a string, not empty",
        ),
        (
            '[[person]]\ncounterparty="x"\nparty_type="S"\nparty="S"\nnote="y"',
            "person 'x': note: unknown key",
        ),
        ("mystery = 1", "mystery: unknown key"),
        ('[[vendor]]\nname="A"\n[[vendor]]\nname="a "', "vendor 2: name 'a ' is the same vendor as vendor 1, 'A'"),
        ('[[vendor]]\nname=""', "vendor 1: name: must be a string, not empty"),
        ('[[vendor]]\nname=" "', "vendor 1: name: must be a string, not empty"),
        ("[[vendor]]\nname=3", "vendor 1: name: must be a string, not empty"),
        ('[[vendor]]\ncounterparty=["x"]', "vendor 1: name: missing"),
        # A vendor without a name is identified by position, counting from 1.
        ('[[vendor]]\nname="A"\n[[vendor]]\ncards=["x"]', "vendor 2: cards: unknown key"),
        ('[vendor]\nname="A"', "vendor: must be an array of `[[vendor]]` tables"),
        ('person = "x"', "person: must be an array of `[[person]]` tables"),
        # The old shapes: refused, saying what to write.
        ('[vendors.A]\ncounterparty=["x"]', "vendors: vendors are written as `[[vendor]]` tables with a `name`"),
        (
            '[people]\nx={party_type="Shareholder",party="S"}',
            "people: people are written as `[[person]]` tables with a `counterparty`",
        ),
    ],
)
def test_a_file_that_lists_something_twice_or_wrongly_is_refused(text, words):
    with pytest.raises(VendorsError, match=re.escape(words)):
        parse_vendors(text, source="vendors.toml")


def test_a_refusal_names_the_file():
    with pytest.raises(VendorsError, match=r"^vendors\.toml: vendor 'A': cards"):
        parse_vendors('[[vendor]]\nname="A"\ncards=["x"]', source="vendors.toml")


def test_a_vendor_name_may_hold_any_characters_and_carries_no_toml_quoting():
    text = (
        '[[vendor]]\nname = "Example.net"\nreimbursement = ["Example Net LLC"]\n'
        '[[vendor]]\nname = "Two Words"\ncounterparty = ["cp_two"]\n'
        '[[vendor]]\nname = "  Padded \\"Quoted\\" / Name  "\ncounterparty = ["cp_odd"]\n'
    )
    vendors = parse_vendors(text, source="vendors.toml")
    assert vendors.names == ("Example.net", "Two Words", 'Padded "Quoted" / Name')
    assert vendors.vendor_for_memo("example net llc") == "Example.net"
    assert vendors.counterparty_ids_of("Two Words") == ("cp_two",)
    assert vendors.counterparty_ids_of('Padded "Quoted" / Name') == ("cp_odd",)


def test_a_vendor_with_only_a_name_is_a_vendor_with_no_ids():
    vendors = parse_vendors('[[vendor]]\nname = "Bare"\n', source="vendors.toml")
    assert vendors.names == ("Bare",)
    assert vendors.counterparties == {} and vendors.memos == {}


def test_every_problem_in_a_file_is_reported_together():
    with pytest.raises(VendorsError) as caught:
        parse_vendors('[[vendor]]\nname="A"\ncards=["x"]\n[[vendor]]\ncounterparty=["y"]', source="vendors.toml")
    lines = str(caught.value).splitlines()
    assert lines == [
        "vendors.toml: vendor 'A': cards: unknown key",
        "vendors.toml: vendor 2: name: missing",
    ]


def test_unlisted_names_each_gap_with_what_to_paste():
    saas, ai = rows()["txn_card_saas"], rows()["txn_card_ai"]
    vendors = parse_vendors('[[vendor]]\nname="Microsoft"\ncounterparty=["cp_workspace"]', source="vendors.toml")
    zed = reimbursement("Reimbursement for expense at Zed", id="txn_zed")
    paid_back = reimbursement("Paid back", id="txn_paid_back")
    pending = dataclasses.replace(ai, id="txn_pending", status=Status.PENDING)
    others = [row for row in rows().values() if row.id not in {saas.id, ai.id}]
    found = unlisted([saas, ai, zed, paid_back, pending, *others], vendors, NOW, own_account_ids=OWN)

    by_gap = {(item.gap, item.name): item for item in found}
    ai_age = (NOW - (ai.posted_at or ai.created_at)).days
    assert by_gap[(Gap.CARD_NAME, "JetBrains")] == Unlisted(
        Gap.CARD_NAME, "JetBrains", "cp_jetbrains", ("txn_card_ai",), ai_age
    )
    assert by_gap[(Gap.MEMO_NAME, "Zed")] == Unlisted(Gap.MEMO_NAME, "Zed", None, ("txn_zed",), ai_age)
    assert by_gap[(Gap.MEMO_UNREADABLE, "Paid back")].transaction_ids == ("txn_paid_back",)
    person = by_gap[(Gap.PERSON, "Member One")]
    assert (person.counterparty_id, person.transaction_ids) == ("cp_member_1", ("txn_zed", "txn_paid_back"))

    named = {transaction_id for item in found for transaction_id in item.transaction_ids}
    assert "txn_card_saas" not in named
    assert "txn_pending" not in named
    assert [item.oldest_days for item in found] == sorted((item.oldest_days for item in found), reverse=True)


def test_a_listed_reimbursement_is_not_a_gap():
    vendors = example_vendors()
    row = reimbursement("Reimbursement for expense at JetBrains s.r.o.")
    assert unlisted([row], vendors, NOW, own_account_ids=OWN) == []


def test_a_card_refund_from_an_unlisted_vendor_is_a_gap_but_a_positive_reimbursement_is_not():
    ai = rows()["txn_card_ai"]
    refund = dataclasses.replace(ai, id="txn_refund", amount=-ai.amount)
    repaid = reimbursement("Reimbursement for expense at Zed", id="txn_repaid", amount=-ai.amount)
    vendors = parse_vendors("", source="vendors.toml")
    found = unlisted([refund, repaid], vendors, NOW, own_account_ids=OWN)
    assert [(item.gap, item.transaction_ids) for item in found] == [(Gap.CARD_NAME, ("txn_refund",))]


# --- which vendor a row carries, and which rows are expected to carry one -------


def wire(counterparty_id: str, amount: float = -500.0):
    return dataclasses.replace(
        rows()["txn_wire_payroll"], id="txn_wire", counterparty_id=counterparty_id, amount=amount
    )


def test_a_wire_or_ach_to_a_listed_counterparty_carries_its_vendor_and_so_does_a_refund():
    vendors = example_vendors()
    assert vendors.vendor_for(wire("cp_workspace"), own_account_ids=OWN) == "Microsoft"
    assert vendors.vendor_for(wire("cp_workspace", amount=500.0), own_account_ids=OWN) == "Microsoft"
    ach = dataclasses.replace(rows()["txn_ach_utilities"], counterparty_id="cp_jetbrains")
    assert vendors.vendor_for(ach, own_account_ids=OWN) == "JetBrains"


def test_an_unlisted_wire_carries_no_vendor_and_is_not_reported():
    # It may be capital, a transfer or payroll: blank until the file lists it.
    row = wire("cp_payroll_provider")
    assert example_vendors().vendor_for(row, own_account_ids=OWN) is None
    assert not expects_vendor(row, OWN)
    assert unlisted([row], example_vendors(), NOW, own_account_ids=OWN) == []


def test_a_reimbursement_paid_back_never_resolves_by_its_memo():
    row = reimbursement("Reimbursement for expense at JetBrains s.r.o.", amount=200.0)
    assert example_vendors().vendor_for(row, own_account_ids=OWN) is None
    assert (
        example_vendors().vendor_for(
            reimbursement("Reimbursement for expense at JetBrains s.r.o."), own_account_ids=OWN
        )
        == "JetBrains"
    )


def test_a_movement_between_own_accounts_never_resolves_even_when_listed():
    listing_own = parse_vendors('[[vendor]]\nname = "Microsoft"\ncounterparty = ["acct_chk_2"]', source="vendors.toml")
    transfer = rows()["txn_transfer_out"]
    assert transfer.counterparty_id == "acct_chk_2"
    assert listing_own.vendor_for(transfer, own_account_ids=OWN) is None
    assert listing_own.vendor_for(transfer, own_account_ids=()) == "Microsoft"


def test_only_card_rows_and_reimbursements_paid_out_are_expected_to_carry_a_vendor():
    expected = {
        transaction_id for transaction_id, row in rows().items() if row.is_postable and expects_vendor(row, OWN)
    }
    assert expected == {"txn_card_saas", "txn_card_ai"}
    assert expects_vendor(reimbursement("anything"), OWN)
    assert not expects_vendor(reimbursement("anything", amount=200.0), OWN)


def test_a_file_that_is_not_utf8_is_refused_naming_the_file(tmp_path):
    path = tmp_path / "vendors.toml"
    path.write_bytes(b'[[vendor]]\nname = "Caf\xe9"\ncounterparty = ["x"]\n')
    with pytest.raises(VendorsError, match=re.escape(f"{path}: not valid UTF-8")):
        load_vendors(path)
