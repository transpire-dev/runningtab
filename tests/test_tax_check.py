"""Year-end tax readiness audit (`runningtab.tax.check`) tests."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest

from runningtab.chart import ChartEntry, load_chart_entries, parse_chart_entries, pending_resolution_account
from runningtab.period import PeriodError
from runningtab.period.balances import TrialBalance, trial_balance
from runningtab.period.ledger import AccountIndex, GLRow, index_accounts
from runningtab.period.quarter import FiscalYear, TaxYear
from runningtab.tax.check import TaxCheckReport, TaxFinding, run_tax_check
from runningtab.tax.config import (
    AccountTaxMap,
    EntityConfig,
    MemberConfig,
    TaxConfig,
    validate_tax_config,
)
from tests.conftest import EXAMPLE_BOOKS, PERIOD_ABBR

_FY2026 = FiscalYear("2026", dt.date(2026, 1, 1), dt.date(2026, 12, 31))
_TAX_YEAR = TaxYear(2026)
_COMPANY = "Transpire"

_OPS = {
    "=": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    "in": lambda a, b: a in b,
}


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
    *,
    voucher_type: str = "Journal Entry",
    is_opening: bool = False,
) -> list[GLRow]:
    rows: list[GLRow] = []
    for idx, (number, debit, credit) in enumerate(legs, start=1):
        rows.append(
            GLRow(
                name=f"GLE-{voucher_no}-{idx}",
                posting_date=posting_date,
                voucher_type=voucher_type,
                voucher_no=voucher_no,
                account=_acct_name(index, number),
                debit=debit,
                credit=credit,
                is_opening=is_opening,
                party_type=None,
                party=None,
                against_voucher_type=None,
                against_voucher=None,
                due_date=None,
                remarks="",
            )
        )
    return rows


def _example_config(
    chart_entries: Sequence[ChartEntry],
    *,
    member_names: tuple[str, str, str] = ("Alice Member", "Bob Member", "Carol Member"),
    resident_states: tuple[str, str, str] = ("CA", "CA", "CA"),
    states: tuple[str, ...] = ("CA",),
    extra_accounts: Sequence[AccountTaxMap] = (),
    account_overrides: dict[str, AccountTaxMap] | None = None,
) -> TaxConfig:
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

    base: list[AccountTaxMap] = [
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
        _acct("2210", "schedule_l.20", review_tags=("member_loan",)),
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
        _acct("5206", "deductions.20", other_deduction_label="Legal & accounting", review_tags=("org_startup_costs",)),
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
        ),
        _acct("5220", "deductions.12"),
        _acct("5221", "schedule_k.10"),
        _acct("5222", "deductions.20", other_deduction_label="Vehicle expenses"),
        _acct("5223", "deductions.15"),
        _acct("5299", "excluded"),
        *extra_accounts,
    ]
    accounts = {a.number: a for a in base}
    if account_overrides:
        accounts.update(account_overrides)

    third = Fraction(1, 3)
    members = (
        MemberConfig(
            id="member-1",
            name=member_names[0],
            capital_account="3110",
            distribution_account="3210",
            profit_share=third,
            loss_share=third,
            capital_share=third,
            resident_state=resident_states[0],
        ),
        MemberConfig(
            id="member-2",
            name=member_names[1],
            capital_account="3120",
            distribution_account="3220",
            profit_share=third,
            loss_share=third,
            capital_share=third,
            resident_state=resident_states[1],
        ),
        MemberConfig(
            id="member-3",
            name=member_names[2],
            capital_account="3130",
            distribution_account="3230",
            profit_share=third,
            loss_share=third,
            capital_share=third,
            resident_state=resident_states[2],
        ),
    )
    cfg = TaxConfig(
        entity=EntityConfig(
            structure="partnership",
            method="accrual",
            states=states,
            active_business=True,
            business_start_date=dt.date(2026, 7, 27),
            state_of_formation="DE",
        ),
        members=members,
        accounts=accounts,
    )
    validate_tax_config(cfg, [e.account for e in chart_entries])
    return cfg


def _tb_report_rows(tb: TrialBalance, index: AccountIndex) -> list[dict[str, Any]]:
    doc_by_number = {acct.number: doc_name for doc_name, acct in index.items()}
    rows: list[dict[str, Any]] = []
    for line in tb.lines:
        if not any((line.opening, line.period_debit, line.period_credit, line.closing)):
            continue
        open_dr = float(line.opening) if line.opening >= 0 else 0.0
        open_cr = float(-line.opening) if line.opening < 0 else 0.0
        close_dr = float(line.closing) if line.closing >= 0 else 0.0
        close_cr = float(-line.closing) if line.closing < 0 else 0.0
        rows.append({
            "account": doc_by_number[line.account.number],
            "acc_number": line.account.number,
            "is_group_account": 0,
            "opening_debit": open_dr,
            "opening_credit": open_cr,
            "debit": float(line.period_debit),
            "credit": float(line.period_credit),
            "closing_debit": close_dr,
            "closing_credit": close_cr,
        })
    rows.append({"account": "'Total'", "account_name": "'Total'"})
    return rows


class _FakeClient:
    """In-memory Frappe read-only double recording every ERPNext call."""

    def __init__(
        self,
        *,
        doctypes: dict[str, list[dict[str, Any]]] | None = None,
        tb_rows: list[dict[str, Any]] | None = None,
        closed_through: dt.date | None = dt.date(2026, 12, 31),
        include_lock_fields: bool = True,
    ) -> None:
        self._doctypes = doctypes or {}
        self._tb_rows = tb_rows if tb_rows is not None else []
        self._closed_through = closed_through
        self._include_lock_fields = include_lock_fields
        self.calls: list[tuple[str, Any]] = []

    def iter_all(self, doctype: str, **kwargs: Any) -> Any:
        self.calls.append(("iter_all", doctype))
        rows = self._doctypes.get(doctype, [])
        for field, op, value in kwargs.get("filters", []):
            rows = [r for r in rows if _OPS[op](r[field], value)]
        return iter(rows)

    def get(self, doctype: str, name: str) -> Any:
        self.calls.append(("get", (doctype, name)))
        assert doctype == "Company"
        if not self._include_lock_fields:
            return {"name": name}
        return {
            "name": name,
            "accounts_frozen_till_date": self._closed_through.isoformat() if self._closed_through else None,
            "role_allowed_for_frozen_entries": None,
        }

    def call(self, dotted_path: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append(("call", (dotted_path, (params or {}).get("report_name"))))
        assert dotted_path == "frappe.desk.query_report.run"
        assert params is not None and params["report_name"] == "Trial Balance"
        return {"result": self._tb_rows}


def test_check_clean_books_returns_ok_with_no_findings() -> None:
    entries = load_chart_entries(EXAMPLE_BOOKS.chart_path)
    index = index_accounts([e.account for e in entries], PERIOD_ABBR)
    config = _example_config(entries)
    rows = [
        *_je(
            index,
            "JV-1",
            dt.date(2026, 8, 1),
            [("1111", Decimal("1000.00"), Decimal("0.00")), ("4110", Decimal("0.00"), Decimal("1000.00"))],
        ),
        *_je(
            index,
            "JV-2",
            dt.date(2026, 8, 5),
            [("5110", Decimal("250.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("250.00"))],
        ),
    ]
    tb = trial_balance(rows, index, _TAX_YEAR, _FY2026)
    client = _FakeClient(tb_rows=_tb_report_rows(tb, index), closed_through=dt.date(2026, 12, 31))

    report = run_tax_check(
        tb=tb,
        config=config,
        chart_entries=entries,
        rows=rows,
        index=index,
        client=client,
        company=_COMPANY,
        fiscal_year=_FY2026,
        tax_year=_TAX_YEAR,
        today=dt.date(2026, 12, 10),
    )

    assert isinstance(report, TaxCheckReport)
    assert report.ok is True
    assert report.blockers == ()
    assert report.reviews == ()
    assert report.findings == ()
    # Only read-only ERPNext calls were issued.
    assert {c[0] for c in client.calls} == {"iter_all", "get", "call"}


def test_check_flags_all_blockers() -> None:
    entries = load_chart_entries(EXAMPLE_BOOKS.chart_path)
    index = index_accounts([e.account for e in entries], PERIOD_ABBR)
    config = _example_config(entries)
    pending = pending_resolution_account(entries)
    assert pending is not None

    rows = [
        *_je(
            index,
            "JV-SUSP",
            dt.date(2026, 8, 1),
            [("5299", Decimal("45.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("45.00"))],
        ),
        *_je(
            index,
            "JV-DISP",
            dt.date(2026, 8, 2),
            [(pending.number, Decimal("80.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("80.00"))],
        ),
        *_je(
            index,
            "JV-EXCL",
            dt.date(2026, 8, 3),
            [("1310", Decimal("120.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("120.00"))],
        ),
    ]
    tb = trial_balance(rows, index, _TAX_YEAR, _FY2026)

    tb_rows = _tb_report_rows(tb, index)
    for row in tb_rows:
        if row.get("acc_number") == "1111":
            row["closing_credit"] = float(row["closing_credit"]) + 10.0

    client = _FakeClient(
        doctypes={
            "Bank Transaction": [
                {"name": "BT-1", "company": _COMPANY, "docstatus": 1, "date": "2026-08-10", "unallocated_amount": 33.5},
            ],
            "Journal Entry": [
                {"name": "JV-DRAFT-1", "company": _COMPANY, "docstatus": 0, "posting_date": "2026-08-11"},
            ],
            "Purchase Invoice": [
                {"name": "PINV-DRAFT-1", "company": _COMPANY, "docstatus": 0, "posting_date": "2026-08-12"},
            ],
        },
        tb_rows=tb_rows,
        closed_through=dt.date(2026, 12, 31),
    )

    report = run_tax_check(
        tb=tb,
        config=config,
        chart_entries=entries,
        rows=rows,
        index=index,
        client=client,
        company=_COMPANY,
        fiscal_year=_FY2026,
        tax_year=_TAX_YEAR,
        today=dt.date(2026, 12, 10),
    )

    assert report.ok is False
    assert all(isinstance(f, TaxFinding) and f.severity == "blocker" for f in report.blockers)
    details = "\n".join(f.detail for f in report.blockers)
    assert "5299" in details or "suspense" in details.lower()
    assert pending.number in details
    assert "1310" in details
    assert "BT-1" in details
    assert "JV-DRAFT-1" in details
    assert "PINV-DRAFT-1" in details
    assert "1111" in details
    assert len(report.blockers) >= 6


def test_check_flags_fiscal_year_misalignment_and_period_closing_voucher() -> None:
    entries = load_chart_entries(EXAMPLE_BOOKS.chart_path)
    index = index_accounts([e.account for e in entries], PERIOD_ABBR)
    config = _example_config(entries)
    rows = _je(
        index,
        "JV-1",
        dt.date(2026, 8, 1),
        [("1111", Decimal("100.00"), Decimal("0.00")), ("4110", Decimal("0.00"), Decimal("100.00"))],
    )
    tb = trial_balance(rows, index, _TAX_YEAR, _FY2026)

    pcv_rows = [
        *rows,
        *_je(
            index,
            "PCV-2026",
            dt.date(2026, 12, 31),
            [("4110", Decimal("100.00"), Decimal("0.00")), ("3320", Decimal("0.00"), Decimal("100.00"))],
            voucher_type="Period Closing Voucher",
        ),
    ]
    bad_fy = FiscalYear("2026-2027", dt.date(2026, 4, 1), dt.date(2027, 3, 31))
    client = _FakeClient(tb_rows=_tb_report_rows(tb, index), closed_through=dt.date(2026, 12, 31))

    report = run_tax_check(
        tb=tb,
        config=config,
        chart_entries=entries,
        rows=pcv_rows,
        index=index,
        client=client,
        company=_COMPANY,
        fiscal_year=bad_fy,
        tax_year=_TAX_YEAR,
        today=dt.date(2026, 12, 10),
    )

    assert report.ok is False
    kinds = {f.kind for f in report.blockers}
    assert "fiscal_year" in kinds
    assert "period_closing_voucher" in kinds


def test_check_flags_all_review_items_without_blocking() -> None:
    # Add 5214 to a local chart copy so 5206 + 5214 org_startup_costs > $5,000 is exercised directly.
    base_chart_text = EXAMPLE_BOOKS.chart_path.read_text(encoding="utf-8")
    target_line = "    5212 State Taxes & Annual Fees\n"
    assert target_line in base_chart_text
    chart_text = base_chart_text.replace(
        target_line,
        target_line + "    5214 Formation & Filing Fees\n",
    )
    entries = parse_chart_entries(chart_text)
    index = index_accounts([e.account for e in entries], PERIOD_ABBR)
    config = _example_config(
        entries,
        member_names=("Member 1", "Bob Member", "Carol Member"),
        resident_states=("CA", "NY", "CA"),
        extra_accounts=(
            AccountTaxMap(
                number="5214",
                form1065="deductions.14",
                review_tags=("org_startup_costs",),
            ),
        ),
    )

    rows = [
        *_je(
            index,
            "JV-REV",
            dt.date(2026, 8, 1),
            [("1111", Decimal("25000.00"), Decimal("0.00")), ("4110", Decimal("0.00"), Decimal("25000.00"))],
        ),
        *_je(
            index,
            "JV-MEALS",
            dt.date(2026, 8, 2),
            [("5207", Decimal("200.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("200.00"))],
        ),
        *_je(
            index,
            "JV-LOAN",
            dt.date(2026, 8, 3),
            [("1111", Decimal("1500.00"), Decimal("0.00")), ("2210", Decimal("0.00"), Decimal("1500.00"))],
        ),
        *_je(
            index,
            "JV-FA",
            dt.date(2026, 8, 4),
            [("1210", Decimal("3000.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("3000.00"))],
        ),
        *_je(
            index,
            "JV-CTR",
            dt.date(2026, 8, 5),
            [("5120", Decimal("4000.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("4000.00"))],
        ),
        *_je(
            index,
            "JV-ORG1",
            dt.date(2026, 8, 6),
            [("5206", Decimal("3500.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("3500.00"))],
        ),
        *_je(
            index,
            "JV-ORG2",
            dt.date(2026, 8, 7),
            [("5214", Decimal("2000.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("2000.00"))],
        ),
        *_je(
            index,
            "JV-RD",
            dt.date(2026, 8, 8),
            [("5219", Decimal("1200.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("1200.00"))],
        ),
    ]
    tb = trial_balance(rows, index, _TAX_YEAR, _FY2026)
    client = _FakeClient(tb_rows=_tb_report_rows(tb, index), closed_through=dt.date(2026, 6, 30))

    report = run_tax_check(
        tb=tb,
        config=config,
        chart_entries=entries,
        rows=rows,
        index=index,
        client=client,
        company=_COMPANY,
        fiscal_year=_FY2026,
        tax_year=_TAX_YEAR,
        today=dt.date(2026, 12, 10),
    )

    assert report.ok is True
    assert report.blockers == ()
    assert len(report.reviews) == 9
    assert all(f.severity == "review" for f in report.reviews)

    by_kind = {f.kind: f.detail for f in report.reviews}
    assert "200.00" in by_kind["partial_deduction"]
    assert "100.00" in by_kind["partial_deduction"]
    assert "2210" in by_kind["member_loan"]
    assert "1210" in by_kind["fixed_assets_depreciation"] and "4562" in by_kind["fixed_assets_depreciation"]
    assert "5120" in by_kind["contractors"] and "1099-NEC" in by_kind["contractors"]
    assert "5500.00" in by_kind["org_startup_costs"] and "5,000" in by_kind["org_startup_costs"]
    assert "5219" in by_kind["domestic_rd"] and "174A" in by_kind["domestic_rd"]
    assert "2026Q3" in by_kind["unclosed_quarters"] and "2026Q4" in by_kind["unclosed_quarters"]
    assert "informational" in by_kind["unclosed_quarters"].lower()
    assert "3832" in by_kind["ca_nonresident_members"] and "NY" in by_kind["ca_nonresident_members"]
    assert "Member 1" in by_kind["placeholder_member_names"]


def test_check_unclosed_quarters_after_year_end_warns() -> None:
    entries = load_chart_entries(EXAMPLE_BOOKS.chart_path)
    index = index_accounts([e.account for e in entries], PERIOD_ABBR)
    config = _example_config(entries)
    rows = _je(
        index,
        "JV-1",
        dt.date(2026, 8, 1),
        [("1111", Decimal("100.00"), Decimal("0.00")), ("4110", Decimal("0.00"), Decimal("100.00"))],
    )
    tb = trial_balance(rows, index, _TAX_YEAR, _FY2026)
    client = _FakeClient(tb_rows=_tb_report_rows(tb, index), closed_through=dt.date(2026, 9, 30))

    report = run_tax_check(
        tb=tb,
        config=config,
        chart_entries=entries,
        rows=rows,
        index=index,
        client=client,
        company=_COMPANY,
        fiscal_year=_FY2026,
        tax_year=_TAX_YEAR,
        today=dt.date(2027, 2, 15),
    )

    assert report.ok is True
    assert len(report.reviews) == 1
    finding = report.reviews[0]
    assert finding.kind == "unclosed_quarters"
    assert "2026Q4" in finding.detail
    assert "2026Q3" not in finding.detail
    assert "warning" in finding.detail.lower()


def test_check_non_ca_member_ignored_when_ca_not_in_entity_states() -> None:
    entries = load_chart_entries(EXAMPLE_BOOKS.chart_path)
    index = index_accounts([e.account for e in entries], PERIOD_ABBR)
    config = _example_config(entries, states=(), resident_states=("DE", "NY", "TX"))
    rows = _je(
        index,
        "JV-1",
        dt.date(2026, 8, 1),
        [("1111", Decimal("100.00"), Decimal("0.00")), ("4110", Decimal("0.00"), Decimal("100.00"))],
    )
    tb = trial_balance(rows, index, _TAX_YEAR, _FY2026)
    client = _FakeClient(tb_rows=_tb_report_rows(tb, index), closed_through=dt.date(2026, 12, 31))

    report = run_tax_check(
        tb=tb,
        config=config,
        chart_entries=entries,
        rows=rows,
        index=index,
        client=client,
        company=_COMPANY,
        fiscal_year=_FY2026,
        tax_year=_TAX_YEAR,
        today=dt.date(2026, 12, 10),
    )

    assert report.ok is True
    assert report.reviews == ()


def test_check_ignores_cleared_prior_year_suspense() -> None:
    entries = load_chart_entries(EXAMPLE_BOOKS.chart_path)
    index = index_accounts([e.account for e in entries], PERIOD_ABBR)
    config = _example_config(entries)
    prior_suspense = _je(
        index,
        "JV-OLD",
        dt.date(2025, 12, 15),
        [("5299", Decimal("25.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("25.00"))],
    )
    clear_prior = _je(
        index,
        "JV-CLR",
        dt.date(2025, 12, 20),
        [("5110", Decimal("25.00"), Decimal("0.00")), ("5299", Decimal("0.00"), Decimal("25.00"))],
    )
    rows = [*prior_suspense, *clear_prior]
    tb = trial_balance(rows, index, _TAX_YEAR, _FY2026)
    client = _FakeClient(tb_rows=_tb_report_rows(tb, index), closed_through=dt.date(2026, 12, 31))

    report = run_tax_check(
        tb=tb,
        config=config,
        chart_entries=entries,
        rows=rows,
        index=index,
        client=client,
        company=_COMPANY,
        fiscal_year=_FY2026,
        tax_year=_TAX_YEAR,
        today=dt.date(2026, 12, 10),
    )

    assert report.ok is True
    assert report.blockers == ()


def test_check_org_startup_costs_below_and_approaching_threshold() -> None:
    entries = load_chart_entries(EXAMPLE_BOOKS.chart_path)
    index = index_accounts([e.account for e in entries], PERIOD_ABBR)
    config = _example_config(entries)

    rows_low = _je(
        index,
        "JV-ORG",
        dt.date(2026, 8, 1),
        [("5206", Decimal("1500.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("1500.00"))],
    )
    tb_low = trial_balance(rows_low, index, _TAX_YEAR, _FY2026)
    report_low = run_tax_check(
        tb=tb_low,
        config=config,
        chart_entries=entries,
        rows=rows_low,
        index=index,
        client=_FakeClient(tb_rows=_tb_report_rows(tb_low, index)),
        company=_COMPANY,
        fiscal_year=_FY2026,
        tax_year=_TAX_YEAR,
        today=dt.date(2026, 12, 10),
    )
    assert [f.kind for f in report_low.reviews] == ["org_startup_costs"]
    assert "1500.00" in report_low.reviews[0].detail
    assert "5,000" in report_low.reviews[0].detail

    rows_near = _je(
        index,
        "JV-ORG2",
        dt.date(2026, 8, 1),
        [("5206", Decimal("4500.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("4500.00"))],
    )
    tb_near = trial_balance(rows_near, index, _TAX_YEAR, _FY2026)
    report_near = run_tax_check(
        tb=tb_near,
        config=config,
        chart_entries=entries,
        rows=rows_near,
        index=index,
        client=_FakeClient(tb_rows=_tb_report_rows(tb_near, index)),
        company=_COMPANY,
        fiscal_year=_FY2026,
        tax_year=_TAX_YEAR,
        today=dt.date(2026, 12, 10),
    )
    assert "4500.00" in report_near.reviews[0].detail
    assert "approaches" in report_near.reviews[0].detail


def test_check_raises_period_error_when_company_missing_lock_fields() -> None:
    entries = load_chart_entries(EXAMPLE_BOOKS.chart_path)
    index = index_accounts([e.account for e in entries], PERIOD_ABBR)
    config = _example_config(entries)
    rows = _je(
        index,
        "JV-1",
        dt.date(2026, 8, 1),
        [("1111", Decimal("100.00"), Decimal("0.00")), ("4110", Decimal("0.00"), Decimal("100.00"))],
    )
    tb = trial_balance(rows, index, _TAX_YEAR, _FY2026)
    client = _FakeClient(tb_rows=_tb_report_rows(tb, index), include_lock_fields=False)

    with pytest.raises(PeriodError, match="Books Closed Through") as excinfo:
        run_tax_check(
            tb=tb,
            config=config,
            chart_entries=entries,
            rows=rows,
            index=index,
            client=client,
            company=_COMPANY,
            fiscal_year=_FY2026,
            tax_year=_TAX_YEAR,
            today=dt.date(2026, 12, 10),
        )
    assert "reader" in str(excinfo.value)
    assert "permlevel 1" in str(excinfo.value)
