"""Reading the ledger: parsing GL Entries exactly, and refusing accounts the chart does not know."""

import dataclasses
import datetime as dt
from decimal import Decimal
from typing import Any

import pytest

from runningtab.chart import load_chart
from runningtab.period import PeriodError
from runningtab.period.ledger import GL_FIELDS, index_accounts, read_fiscal_years, read_gl, require_known_accounts
from tests.conftest import EXAMPLE_BOOKS, PERIOD_ABBR, _period_gl, period_gl_rows


def test_amounts_parse_exactly():
    rows = period_gl_rows()
    assert all(isinstance(r.debit, Decimal) and isinstance(r.credit, Decimal) for r in rows)
    assert sum((r.net for r in rows), Decimal(0)) == 0


def test_the_opening_entry_is_marked():
    assert [r.is_opening for r in period_gl_rows() if r.posting_date == dt.date(2025, 3, 1)] == [True, True]


def test_a_part_payment_points_at_its_invoice():
    payment = [r for r in period_gl_rows() if r.posting_date == dt.date(2026, 8, 1) and r.party]
    assert payment[0].against_voucher_type == "Journal Entry"
    assert payment[0].against_voucher


def test_every_captured_account_is_in_the_chart():
    require_known_accounts(period_gl_rows(), index_accounts(load_chart(EXAMPLE_BOOKS.chart_path), PERIOD_ABBR))


def test_an_account_the_chart_does_not_know_is_refused_by_name():
    rows = period_gl_rows()
    stray = [
        dataclasses.replace(rows[0], account="9999 - Made In The UI - X"),
        dataclasses.replace(rows[1], account="Another - X"),
    ]
    with pytest.raises(
        PeriodError, match=r"9999 - Made In The UI - X.*Another - X|Another - X.*9999 - Made In The UI - X"
    ):
        require_known_accounts([*rows, *stray], index_accounts(load_chart(EXAMPLE_BOOKS.chart_path), PERIOD_ABBR))


class _Recorder:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows, self.calls = rows, []

    def iter_all(self, doctype: str, **kwargs: Any) -> Any:
        self.calls.append((doctype, kwargs))
        return iter(self.rows)

    def get(self, doctype: str, name: str) -> Any:
        raise NotImplementedError("read_gl never calls get()")


def test_the_read_asks_for_live_rows_through_the_quarter_end_and_sorts_them():
    raw = list(reversed(_period_gl()["rows"]))
    client = _Recorder(raw)
    rows = read_gl(client, "Transpire", dt.date(2026, 9, 30))
    doctype, kwargs = client.calls[0]
    assert doctype == "GL Entry"
    assert kwargs["fields"] == GL_FIELDS
    assert ["is_cancelled", "=", 0] in kwargs["filters"]
    assert ["posting_date", "<=", "2026-09-30"] in kwargs["filters"]
    assert ["company", "=", "Transpire"] in kwargs["filters"]
    assert kwargs["order_by"] == "posting_date asc, name asc"
    assert rows == sorted(rows, key=lambda r: (r.posting_date, r.voucher_type, r.voucher_no, r.name))


def test_a_duplicate_gl_entry_name_is_refused_by_name():
    raw = list(_period_gl()["rows"])
    dup = dict(raw[0])
    client = _Recorder([*raw, dup])
    with pytest.raises(PeriodError, match=raw[0]["name"]):
        read_gl(client, "Transpire", dt.date(2026, 9, 30))


@pytest.mark.parametrize("field", ["voucher_type", "voucher_no"])
def test_a_row_with_no_voucher_is_refused_by_name(field):
    raw = list(_period_gl()["rows"])
    broken = dict(raw[0])
    broken[field] = ""
    broken["name"] = "no-voucher-row"
    client = _Recorder([*raw[1:], broken])
    with pytest.raises(PeriodError, match="no-voucher-row"):
        read_gl(client, "Transpire", dt.date(2026, 9, 30))


