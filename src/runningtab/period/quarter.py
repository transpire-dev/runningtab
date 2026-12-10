"""Calendar quarters, and the ERPNext Fiscal Year each must sit inside."""

from __future__ import annotations

import dataclasses
import datetime as dt
import re
from collections.abc import Sequence
from typing import Protocol

from runningtab.period import PeriodError

_QUARTER = re.compile(r"(?P<year>\d{4})Q(?P<number>[1-4])")


class PeriodSpan(Protocol):
    """A named inclusive date span `[start, end]` that balances and readiness checks operate on."""

    @property
    def start(self) -> dt.date: ...

    @property
    def end(self) -> dt.date: ...

    @property
    def label(self) -> str: ...


@dataclasses.dataclass(frozen=True, order=True)
class Quarter:
    """One calendar quarter, named the way the command line takes it: `2026Q3`."""

    year: int
    number: int

    @classmethod
    def parse(cls, text: str) -> Quarter:
        # `\d{4}` matches "0000"; `dt.date`'s minimum year is 1, so "0000Q1"
        # parsed clean and only failed later, with a bare ValueError, the
        # first time something touched `.start` or `.end`.
        match = _QUARTER.fullmatch(text)
        if match is None or int(match["year"]) < 1:
            raise PeriodError(f"{text!r} is not a quarter; write it as YYYYQn, e.g. 2026Q3")
        return cls(int(match["year"]), int(match["number"]))

    @classmethod
    def containing(cls, date: dt.date) -> Quarter:
        """The quarter `date` falls in."""
        return cls(date.year, (date.month - 1) // 3 + 1)

    @property
    def previous(self) -> Quarter:
        """The quarter just before this one."""
        if self.number == 1:
            return Quarter(self.year - 1, 4)
        return Quarter(self.year, self.number - 1)

    @property
    def label(self) -> str:
        return f"{self.year}Q{self.number}"

    @property
    def start(self) -> dt.date:
        return dt.date(self.year, 3 * self.number - 2, 1)

    @property
    def end(self) -> dt.date:
        if self.number == 4:
            return dt.date(self.year, 12, 31)
        return dt.date(self.year, 3 * self.number + 1, 1) - dt.timedelta(days=1)

    def has_ended(self, today: dt.date) -> bool:
        return today > self.end


@dataclasses.dataclass(frozen=True)
class TaxYear:
    """One calendar tax year, optionally bounded by a short first-year `start_date` or `as_of` cutoff."""

    year: int
    as_of: dt.date | None = None
    start_date: dt.date | None = None

    def __post_init__(self) -> None:
        if isinstance(self.year, bool) or self.year < 1 or self.year > dt.MAXYEAR:
            raise PeriodError(f"invalid tax year {self.year!r}: year must be between 1 and {dt.MAXYEAR}")
        year_start = dt.date(self.year, 1, 1)
        year_end = dt.date(self.year, 12, 31)
        if self.as_of is not None and not (year_start <= self.as_of <= year_end):
            raise PeriodError(
                f"as_of date {self.as_of.isoformat()} is outside tax year {self.year} "
                f"({year_start.isoformat()}..{year_end.isoformat()})"
            )
        if self.start_date is not None and not (year_start <= self.start_date <= self.end):
            raise PeriodError(
                f"start_date {self.start_date.isoformat()} is outside tax year {self.year} "
                f"({year_start.isoformat()}..{self.end.isoformat()})"
            )

    @classmethod
    def parse(cls, year: int, as_of: dt.date | None = None) -> TaxYear:
        """Construct and validate a `TaxYear` for `year` and optional `as_of` date."""
        return cls(year=year, as_of=as_of)

    @property
    def label(self) -> str:
        return str(self.year)

    @property
    def start(self) -> dt.date:
        return self.start_date if self.start_date is not None else dt.date(self.year, 1, 1)

    @property
    def end(self) -> dt.date:
        return self.as_of if self.as_of is not None else dt.date(self.year, 12, 31)

    @property
    def is_partial(self) -> bool:
        return self.end < dt.date(self.year, 12, 31)

    def has_ended(self, today: dt.date) -> bool:
        return today > self.end


@dataclasses.dataclass(frozen=True)
class FiscalYear:
    """An ERPNext Fiscal Year: P&L accounts reset at its start."""

    name: str
    start: dt.date
    end: dt.date


def fiscal_year_for(span: PeriodSpan, years: Sequence[FiscalYear]) -> FiscalYear:
    """The one Fiscal Year that wholly contains `span`.

    Refuses a span no year holds, one split across two, and more than one
    candidate -- the opening balance of every P&L account depends on the
    answer, so it is never guessed.
    """
    holding = [y for y in years if y.start <= span.start and span.end <= y.end]
    if len(holding) == 1:
        return holding[0]
    if len(holding) > 1:
        names = ", ".join(sorted(y.name for y in holding))
        raise PeriodError(f"{span.label} sits in more than one ERPNext Fiscal Year: {names}")
    touching = [y for y in years if y.start <= span.end and span.start <= y.end]
    if touching:
        raise PeriodError(
            f"{span.label} does not fall within a single Fiscal Year; it spans "
            f"{', '.join(sorted(y.name for y in touching))}"
        )
    raise PeriodError(f"{span.label}: no ERPNext Fiscal Year covers it; create one first")


def resolve_tax_fiscal_year(tax_year: TaxYear, years: Sequence[FiscalYear]) -> tuple[TaxYear, FiscalYear]:
    """Resolve the ERPNext Fiscal Year for `tax_year`, supporting a short first fiscal year.

    A newly formed entity's first ERPNext Fiscal Year often starts mid-year
    (e.g. `2026-09-01`..`2026-12-31`). When exactly one Fiscal Year touches
    `tax_year`, starts inside `tax_year`, and covers through `tax_year.end`,
    the returned `TaxYear` is bounded to that Fiscal Year's start date.
    """
    try:
        return tax_year, fiscal_year_for(tax_year, years)
    except PeriodError:
        touching = [y for y in years if y.start <= tax_year.end and tax_year.start <= y.end]
        if len(touching) == 1:
            fy = touching[0]
            if tax_year.start < fy.start <= tax_year.end and tax_year.end <= fy.end:
                return TaxYear(tax_year.year, as_of=tax_year.as_of, start_date=fy.start), fy
        raise
