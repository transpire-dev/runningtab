"""Tests for TaxYear and PeriodSpan generalization across runningtab.period."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from icedcoffee_sync.apply.model import DesiredAccount

from runningtab.period import PeriodError
from runningtab.period.balances import general_ledger_csv, trial_balance
from runningtab.period.crosscheck import read_trial_balance_report
from runningtab.period.ledger import GLRow, index_accounts
from runningtab.period.quarter import FiscalYear, PeriodSpan, Quarter, TaxYear, fiscal_year_for, resolve_tax_fiscal_year
from runningtab.period.readiness import draft_blockers, suspense_blockers, unreconciled_blockers


def _gl(
    name: str,
    posting_date: dt.date,
    account: str,
    debit: Decimal,
    credit: Decimal,
    voucher_no: str = "JV-1",
) -> GLRow:
    return GLRow(
        name=name,
        posting_date=posting_date,
        account=account,
        party_type=None,
        party=None,
        debit=debit,
        credit=credit,
        voucher_type="Journal Entry",
        voucher_no=voucher_no,
        against_voucher_type=None,
        against_voucher=None,
        due_date=None,
        remarks="",
        is_opening=False,
    )


def test_tax_year_full_and_partial():
    full = TaxYear(2026)
    assert (full.start, full.end, full.label, full.is_partial) == (
        dt.date(2026, 1, 1),
        dt.date(2026, 12, 31),
        "2026",
        False,
    )
    assert not full.has_ended(dt.date(2026, 12, 31))
    assert full.has_ended(dt.date(2027, 1, 1))

    ytd = TaxYear(2026, as_of=dt.date(2026, 12, 10))
    assert (ytd.start, ytd.end, ytd.label, ytd.is_partial) == (
        dt.date(2026, 1, 1),
        dt.date(2026, 12, 10),
        "2026",
        True,
    )
    assert not ytd.has_ended(dt.date(2026, 12, 10))
    assert ytd.has_ended(dt.date(2026, 12, 11))

    dec31 = TaxYear.parse(2026, as_of=dt.date(2026, 12, 31))
    assert dec31.end == dt.date(2026, 12, 31)
    assert not dec31.is_partial

    with pytest.raises(PeriodError):
        TaxYear(2026, as_of=dt.date(2025, 12, 31))
    with pytest.raises(PeriodError):
        TaxYear(2026, as_of=dt.date(2027, 1, 1))


def test_resolve_short_first_fiscal_year() -> None:
    short_fy = FiscalYear("2026", dt.date(2026, 9, 1), dt.date(2026, 12, 31))
    next_fy = FiscalYear("2027", dt.date(2027, 1, 1), dt.date(2027, 12, 31))

    resolved_ty, fy = resolve_tax_fiscal_year(TaxYear(2026, as_of=dt.date(2026, 12, 10)), [short_fy, next_fy])
    assert fy == short_fy
    assert resolved_ty.start == dt.date(2026, 9, 1)
    assert resolved_ty.end == dt.date(2026, 12, 10)
    assert resolved_ty.is_partial

    # Full-year FY still resolves without changing start
    full_ty, fy2 = resolve_tax_fiscal_year(TaxYear(2027), [short_fy, next_fy])
    assert fy2 == next_fy
    assert full_ty.start == dt.date(2027, 1, 1)

    # Split across two FYs inside the same year is still refused
    split = [
        FiscalYear("2026-H1", dt.date(2026, 1, 1), dt.date(2026, 6, 30)),
        FiscalYear("2026-H2", dt.date(2026, 7, 1), dt.date(2026, 12, 31)),
    ]
    with pytest.raises(PeriodError, match="does not fall within a single Fiscal Year"):
        resolve_tax_fiscal_year(TaxYear(2026), split)
    with pytest.raises(PeriodError):
        TaxYear(0)
    with pytest.raises(PeriodError):
        TaxYear(10000)


def test_quarter_and_tax_year_satisfy_period_span():
    q: PeriodSpan = Quarter.parse("2026Q3")
    ty: PeriodSpan = TaxYear(2026)
    assert q.label == "2026Q3"
    assert ty.label == "2026"


def test_trial_balance_accepts_tax_year():
    chart = (
        DesiredAccount(
            number="1111",
            name="Checking",
            parent_number="1110",
            is_group=False,
            root_type="Asset",
            account_type="Bank",
        ),
        DesiredAccount(number="5219", name="R&D Tools", parent_number="5200", is_group=False, root_type="Expense"),
    )
    index = index_accounts(chart, "T")
    fy = FiscalYear("2026", dt.date(2026, 1, 1), dt.date(2026, 12, 31))
    ty = TaxYear(2026)
    assert fiscal_year_for(ty, [fy]) == fy
    rows = (
        _gl("GL-1", dt.date(2026, 8, 1), "5219 - R&D Tools - T", Decimal("200.00"), Decimal("0.00")),
        _gl("GL-2", dt.date(2026, 8, 1), "1111 - Checking - T", Decimal("0.00"), Decimal("200.00")),
    )
    tb = trial_balance(rows, index, ty, fy)
    assert tb.closing("5219") == Decimal("200.00")
    assert tb.opening("5219") == Decimal("0.00")
    gl_csv = general_ledger_csv(rows, index, ty).decode("utf-8")
    assert "GL-1" in gl_csv


def test_partial_tax_year_refuses_entries_after_as_of():
    chart = (
        DesiredAccount(
            number="1111",
            name="Checking",
            parent_number="1110",
            is_group=False,
            root_type="Asset",
            account_type="Bank",
        ),
        DesiredAccount(number="5219", name="R&D Tools", parent_number="5200", is_group=False, root_type="Expense"),
    )
    index = index_accounts(chart, "T")
    fy = FiscalYear("2026", dt.date(2026, 1, 1), dt.date(2026, 12, 31))
    ytd = TaxYear(2026, as_of=dt.date(2026, 12, 10))
    rows = (
        _gl("GL-1", dt.date(2026, 12, 11), "5219 - R&D Tools - T", Decimal("200.00"), Decimal("0.00")),
        _gl("GL-2", dt.date(2026, 12, 11), "1111 - Checking - T", Decimal("0.00"), Decimal("200.00")),
    )
    with pytest.raises(PeriodError, match=r"after 2026 ends"):
        trial_balance(rows, index, ytd, fy)


def test_crosscheck_and_readiness_accept_tax_year():
    ty = TaxYear(2026, as_of=dt.date(2026, 12, 10))
    fy = FiscalYear("2026", dt.date(2026, 1, 1), dt.date(2026, 12, 31))

    class _FakeClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Any]] = []

        def call(self, dotted_path: str, params: dict[str, Any] | None = None) -> Any:
            self.calls.append((dotted_path, params))
            return {"result": []}

        def iter_all(self, doctype: str, **kwargs: Any) -> Any:
            self.calls.append((doctype, kwargs))
            if doctype == "Bank Transaction":
                return iter([{"name": "BT-1", "date": "2026-11-01", "unallocated_amount": 10.0}])
            if doctype == "Journal Entry":
                return iter([{"name": "JV-1", "posting_date": "2026-11-02"}])
            return iter([])

    client = _FakeClient()
    assert read_trial_balance_report(client, "Transpire", fy, ty) == []
    tb_call = client.calls[0]
    assert tb_call[1]["filters"]["from_date"] == "2026-01-01"
    assert tb_call[1]["filters"]["to_date"] == "2026-12-10"

    suspense_row = _gl("GL-9", dt.date(2026, 11, 5), "5299 - Suspense - T", Decimal("15.00"), Decimal("0.00"), "JV-9")
    assert len(suspense_blockers([suspense_row], "5299 - Suspense - T", ty)) == 1
    assert len(unreconciled_blockers(client, "Transpire", ty)) == 1
    assert len(draft_blockers(client, "Transpire", ty)) == 1