class _FiscalYearReader:
    """A site's Fiscal Years as API v2 lists them: the years, and with `companies.company` asked for, a row per child row.

    A year with no `companies` rows comes back from a joined read as one row
    with a null company, or not at all when `drop_childless` says the site's
    join drops it; which one a real site does is not known.
    """

    def __init__(
        self, listing: list[dict[str, Any]], companies: dict[str, tuple[str, ...]], *, drop_childless: bool = False
    ) -> None:
        self.listing = listing
        self.companies = companies
        self.drop_childless = drop_childless
        self.get_calls: list[tuple[str, str]] = []
        self.list_calls: list[dict[str, Any]] = []

    def iter_all(self, doctype: str, **kwargs: Any) -> Any:
        assert doctype == "Fiscal Year"
        self.list_calls.append(kwargs)
        if "companies.company" not in kwargs["fields"]:
            return iter(self.listing)
        assert "name as year" in kwargs["fields"], "the child's name would replace the year's"
        rows: list[dict[str, Any]] = []
        for year in self.listing:
            named = self.companies.get(year["name"], ())
            if not named and not self.drop_childless:
                rows.append({"year": year["name"], "company": None})
            rows.extend({"year": year["name"], "company": company} for company in named)
        return iter(rows)

    def get(self, doctype: str, name: str) -> Any:
        self.get_calls.append((doctype, name))
        raise AssertionError("read_fiscal_years reads the years' companies in one listing")


def _fy_row(name: str, start: str, end: str) -> dict[str, Any]:
    return {"name": name, "year_start_date": start, "year_end_date": end}


@pytest.mark.parametrize("drop_childless", [False, True])
def test_a_year_restricted_to_another_company_is_excluded_an_unrestricted_one_is_kept(drop_childless):
    listing = [_fy_row("2026", "2026-01-01", "2026-12-31"), _fy_row("2025", "2025-01-01", "2025-12-31")]
    # An empty companies table means the year applies to every company -- not
    # "no company at all" -- whether the join returns it as a null row or drops it.
    client = _FiscalYearReader(listing, {"2026": ("Other Co",)}, drop_childless=drop_childless)
    years = read_fiscal_years(client, "Transpire")
    assert [y.name for y in years] == ["2025"]


def test_a_year_naming_this_company_among_several_is_kept():
    listing = [_fy_row("2026", "2026-01-01", "2026-12-31")]
    client = _FiscalYearReader(listing, {"2026": ("Other Co", "Transpire")})
    years = read_fiscal_years(client, "Transpire")
    assert [y.name for y in years] == ["2026"]


def test_a_year_created_for_another_company_mid_read_is_not_taken_as_unrestricted():
    class _YearAppearsLate(_FiscalYearReader):
        """The plain listing pages lazily, as the real client's does.

        Another company's year is created after the companies were read, so
        a listing still being consumed then would show it with no company.
        """

        def iter_all(self, doctype: str, **kwargs: Any) -> Any:
            if "companies.company" in kwargs["fields"]:
                return super().iter_all(doctype, **kwargs)
            self.list_calls.append(kwargs)
            return self._years()

        def _years(self) -> Any:
            yield from self.listing
            if len(self.list_calls) > 1:
                yield _fy_row("2027", "2027-01-01", "2027-12-31")

    client = _YearAppearsLate([_fy_row("2026", "2026-01-01", "2026-12-31")], {})
    years = read_fiscal_years(client, "Transpire")
    assert [y.name for y in years] == ["2026"]


@pytest.mark.parametrize("drop_childless", [False, True])
def test_the_years_companies_are_read_in_one_listing_with_no_get_per_year(drop_childless):
    listing = [_fy_row(str(year), f"{year}-01-01", f"{year}-12-31") for year in range(2020, 2027)]
    client = _FiscalYearReader(listing, {"2021": ("Other Co",), "2022": ("Transpire",)}, drop_childless=drop_childless)
    years = read_fiscal_years(client, "Transpire")
    assert [y.name for y in years] == ["2020", "2022", "2023", "2024", "2025", "2026"]
    assert client.get_calls == []
    # The years themselves, and one joined read of their companies.
    assert [call["fields"] for call in client.list_calls] == [
        ["name", "year_start_date", "year_end_date"],
        ["name as year", "companies.company"],
    ]
