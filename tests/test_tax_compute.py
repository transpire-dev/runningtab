"""Federal Form 1065, California Form 568, K-1 allocation, and capital rollforward tests."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from decimal import Decimal
from fractions import Fraction

import pytest

from runningtab.chart import load_chart
from runningtab.period.balances import TrialBalance, trial_balance
from runningtab.period.ledger import AccountIndex, GLRow, index_accounts
from runningtab.period.quarter import FiscalYear, TaxYear
from runningtab.tax import TaxError
from runningtab.tax.compute import (
    CaScheduleKLine,
    LineAmount,
    allocate_cents,
    compute_tax_return,
)
from runningtab.tax.config import (
    AccountTaxMap,
    EntityConfig,
    MemberConfig,
    TaxConfig,
    validate_tax_config,
)
from tests.conftest import EXAMPLE_BOOKS, PERIOD_ABBR

_FY2026 = FiscalYear("2026", dt.date(2026, 1, 1), dt.date(2026, 12, 31))
_FY2027 = FiscalYear("2027", dt.date(2027, 1, 1), dt.date(2027, 12, 31))


def _chart_index() -> AccountIndex:
    return index_accounts(load_chart(EXAMPLE_BOOKS.chart_path), PERIOD_ABBR)


def _acct_name(index: AccountIndex, number: str) -> str:
    for full_name, acct in index.items():
        if acct.number == number:
            return full_name
    raise KeyError(number)


def _je(
    index: AccountIndex,
    voucher_no: str,
    posting_date: dt.date,
    legs: Sequence[tuple[str, Decimal, Decimal]],
) -> list[GLRow]:
    rows: list[GLRow] = []
    for idx, (number, debit, credit) in enumerate(legs, start=1):
        rows.append(
            GLRow(
                name=f"GLE-{voucher_no}-{idx}",
                posting_date=posting_date,
                voucher_type="Journal Entry",
                voucher_no=voucher_no,
                account=_acct_name(index, number),
                debit=debit,
                credit=credit,
                is_opening=False,
                party_type=None,
                party=None,
                against_voucher_type=None,
                against_voucher=None,
                due_date=None,
                remarks="",
            )
        )
    return rows


def _base_config(
    *,
    states: tuple[str, ...] = ("CA",),
    active_business: bool = True,
    opening_capital: dict[str, dict[int, Decimal]] | None = None,
) -> TaxConfig:
    chart = load_chart(EXAMPLE_BOOKS.chart_path)
    opening_by_id = opening_capital or {}

    def _acct(
        number: str,
        form1065: str,
        *,
        other_deduction_label: str | None = None,
        deductible_pct: int = 100,
        ca_adjustment: str = "none",
        review_tags: tuple[str, ...] = (),
        note: str | None = None,
    ) -> AccountTaxMap:
        return AccountTaxMap(
            number=number,
            form1065=form1065,
            other_deduction_label=other_deduction_label,
            deductible_pct=deductible_pct,
            ca_adjustment=ca_adjustment,
            review_tags=review_tags,
            note=note,
        )

    account_list: list[AccountTaxMap] = [
        _acct("1111", "schedule_l.1"),
        _acct("1112", "schedule_l.1"),
        _acct("1121", "schedule_l.1"),
        _acct("1131", "schedule_l.2a"),
        _acct("1141", "schedule_l.6"),
        _acct("1143", "schedule_l.6"),
        _acct("1144", "schedule_l.6"),
        _acct("1210", "schedule_l.9a"),
        _acct("1220", "schedule_l.9a"),
        _acct("1230", "schedule_l.9b"),
        _acct("1310", "excluded"),
        _acct("2111", "schedule_l.15"),
        _acct("2121", "schedule_l.17"),
        _acct("2131", "schedule_l.17"),
        _acct("2132", "schedule_l.17"),
        _acct("2141", "schedule_l.17"),
        _acct("2142", "schedule_l.17"),
        _acct("2151", "schedule_l.17"),
        _acct("2152", "schedule_l.17"),
        _acct("2210", "schedule_l.20"),
        _acct("2220", "schedule_l.20", review_tags=("member_loan",)),
        _acct("3110", "capital.contribution"),
        _acct("3120", "capital.contribution"),
        _acct("3130", "capital.contribution"),
        _acct("3210", "capital.distribution"),
        _acct("3220", "capital.distribution"),
        _acct("3230", "capital.distribution"),
        _acct("3310", "excluded"),
        _acct("3320", "capital.retained_earnings"),
        _acct("4110", "income.1a"),
        _acct("4120", "income.1a"),
        _acct("4130", "income.1a"),
        _acct("4140", "income.1a"),
        _acct("4210", "schedule_k.5"),
        _acct("4220", "income.7"),
        _acct("5110", "deductions.20", other_deduction_label="Production hosting"),
        _acct("5120", "deductions.20", other_deduction_label="Subcontractors", review_tags=("contractors",)),
        _acct("5130", "deductions.20", other_deduction_label="Messaging APIs"),
        _acct("5140", "income.2"),
        _acct("5150", "deductions.20", other_deduction_label="Dev & staging hosting", review_tags=("domestic_rd",)),
        _acct("5201", "deductions.20", other_deduction_label="Marketing & events"),
        _acct("5202", "deductions.20", other_deduction_label="Bank & payment fees"),
        _acct("5203", "deductions.16"),
        _acct("5204", "deductions.20", other_deduction_label="Office software"),
        _acct("5205", "deductions.20", other_deduction_label="Insurance"),
        _acct(
            "5206",
            "deductions.20",
            other_deduction_label="Legal & accounting",
            review_tags=("org_startup_costs",),
        ),
        _acct("5207", "deductions.20", other_deduction_label="Meals (50% deductible)", deductible_pct=50),
        _acct("5208", "deductions.20", other_deduction_label="Small equipment"),
        _acct("5209", "deductions.13"),
        _acct("5210", "deductions.9"),
        _acct("5211", "deductions.14"),
        _acct("5212", "deductions.14", ca_adjustment="disallow"),
        _acct("5215", "deductions.20", other_deduction_label="Phone & internet"),
        _acct("5216", "deductions.20", other_deduction_label="Travel & training"),
        _acct("5217", "deductions.20", other_deduction_label="Round off"),
        _acct("5218", "deductions.20", other_deduction_label="FX gain/loss"),
        _acct(
            "5219",
            "deductions.20",
            other_deduction_label="Research & development tools",
            review_tags=("domestic_rd",),
            note="Verify CA conformity",
        ),
        _acct("5220", "deductions.12"),
        _acct("5221", "schedule_k.10"),
        _acct("5222", "deductions.20", other_deduction_label="Vehicle expenses"),
        _acct("5223", "deductions.15"),
        _acct("5299", "excluded"),
    ]
    accounts: dict[str, AccountTaxMap] = {a.number: a for a in account_list}

    third = Fraction(1, 3)
    members = (
        MemberConfig(
            id="alice",
            name="Alice Member",
            capital_account="3110",
            distribution_account="3210",
            profit_share=third,
            loss_share=third,
            capital_share=third,
            resident_state="CA",
            opening_capital=opening_by_id.get("alice", {}),
        ),
        MemberConfig(
            id="bob",
            name="Bob Member",
            capital_account="3120",
            distribution_account="3220",
            profit_share=third,
            loss_share=third,
            capital_share=third,
            resident_state="CA",
            opening_capital=opening_by_id.get("bob", {}),
        ),
        MemberConfig(
            id="carol",
            name="Carol Member",
            capital_account="3130",
            distribution_account="3230",
            profit_share=third,
            loss_share=third,
            capital_share=third,
            resident_state="CA",
            opening_capital=opening_by_id.get("carol", {}),
        ),
    )

    config = TaxConfig(
        entity=EntityConfig(
            structure="partnership",
            method="accrual",
            states=states,
            active_business=active_business,
            business_start_date=dt.date(2026, 7, 27),
            state_of_formation="DE",
        ),
        members=members,
        accounts=accounts,
    )
    validate_tax_config(config, chart)
    return config


def _line_by_code(lines: Sequence[LineAmount], code: str) -> LineAmount:
    for line in lines:
        if line.code == code:
            return line
    raise KeyError(code)


def _ca_line_by_code(lines: Sequence[CaScheduleKLine], code: str) -> CaScheduleKLine:
    for line in lines:
        if line.code == code:
            return line
    raise KeyError(code)


def _sched_l_by_code(
    lines: Sequence[tuple[str, str, Decimal, Decimal]], code: str
) -> tuple[str, str, Decimal, Decimal]:
    for line in lines:
        if line[0] == code:
            return line
    raise KeyError(code)


def _build_tb(rows: Sequence[GLRow], tax_year: TaxYear, fy: FiscalYear) -> TrialBalance:
    return trial_balance(rows, _chart_index(), tax_year, fy)


def _base_2026_rows(index: AccountIndex) -> list[GLRow]:
    """3 members contribute $900 each, $10 interest, $300 R&D tools, $100 meals."""
    return [
        *_je(
            index,
            "JV-001",
            dt.date(2026, 8, 1),
            [
                ("1111", Decimal("2700.00"), Decimal("0.00")),
                ("3110", Decimal("0.00"), Decimal("900.00")),
                ("3120", Decimal("0.00"), Decimal("900.00")),
                ("3130", Decimal("0.00"), Decimal("900.00")),
            ],
        ),
        *_je(
            index,
            "JV-002",
            dt.date(2026, 9, 1),
            [
                ("1111", Decimal("10.00"), Decimal("0.00")),
                ("4210", Decimal("0.00"), Decimal("10.00")),
            ],
        ),
        *_je(
            index,
            "JV-003",
            dt.date(2026, 10, 1),
            [
                ("5219", Decimal("300.00"), Decimal("0.00")),
                ("1111", Decimal("0.00"), Decimal("300.00")),
            ],
        ),
        *_je(
            index,
            "JV-004",
            dt.date(2026, 11, 1),
            [
                ("5207", Decimal("100.00"), Decimal("0.00")),
                ("1111", Decimal("0.00"), Decimal("100.00")),
            ],
        ),
    ]


def test_allocate_cents_negative_thirds_sums_exact() -> None:
    shares = [Fraction(1, 3)] * 3
    assert allocate_cents(Decimal("-100.00"), shares) == (
        Decimal("-33.34"),
        Decimal("-33.33"),
        Decimal("-33.33"),
    )
    assert allocate_cents(Decimal("100.00"), shares) == (
        Decimal("33.34"),
        Decimal("33.33"),
        Decimal("33.33"),
    )
    assert allocate_cents(Decimal("0.00"), shares) == (
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
    )


def test_allocate_cents_rejects_bad_shares() -> None:
    with pytest.raises(TaxError, match="sum to 1"):
        allocate_cents(Decimal("100.00"), [Fraction(1, 2), Fraction(1, 3)])
    with pytest.raises(TaxError, match="sum to 1"):
        allocate_cents(Decimal("100.00"), [])


def test_compute_federal_1065_with_meals_and_interest() -> None:
    index = _chart_index()
    tax_year = TaxYear(2026)
    tb = _build_tb(_base_2026_rows(index), tax_year, _FY2026)
    config = _base_config()

    result = compute_tax_return(tb, config, tax_year)

    assert result.book_net_income == Decimal("-390.00")

    # Form 1065 Page 1
    assert _line_by_code(result.federal_page1, "20").amount == Decimal("350.00")
    assert _line_by_code(result.federal_page1, "22").amount == Decimal("350.00")
    assert _line_by_code(result.federal_page1, "23").amount == Decimal("-350.00")
    assert sum((item.amount for item in result.other_deductions), Decimal("0.00")) == Decimal("350.00")

    # Federal Schedule K
    assert _line_by_code(result.federal_schedule_k, "1").amount == Decimal("-350.00")
    assert _line_by_code(result.federal_schedule_k, "5").amount == Decimal("10.00")
    assert _line_by_code(result.federal_schedule_k, "18c").amount == Decimal("50.00")

    # Federal Schedule M-1: -390.00 + 50.00 == -340.00
    assert _line_by_code(result.federal_m1, "1").amount == Decimal("-390.00")
    assert _line_by_code(result.federal_m1, "4b").amount == Decimal("50.00")
    assert _line_by_code(result.federal_m1, "9").amount == Decimal("-340.00")

    # Schedule L Ending Partners' Capital
    partners_capital_beg, partners_capital_end = _sched_l_by_code(result.schedule_l, "21")[2:]
    assert partners_capital_beg == Decimal("0.00")
    assert partners_capital_end == Decimal("2310.00")

    # Member K-1s sum to Schedule K on every line
    for k_line in result.federal_schedule_k:
        member_sum = sum(
            (_line_by_code(m.lines, k_line.code).amount for m in result.members),
            Decimal("0.00"),
        )
        assert member_sum == k_line.amount

    # Federal ending capital sums to Schedule L Ending Partners' Capital
    assert sum((m.federal_capital.ending for m in result.members), Decimal("0.00")) == Decimal("2310.00")


def test_compute_ca_disallowance_reconciles_m1_and_capital() -> None:
    index = _chart_index()
    tax_year = TaxYear(2026)
    rows = [
        *_base_2026_rows(index),
        *_je(
            index,
            "JV-005",
            dt.date(2026, 11, 15),
            [
                ("5212", Decimal("800.00"), Decimal("0.00")),
                ("1111", Decimal("0.00"), Decimal("800.00")),
            ],
        ),
    ]
    tb = _build_tb(rows, tax_year, _FY2026)
    config = _base_config(states=("CA",))

    result = compute_tax_return(tb, config, tax_year)

    assert result.book_net_income == Decimal("-1190.00")

    # Federal Page 1 & Schedule K
    assert _line_by_code(result.federal_page1, "14").amount == Decimal("800.00")
    assert _line_by_code(result.federal_schedule_k, "1").amount == Decimal("-1150.00")
    assert _line_by_code(result.federal_schedule_k, "18c").amount == Decimal("50.00")

    # California Schedule B & K (568)
    assert result.ca_schedule_b is not None
    assert result.ca_schedule_k is not None
    assert result.ca_m1 is not None
    assert result.ca_schedule_iw == Decimal("10.00")
    assert _line_by_code(result.ca_schedule_b, "14").amount == Decimal("0.00")
    assert _line_by_code(result.ca_schedule_b, "23").amount == Decimal("-350.00")

    ca_k1 = _ca_line_by_code(result.ca_schedule_k, "1")
    assert ca_k1.federal == Decimal("-1150.00")
    assert ca_k1.ca_adjustment == Decimal("800.00")
    assert ca_k1.ca_total == Decimal("-350.00")

    ca_k18c = _ca_line_by_code(result.ca_schedule_k, "18c")
    assert ca_k18c.federal == Decimal("50.00")
    assert ca_k18c.ca_adjustment == Decimal("800.00")
    assert ca_k18c.ca_total == Decimal("850.00")

    # CA M-1 reconciles to Book Net Income: -1190.00 + 850.00 == -340.00
    assert _line_by_code(result.ca_m1, "1").amount == Decimal("-1190.00")
    assert _line_by_code(result.ca_m1, "4b").amount == Decimal("850.00")
    assert _line_by_code(result.ca_m1, "9").amount == Decimal("-340.00")

    # CA K-1 sums equal CA Schedule K on all 3 columns
    for ca_line in result.ca_schedule_k:
        assert sum((_ca_line_by_code(m.ca_lines, ca_line.code).federal for m in result.members), Decimal("0.00")) == (
            ca_line.federal
        )
        assert (
            sum((_ca_line_by_code(m.ca_lines, ca_line.code).ca_adjustment for m in result.members), Decimal("0.00"))
            == ca_line.ca_adjustment
        )
        assert sum((_ca_line_by_code(m.ca_lines, ca_line.code).ca_total for m in result.members), Decimal("0.00")) == (
            ca_line.ca_total
        )

    # Ending capital matches Schedule L for both Federal and CA
    sched_l_end_capital = _sched_l_by_code(result.schedule_l, "21")[3]
    assert sched_l_end_capital == Decimal("1510.00")
    assert sum((m.federal_capital.ending for m in result.members), Decimal("0.00")) == sched_l_end_capital
    assert sum((m.ca_capital.ending for m in result.members), Decimal("0.00")) == sched_l_end_capital


def test_compute_without_ca_returns_none_for_ca_schedules() -> None:
    index = _chart_index()
    tax_year = TaxYear(2026)
    tb = _build_tb(_base_2026_rows(index), tax_year, _FY2026)
    config = _base_config(states=())

    result = compute_tax_return(tb, config, tax_year)

    assert result.ca_schedule_iw is None
    assert result.ca_schedule_b is None
    assert result.ca_schedule_k is None
    assert result.ca_m1 is None
    assert all(m.ca_lines == () for m in result.members)


def test_compute_refuses_excluded_account_with_period_activity() -> None:
    index = _chart_index()
    tax_year = TaxYear(2026)
    rows = [
        *_base_2026_rows(index),
        # $50 debit and $50 credit to 5299 UNCATEGORISED -> $0 closing, non-zero period activity
        *_je(
            index,
            "JV-UNC-1",
            dt.date(2026, 11, 20),
            [
                ("5299", Decimal("50.00"), Decimal("0.00")),
                ("1111", Decimal("0.00"), Decimal("50.00")),
            ],
        ),
        *_je(
            index,
            "JV-UNC-2",
            dt.date(2026, 11, 21),
            [
                ("1111", Decimal("50.00"), Decimal("0.00")),
                ("5299", Decimal("0.00"), Decimal("50.00")),
            ],
        ),
    ]
    tb = _build_tb(rows, tax_year, _FY2026)
    assert tb.closing("5299") == Decimal("0.00")

    with pytest.raises(TaxError, match="5299"):
        compute_tax_return(tb, _base_config(), tax_year)


def test_compute_refuses_inactive_business() -> None:
    index = _chart_index()
    tax_year = TaxYear(2026)
    tb = _build_tb(_base_2026_rows(index), tax_year, _FY2026)
    config = _base_config(active_business=False)

    with pytest.raises(TaxError, match="active_business"):
        compute_tax_return(tb, config, tax_year)


def test_compute_refuses_year2_without_opening_capital() -> None:
    index = _chart_index()
    # 2026 activity becomes prior_year_unclosed when computing 2027
    rows_2027 = [
        *_base_2026_rows(index),
        *_je(
            index,
            "JV-2027-001",
            dt.date(2027, 2, 1),
            [
                ("1111", Decimal("600.00"), Decimal("0.00")),
                ("4110", Decimal("0.00"), Decimal("600.00")),
            ],
        ),
    ]
    tax_year_2027 = TaxYear(2027)
    tb_2027 = _build_tb(rows_2027, tax_year_2027, _FY2027)
    assert tb_2027.prior_year_unclosed == Decimal("390.00")

    # Missing opening_capital[2027] must be refused
    with pytest.raises(TaxError, match="opening_capital"):
        compute_tax_return(tb_2027, _base_config(), tax_year_2027)

    # Compute 2026 first to get exact prior-year K-1 ending capital per member
    res_2026 = compute_tax_return(
        _build_tb(_base_2026_rows(index), TaxYear(2026), _FY2026), _base_config(), TaxYear(2026)
    )
    opening_2027 = {m.member_id: {2027: m.federal_capital.ending} for m in res_2026.members}

    # Mismatched opening_capital[2027] must be refused
    bad_opening = {
        "alice": {2027: opening_2027["alice"][2027] + Decimal("1.00")},
        "bob": {2027: opening_2027["bob"][2027]},
        "carol": {2027: opening_2027["carol"][2027]},
    }
    with pytest.raises(TaxError, match="opening_capital"):
        compute_tax_return(tb_2027, _base_config(opening_capital=bad_opening), tax_year_2027)

    # Matching opening_capital[2027] succeeds and carries forward exact beginning capital
    res_2027 = compute_tax_return(tb_2027, _base_config(opening_capital=opening_2027), tax_year_2027)
    for m_prev, m_curr in zip(res_2026.members, res_2027.members, strict=True):
        assert m_curr.federal_capital.beginning == m_prev.federal_capital.ending
        assert m_curr.federal_capital.contributed == Decimal("0.00")
        assert m_curr.federal_capital.net_income_loss == Decimal("200.00")
        assert m_curr.federal_capital.ending == m_prev.federal_capital.ending + Decimal("200.00")
    assert sum((m.federal_capital.ending for m in res_2027.members), Decimal("0.00")) == Decimal("2910.00")


def test_compute_odd_cent_meals_and_member_distributions_reconcile_exact() -> None:
    index = _chart_index()
    tax_year = TaxYear(2026)
    rows = [
        *_base_2026_rows(index),
        # Odd-cent meal: $33.33 -> 50% deductible = $16.67, nondeductible = $16.66
        *_je(
            index,
            "JV-MEAL",
            dt.date(2026, 11, 25),
            [
                ("5207", Decimal("33.33"), Decimal("0.00")),
                ("1111", Decimal("0.00"), Decimal("33.33")),
            ],
        ),
        # Unequal member distributions: Alice $100, Bob $50, Carol $0
        *_je(
            index,
            "JV-DIST",
            dt.date(2026, 12, 1),
            [
                ("3210", Decimal("100.00"), Decimal("0.00")),
                ("3220", Decimal("50.00"), Decimal("0.00")),
                ("1111", Decimal("0.00"), Decimal("150.00")),
            ],
        ),
    ]
    tb = _build_tb(rows, tax_year, _FY2026)
    result = compute_tax_return(tb, _base_config(), tax_year)

    # Total meals = $133.33 -> 50% deductible = $66.67, nondeductible = $66.66
    assert _line_by_code(result.federal_page1, "20").amount == Decimal("366.67")
    assert _line_by_code(result.federal_schedule_k, "18c").amount == Decimal("66.66")
    assert _line_by_code(result.federal_schedule_k, "19a").amount == Decimal("150.00")

    # Member K-1 Line 19a reflects actual per-member distributions
    by_id = {m.member_id: m for m in result.members}
    assert _line_by_code(by_id["alice"].lines, "19a").amount == Decimal("100.00")
    assert _line_by_code(by_id["bob"].lines, "19a").amount == Decimal("50.00")
    assert _line_by_code(by_id["carol"].lines, "19a").amount == Decimal("0.00")
    assert by_id["alice"].federal_capital.distributions == Decimal("100.00")
    assert by_id["bob"].federal_capital.distributions == Decimal("50.00")
    assert by_id["carol"].federal_capital.distributions == Decimal("0.00")

    sched_l_end_capital = _sched_l_by_code(result.schedule_l, "21")[3]
    assert sum((m.federal_capital.ending for m in result.members), Decimal("0.00")) == sched_l_end_capital
    assert sum((m.ca_capital.ending for m in result.members), Decimal("0.00")) == sched_l_end_capital


def test_compute_schedule_l_accumulated_depreciation_and_section_1231_loss() -> None:
    index = _chart_index()
    tax_year = TaxYear(2026)
    rows = [
        *_base_2026_rows(index),
        # Fixed asset $500, accumulated depreciation $100, depreciation expense $100
        *_je(
            index,
            "JV-FA",
            dt.date(2026, 9, 15),
            [
                ("1210", Decimal("500.00"), Decimal("0.00")),
                ("1111", Decimal("0.00"), Decimal("500.00")),
            ],
        ),
        *_je(
            index,
            "JV-DEPR",
            dt.date(2026, 12, 31),
            [
                ("5203", Decimal("100.00"), Decimal("0.00")),
                ("1230", Decimal("0.00"), Decimal("100.00")),
            ],
        ),
        # Section 1231 loss of $200 on 5221
        *_je(
            index,
            "JV-1231",
            dt.date(2026, 12, 31),
            [
                ("5221", Decimal("200.00"), Decimal("0.00")),
                ("1111", Decimal("0.00"), Decimal("200.00")),
            ],
        ),
    ]
    tb = _build_tb(rows, tax_year, _FY2026)
    result = compute_tax_return(tb, _base_config(), tax_year)

    assert _line_by_code(result.federal_page1, "16").amount == Decimal("100.00")
    assert _line_by_code(result.federal_schedule_k, "10").amount == Decimal("-200.00")
    assert _sched_l_by_code(result.schedule_l, "9a")[3] == Decimal("500.00")
    assert _sched_l_by_code(result.schedule_l, "9b")[3] == Decimal("100.00")
    assert _sched_l_by_code(result.schedule_l, "14")[3] == _sched_l_by_code(result.schedule_l, "22")[3]
    assert result.ca_schedule_iw == Decimal("10.00")
