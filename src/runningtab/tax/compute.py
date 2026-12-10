"""Federal Form 1065, California Form 568, K-1 allocation, and capital rollforward engine.

Every calculation uses cent-exact `Decimal` arithmetic (`ROUND_HALF_UP`) and
enforces four hard reconciliation invariants (Federal M-1, California M-1 and
`b + c == d`, K-1 sums == Schedule K, and ending capital sums == Schedule L
Partners' Capital), raising `TaxError` on any mismatch rather than emitting an
inconsistent worksheet.
"""

from __future__ import annotations

import dataclasses
from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

from runningtab.period.balances import AccountBalance, TrialBalance
from runningtab.period.quarter import TaxYear
from runningtab.tax import TaxError
from runningtab.tax.config import AccountTaxMap, MemberConfig, TaxConfig

_ZERO = Decimal("0.00")
_CENT = Decimal("0.01")
_HUNDRED = Decimal(100)

_PAGE1_INCOME_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("income.1a", "1a", "Gross receipts or sales"),
    ("income.1b", "1b", "Returns and allowances"),
    ("income.2", "2", "Cost of goods sold"),
    ("income.7", "7", "Other income (loss)"),
)

_PAGE1_DEDUCTION_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("deductions.9", "9", "Salaries and wages"),
    ("deductions.11", "11", "Repairs and maintenance"),
    ("deductions.12", "12", "Bad debts"),
    ("deductions.13", "13", "Rent"),
    ("deductions.14", "14", "Taxes and licenses"),
    ("deductions.15", "15", "Interest"),
    ("deductions.16", "16", "Depreciation"),
    ("deductions.18", "18", "Retirement plans, etc."),
    ("deductions.19", "19", "Employee benefit programs"),
    ("deductions.20", "20", "Other deductions"),
)

_SCHEDULE_L_ASSET_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("schedule_l.1", "1", "Cash"),
    ("schedule_l.2a", "2a", "Trade notes and accounts receivable"),
    ("schedule_l.6", "6", "Other current assets"),
    ("schedule_l.9a", "9a", "Buildings and other depreciable assets"),
    ("schedule_l.9b", "9b", "Less accumulated depreciation"),
    ("schedule_l.13", "13", "Other assets"),
)

_SCHEDULE_L_LIAB_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("schedule_l.15", "15", "Accounts payable"),
    ("schedule_l.17", "17", "Other current liabilities"),
    ("schedule_l.20", "20", "Other liabilities"),
)

_DEDUCTIBLE_TARGETS: frozenset[str] = frozenset({
    "income.2",
    "deductions.9",
    "deductions.11",
    "deductions.12",
    "deductions.13",
    "deductions.14",
    "deductions.15",
    "deductions.16",
    "deductions.18",
    "deductions.19",
    "deductions.20",
    "schedule_k.13",
})


@dataclasses.dataclass(frozen=True)
class LineAmount:
    """One tax form line with its source GL account numbers."""

    code: str
    label: str
    amount: Decimal
    accounts: tuple[str, ...]
    note: str = ""


@dataclasses.dataclass(frozen=True)
class CaScheduleKLine:
    """One three-column California Schedule K (568) line: (b) Federal, (c) CA adjustment, (d) CA total."""

    code: str
    label: str
    federal: Decimal
    ca_adjustment: Decimal
    ca_total: Decimal
    accounts: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class CapitalRollforward:
    """Tax-basis capital account rollforward for one member (Federal Item L / CA Item K)."""

    member_id: str
    member_name: str
    beginning: Decimal
    contributed: Decimal
    net_income_loss: Decimal
    other_increase_decrease: Decimal
    distributions: Decimal
    ending: Decimal


@dataclasses.dataclass(frozen=True)
class MemberK1:
    """Federal Schedule K-1 (1065), California Schedule K-1 (568), and capital rollforwards for one member."""

    member_id: str
    member_name: str
    profit_share: Fraction
    loss_share: Fraction
    capital_share: Fraction
    lines: tuple[LineAmount, ...]
    ca_lines: tuple[CaScheduleKLine, ...]
    federal_capital: CapitalRollforward
    ca_capital: CapitalRollforward


@dataclasses.dataclass(frozen=True)
class TaxReturn:
    """Complete reconciled Federal Form 1065, California Form 568, and per-member K-1s."""

    tax_year: TaxYear
    book_net_income: Decimal
    federal_page1: tuple[LineAmount, ...]
    other_deductions: tuple[LineAmount, ...]
    federal_schedule_k: tuple[LineAmount, ...]
    schedule_l: tuple[tuple[str, str, Decimal, Decimal], ...]
    federal_m1: tuple[LineAmount, ...]
    ca_schedule_iw: Decimal | None
    ca_schedule_b: tuple[LineAmount, ...] | None
    ca_schedule_k: tuple[CaScheduleKLine, ...] | None
    ca_m1: tuple[LineAmount, ...] | None
    members: tuple[MemberK1, ...]


def _cents(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def allocate_cents(total: Decimal, shares: Sequence[Fraction]) -> tuple[Decimal, ...]:
    """Allocate `total` across `shares` to the exact cent using largest-remainder (Hamilton) rounding.

    Ties are broken deterministically by member order in `shares`.
    """
    if not shares or sum(shares, Fraction(0)) != Fraction(1):
        raise TaxError(f"allocation shares must be non-empty and sum to 1 (got {list(shares)!r})")
    if not total.is_finite() or total.quantize(_CENT) != total:
        raise TaxError(f"allocation total must be a finite cent-exact Decimal (got {total!r})")
    total_cents = int((total * _HUNDRED).to_integral_exact())
    sign = -1 if total_cents < 0 else 1
    abs_cents = abs(total_cents)
    exact = [Fraction(abs_cents) * share for share in shares]
    floors = [int(value) for value in exact]
    remainder = abs_cents - sum(floors)
    order = sorted(range(len(shares)), key=lambda i: (-(exact[i] - floors[i]), i))
    for idx in order[:remainder]:
        floors[idx] += 1
    result = tuple(_cents(Decimal(sign * cents) / _HUNDRED) for cents in floors)
    if sum(result, _ZERO) != total:
        raise TaxError(f"allocate_cents invariant failed: sum({result!r}) != {total}")
    return result


@dataclasses.dataclass(frozen=True)
class _PlAccountAmounts:
    number: str
    mapping: AccountTaxMap
    fed_amount: Decimal
    fed_nondeductible: Decimal
    ca_amount: Decimal
    ca_disallowed: Decimal


def _check_preconditions(
    tb: TrialBalance, config: TaxConfig, lines_by_num: Mapping[str, AccountBalance], *, allow_draft: bool = False
) -> None:
    if not config.entity.active_business:
        raise TaxError("entity.active_business is false: pre-opening IRC §195 capitalization is not supported in v1")

    unmapped = sorted(num for num in lines_by_num if num not in config.accounts)
    if unmapped:
        raise TaxError(f"trial balance contains unmapped accounts not in tax.toml: {', '.join(unmapped)}")

    excluded_problems: list[str] = []
    for num, line in sorted(lines_by_num.items()):
        mapping = config.accounts[num]
        if mapping.form1065 != "excluded":
            continue
        # In draft mode, cleared excluded accounts ($0 closing) and open
        # excluded Expense suspense (e.g. 5299) are permitted; open
        # excluded Expense balances flow into Schedule K line 18c
        # (nondeductible) so every schedule still reconciles without
        # overstating deductions. Open excluded BS/Income accounts still
        # cannot be placed on Schedule L or income lines.
        if allow_draft and (line.closing == 0 or line.account.root_type == "Expense"):
            continue
        if line.closing != 0 or line.period_debit != 0 or line.period_credit != 0:
            excluded_problems.append(
                f"{num} ({line.account.name}): closing={_cents(line.closing)}, "
                f"period_debit={_cents(line.period_debit)}, period_credit={_cents(line.period_credit)}"
            )
    if excluded_problems:
        raise TaxError(
            "excluded accounts must have $0.00 closing balance and $0.00 period activity:\n  "
            + "\n  ".join(excluded_problems)
        )


def _compute_pl_accounts(
    tb: TrialBalance, config: TaxConfig, *, allow_draft: bool = False
) -> tuple[Decimal, list[_PlAccountAmounts]]:
    income_total = sum((_cents(-line.closing) for line in tb.lines if line.account.root_type == "Income"), _ZERO)
    expense_total = sum((_cents(line.closing) for line in tb.lines if line.account.root_type == "Expense"), _ZERO)
    book_net_income = _cents(income_total - expense_total)

    pl_items: list[_PlAccountAmounts] = []
    for line in tb.lines:
        if line.account.root_type not in ("Income", "Expense"):
            continue
        mapping = config.accounts[line.account.number]
        target = mapping.form1065
        if target == "excluded":
            natural = _cents(line.closing)
            if allow_draft and line.account.root_type == "Expense" and natural != _ZERO:
                pl_items.append(
                    _PlAccountAmounts(
                        number=line.account.number,
                        mapping=mapping,
                        fed_amount=_ZERO,
                        fed_nondeductible=natural,
                        ca_amount=_ZERO,
                        ca_disallowed=_ZERO,
                    )
                )
            continue
        if target in _DEDUCTIBLE_TARGETS:
            natural = _cents(line.closing)
            if mapping.deductible_pct == 100:
                fed_deductible = natural
                fed_nondeductible = _ZERO
            else:
                fed_deductible = _cents(natural * Decimal(mapping.deductible_pct) / _HUNDRED)
                fed_nondeductible = _cents(natural - fed_deductible)
            ca_disallowed = fed_deductible if mapping.ca_adjustment == "disallow" else _ZERO
            ca_deductible = _cents(fed_deductible - ca_disallowed)
            pl_items.append(
                _PlAccountAmounts(
                    number=line.account.number,
                    mapping=mapping,
                    fed_amount=fed_deductible,
                    fed_nondeductible=fed_nondeductible,
                    ca_amount=ca_deductible,
                    ca_disallowed=ca_disallowed,
                )
            )
        else:
            if mapping.deductible_pct != 100:
                raise TaxError(
                    f"accounts.{line.account.number}: deductible_pct={mapping.deductible_pct} "
                    f"is only supported on deduction/COGS targets, not {target!r}"
                )
            if mapping.ca_adjustment != "none":
                raise TaxError(
                    f"accounts.{line.account.number}: ca_adjustment={mapping.ca_adjustment!r} "
                    f"is only supported on deduction/COGS targets, not {target!r}"
                )
            natural = _cents(line.closing) if target == "income.1b" else _cents(-line.closing)
            pl_items.append(
                _PlAccountAmounts(
                    number=line.account.number,
                    mapping=mapping,
                    fed_amount=natural,
                    fed_nondeductible=_ZERO,
                    ca_amount=natural,
                    ca_disallowed=_ZERO,
                )
            )
    return book_net_income, pl_items


def _build_page1(pl_items: Sequence[_PlAccountAmounts], *, use_ca: bool) -> tuple[LineAmount, ...]:
    totals: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    accounts: dict[str, list[str]] = defaultdict(list)
    for item in pl_items:
        target = item.mapping.form1065
        amount = item.ca_amount if use_ca else item.fed_amount
        totals[target] = _cents(totals[target] + amount)
        accounts[target].append(item.number)

    def _line(target: str, code: str, label: str) -> LineAmount:
        return LineAmount(code=code, label=label, amount=totals[target], accounts=tuple(sorted(accounts[target])))

    line_1a = _line("income.1a", "1a", "Gross receipts or sales")
    line_1b = _line("income.1b", "1b", "Returns and allowances")
    line_1c = LineAmount(code="1c", label="Balance", amount=_cents(line_1a.amount - line_1b.amount), accounts=())
    line_2 = _line("income.2", "2", "Cost of goods sold")
    line_3 = LineAmount(code="3", label="Gross profit", amount=_cents(line_1c.amount - line_2.amount), accounts=())
    line_7 = _line("income.7", "7", "Other income (loss)")
    line_8 = LineAmount(
        code="8", label="Total income (loss)", amount=_cents(line_3.amount + line_7.amount), accounts=()
    )

    deduction_lines = [_line(target, code, label) for target, code, label in _PAGE1_DEDUCTION_TARGETS]
    total_deductions = _cents(sum((d.amount for d in deduction_lines), _ZERO))
    line_22 = LineAmount(code="22", label="Total deductions", amount=total_deductions, accounts=())
    line_23 = LineAmount(
        code="23",
        label="Ordinary business income (loss)",
        amount=_cents(line_8.amount - line_22.amount),
        accounts=(),
    )

    return (line_1a, line_1b, line_1c, line_2, line_3, line_7, line_8, *deduction_lines, line_22, line_23)


def _build_other_deductions(pl_items: Sequence[_PlAccountAmounts]) -> tuple[LineAmount, ...]:
    by_label: dict[str, list[_PlAccountAmounts]] = defaultdict(list)
    for item in pl_items:
        if item.mapping.form1065 != "deductions.20":
            continue
        label = item.mapping.other_deduction_label
        if label is None:
            raise TaxError(f"accounts.{item.number}: deductions.20 requires other_deduction_label")
        by_label[label].append(item)

    result: list[LineAmount] = []
    for label, group in sorted(by_label.items(), key=lambda pair: (min(i.number for i in pair[1]), pair[0])):
        amount = _cents(sum((i.fed_amount for i in group), _ZERO))
        if amount == _ZERO:
            continue
        notes = [i.mapping.note for i in group if i.mapping.note]
        result.append(
            LineAmount(
                code="20",
                label=label,
                amount=amount,
                accounts=tuple(sorted(i.number for i in group)),
                note="; ".join(notes),
            )
        )
    return tuple(result)


def _line_amount(lines: Sequence[LineAmount], code: str) -> Decimal:
    for line in lines:
        if line.code == code:
            return line.amount
    raise KeyError(code)


def _build_schedule_l(
    tb: TrialBalance, config: TaxConfig, book_net_income: Decimal
) -> tuple[tuple[tuple[str, str, Decimal, Decimal], ...], Decimal, Decimal]:
    beg_by_target: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    end_by_target: dict[str, Decimal] = defaultdict(lambda: _ZERO)

    for line in tb.lines:
        mapping = config.accounts[line.account.number]
        target = mapping.form1065
        if target.startswith("schedule_l."):
            sign = 1 if line.account.root_type == "Asset" and target != "schedule_l.9b" else -1
            beg_by_target[target] = _cents(beg_by_target[target] + sign * line.opening)
            end_by_target[target] = _cents(end_by_target[target] + sign * line.closing)

    rows: list[tuple[str, str, Decimal, Decimal]] = []
    total_assets_beg = _ZERO
    total_assets_end = _ZERO
    for target, code, label in _SCHEDULE_L_ASSET_TARGETS:
        beg = beg_by_target[target]
        end = end_by_target[target]
        rows.append((code, label, beg, end))
        if code == "9b":
            total_assets_beg = _cents(total_assets_beg - beg)
            total_assets_end = _cents(total_assets_end - end)
        else:
            total_assets_beg = _cents(total_assets_beg + beg)
            total_assets_end = _cents(total_assets_end + end)
    rows.append(("14", "Total assets", total_assets_beg, total_assets_end))

    total_liab_beg = _ZERO
    total_liab_end = _ZERO
    for target, code, label in _SCHEDULE_L_LIAB_TARGETS:
        beg = beg_by_target[target]
        end = end_by_target[target]
        rows.append((code, label, beg, end))
        total_liab_beg = _cents(total_liab_beg + beg)
        total_liab_end = _cents(total_liab_end + end)

    equity_beg = _cents(
        sum((_cents(-line.opening) for line in tb.lines if line.account.root_type == "Equity"), _ZERO)
        - tb.prior_year_unclosed
    )
    equity_end = _cents(
        sum((_cents(-line.closing) for line in tb.lines if line.account.root_type == "Equity"), _ZERO)
        - tb.prior_year_unclosed
        + book_net_income
    )
    rows.append(("21", "Partners' capital accounts", equity_beg, equity_end))

    total_liab_cap_beg = _cents(total_liab_beg + equity_beg)
    total_liab_cap_end = _cents(total_liab_end + equity_end)
    rows.append(("22", "Total liabilities and capital", total_liab_cap_beg, total_liab_cap_end))

    if total_assets_beg != total_liab_cap_beg:
        raise TaxError(
            f"Schedule L beginning balance sheet does not balance: "
            f"assets={total_assets_beg}, liabilities+capital={total_liab_cap_beg}"
        )
    if total_assets_end != total_liab_cap_end:
        raise TaxError(
            f"Schedule L ending balance sheet does not balance: "
            f"assets={total_assets_end}, liabilities+capital={total_liab_cap_end}"
        )

    return tuple(rows), equity_beg, equity_end


def _resolve_opening_capital(
    tb: TrialBalance,
    config: TaxConfig,
    tax_year: TaxYear,
    lines_by_num: Mapping[str, AccountBalance],
    sched_l_beg_capital: Decimal,
) -> dict[str, Decimal]:
    retained_opening = sum(
        (
            _cents(-line.opening)
            for line in tb.lines
            if config.accounts[line.account.number].form1065 == "capital.retained_earnings"
        ),
        _ZERO,
    )
    prior_retained = _cents(retained_opening - tb.prior_year_unclosed)
    any_explicit = any(tax_year.year in m.opening_capital for m in config.members)

    if prior_retained != _ZERO or any_explicit:
        missing = [m.id for m in config.members if tax_year.year not in m.opening_capital]
        if missing:
            raise TaxError(
                f"prior-year retained earnings is {prior_retained} for {tax_year.year}; "
                f"every member must provide opening_capital.{tax_year.year} matching prior-year K-1 ending capital "
                f"(missing: {', '.join(missing)})"
            )
        opening = {m.id: _cents(m.opening_capital[tax_year.year]) for m in config.members}
        opening_sum = _cents(sum(opening.values(), _ZERO))
        if opening_sum != sched_l_beg_capital:
            raise TaxError(
                f"sum of member opening_capital.{tax_year.year} ({opening_sum}) does not match "
                f"Schedule L beginning Partners' Capital ({sched_l_beg_capital})"
            )
        return opening

    opening = {
        m.id: _cents(-lines_by_num[m.capital_account].opening - lines_by_num[m.distribution_account].opening)
        for m in config.members
    }
    opening_sum = _cents(sum(opening.values(), _ZERO))
    if opening_sum != sched_l_beg_capital:
        raise TaxError(
            f"computed member beginning capital ({opening_sum}) does not match "
            f"Schedule L beginning Partners' Capital ({sched_l_beg_capital})"
        )
    return opening


def _shares_for_amount(members: Sequence[MemberConfig], amount: Decimal) -> tuple[Fraction, ...]:
    if amount < 0:
        return tuple(m.loss_share for m in members)
    return tuple(m.profit_share for m in members)


def _tax_net_income_from_k(k_amounts: Mapping[str, Decimal]) -> Decimal:
    return _cents(k_amounts["1"] + k_amounts["5"] + k_amounts["10"] + k_amounts["11"] - k_amounts["13"])


def _build_m1(
    book_net_income: Decimal, nondeductible: Decimal, tax_net_income: Decimal, jurisdiction: str
) -> tuple[LineAmount, ...]:
    reconciled = _cents(book_net_income + nondeductible)
    if reconciled != tax_net_income:
        raise TaxError(
            f"{jurisdiction} Schedule M-1 reconciliation failed: "
            f"book_net_income ({book_net_income}) + nondeductible ({nondeductible}) = {reconciled} "
            f"!= tax_net_income ({tax_net_income})"
        )
    return (
        LineAmount(code="1", label="Net income (loss) per books", amount=book_net_income, accounts=()),
        LineAmount(
            code="4b",
            label="Travel and entertainment / nondeductible expenses",
            amount=nondeductible,
            accounts=(),
        ),
        LineAmount(code="5", label="Add lines 1 through 4", amount=reconciled, accounts=()),
        LineAmount(
            code="9", label="Income (loss) (Analysis of Net Income (Loss), line 1)", amount=tax_net_income, accounts=()
        ),
    )


@dataclasses.dataclass(frozen=True)
class _ScheduleKInputs:
    k_accounts: dict[str, tuple[str, ...]]
    k_fed_totals: dict[str, Decimal]
    k_ca_totals: dict[str, Decimal]
    fed_nondeductible_total: Decimal
    nondeductible_accounts: tuple[str, ...]
    ca_disallowed_total: Decimal
    ca_disallowed_accounts: tuple[str, ...]
    total_distributions: Decimal
    dist_accounts: tuple[str, ...]


def _collect_schedule_k_inputs(
    tb: TrialBalance, config: TaxConfig, pl_items: Sequence[_PlAccountAmounts]
) -> _ScheduleKInputs:
    k_accounts: dict[str, list[str]] = defaultdict(list)
    k_fed_totals: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    k_ca_totals: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    nondeductible_accounts: list[str] = []
    fed_nondeductible_total = _ZERO
    ca_disallowed_accounts: list[str] = []
    ca_disallowed_total = _ZERO

    for item in pl_items:
        target = item.mapping.form1065
        if target.startswith("schedule_k."):
            k_code = target.removeprefix("schedule_k.")
            k_fed_totals[k_code] = _cents(k_fed_totals[k_code] + item.fed_amount)
            k_ca_totals[k_code] = _cents(k_ca_totals[k_code] + item.ca_amount)
            k_accounts[k_code].append(item.number)
        if item.fed_nondeductible != _ZERO:
            fed_nondeductible_total = _cents(fed_nondeductible_total + item.fed_nondeductible)
            nondeductible_accounts.append(item.number)
        if item.ca_disallowed != _ZERO:
            ca_disallowed_total = _cents(ca_disallowed_total + item.ca_disallowed)
            ca_disallowed_accounts.append(item.number)

    dist_accounts: list[str] = []
    total_distributions = _ZERO
    for line in tb.lines:
        if config.accounts[line.account.number].form1065 == "capital.distribution":
            dist_accounts.append(line.account.number)
            total_distributions = _cents(total_distributions + line.period_debit - line.period_credit)

    return _ScheduleKInputs(
        k_accounts={code: tuple(sorted(nums)) for code, nums in k_accounts.items()},
        k_fed_totals=dict(k_fed_totals),
        k_ca_totals=dict(k_ca_totals),
        fed_nondeductible_total=fed_nondeductible_total,
        nondeductible_accounts=tuple(sorted(nondeductible_accounts)),
        ca_disallowed_total=ca_disallowed_total,
        ca_disallowed_accounts=tuple(sorted(ca_disallowed_accounts)),
        total_distributions=total_distributions,
        dist_accounts=tuple(sorted(dist_accounts)),
    )


def _build_federal_schedule_k(fed_k1_amt: Decimal, k_in: _ScheduleKInputs) -> tuple[LineAmount, ...]:
    return (
        LineAmount(code="1", label="Ordinary business income (loss)", amount=fed_k1_amt, accounts=()),
        LineAmount(
            code="5",
            label="Interest income",
            amount=k_in.k_fed_totals.get("5", _ZERO),
            accounts=k_in.k_accounts.get("5", ()),
        ),
        LineAmount(
            code="10",
            label="Net section 1231 gain (loss)",
            amount=k_in.k_fed_totals.get("10", _ZERO),
            accounts=k_in.k_accounts.get("10", ()),
        ),
        LineAmount(
            code="11",
            label="Other income (loss)",
            amount=k_in.k_fed_totals.get("11", _ZERO),
            accounts=k_in.k_accounts.get("11", ()),
        ),
        LineAmount(
            code="13",
            label="Other deductions",
            amount=k_in.k_fed_totals.get("13", _ZERO),
            accounts=k_in.k_accounts.get("13", ()),
        ),
        LineAmount(
            code="18c",
            label="Nondeductible expenses",
            amount=k_in.fed_nondeductible_total,
            accounts=k_in.nondeductible_accounts,
        ),
        LineAmount(
            code="19a",
            label="Distributions of cash and marketable securities",
            amount=k_in.total_distributions,
            accounts=k_in.dist_accounts,
        ),
    )


def _build_ca_schedules(
    pl_items: Sequence[_PlAccountAmounts],
    book_net_income: Decimal,
    fed_k_map: Mapping[str, Decimal],
    k_in: _ScheduleKInputs,
) -> tuple[Decimal, tuple[LineAmount, ...], tuple[CaScheduleKLine, ...], tuple[LineAmount, ...]]:
    ca_schedule_b = _build_page1(pl_items, use_ca=True)
    ca_line_1c = _line_amount(ca_schedule_b, "1c")
    ca_line_7 = _line_amount(ca_schedule_b, "7")
    k5_ca = k_in.k_ca_totals.get("5", _ZERO)
    k10_ca = k_in.k_ca_totals.get("10", _ZERO)
    k11_ca = k_in.k_ca_totals.get("11", _ZERO)
    k13_ca = k_in.k_ca_totals.get("13", _ZERO)
    ca_schedule_iw = _cents(ca_line_1c + ca_line_7 + k5_ca + max(k10_ca, _ZERO) + max(k11_ca, _ZERO))

    ca_k1_total = _line_amount(ca_schedule_b, "23")
    ca_k18c_total = _cents(k_in.fed_nondeductible_total + k_in.ca_disallowed_total)
    ca_18c_accounts = tuple(sorted(set(k_in.nondeductible_accounts) | set(k_in.ca_disallowed_accounts)))

    ca_schedule_k = (
        CaScheduleKLine(
            code="1",
            label="Ordinary income (loss) from trade or business activities",
            federal=fed_k_map["1"],
            ca_adjustment=_cents(ca_k1_total - fed_k_map["1"]),
            ca_total=ca_k1_total,
            accounts=k_in.ca_disallowed_accounts,
        ),
        CaScheduleKLine(
            code="5",
            label="Interest income",
            federal=fed_k_map["5"],
            ca_adjustment=_ZERO,
            ca_total=k5_ca,
            accounts=k_in.k_accounts.get("5", ()),
        ),
        CaScheduleKLine(
            code="10",
            label="Net section 1231 gain (loss)",
            federal=fed_k_map["10"],
            ca_adjustment=_ZERO,
            ca_total=k10_ca,
            accounts=k_in.k_accounts.get("10", ()),
        ),
        CaScheduleKLine(
            code="11",
            label="Other income (loss)",
            federal=fed_k_map["11"],
            ca_adjustment=_ZERO,
            ca_total=k11_ca,
            accounts=k_in.k_accounts.get("11", ()),
        ),
        CaScheduleKLine(
            code="13",
            label="Other deductions",
            federal=fed_k_map["13"],
            ca_adjustment=_cents(k13_ca - fed_k_map["13"]),
            ca_total=k13_ca,
            accounts=k_in.k_accounts.get("13", ()),
        ),
        CaScheduleKLine(
            code="18c",
            label="Nondeductible expenses",
            federal=k_in.fed_nondeductible_total,
            ca_adjustment=k_in.ca_disallowed_total,
            ca_total=ca_k18c_total,
            accounts=ca_18c_accounts,
        ),
        CaScheduleKLine(
            code="19a",
            label="Distributions of money (cash and marketable securities)",
            federal=k_in.total_distributions,
            ca_adjustment=_ZERO,
            ca_total=k_in.total_distributions,
            accounts=k_in.dist_accounts,
        ),
    )

    for ca_line in ca_schedule_k:
        if _cents(ca_line.federal + ca_line.ca_adjustment) != ca_line.ca_total:
            raise TaxError(
                f"CA Schedule K line {ca_line.code}: federal ({ca_line.federal}) + "
                f"ca_adjustment ({ca_line.ca_adjustment}) != ca_total ({ca_line.ca_total})"
            )

    ca_k_map = {line.code: line.ca_total for line in ca_schedule_k}
    ca_m1 = _build_m1(book_net_income, ca_k_map["18c"], _tax_net_income_from_k(ca_k_map), "California")
    return ca_schedule_iw, ca_schedule_b, ca_schedule_k, ca_m1


def _allocate_schedule_k(
    members: Sequence[MemberConfig],
    federal_schedule_k: Sequence[LineAmount],
    ca_schedule_k: Sequence[CaScheduleKLine] | None,
    member_distributions: Sequence[Decimal],
) -> tuple[dict[str, tuple[Decimal, ...]], dict[str, tuple[Decimal, ...]]]:
    fed_allocations: dict[str, tuple[Decimal, ...]] = {}
    for k_line in federal_schedule_k:
        alloc = (
            tuple(member_distributions)
            if k_line.code == "19a"
            else allocate_cents(k_line.amount, _shares_for_amount(members, k_line.amount))
        )
        if _cents(sum(alloc, _ZERO)) != k_line.amount:
            raise TaxError(
                f"Federal K-1 sum for Schedule K line {k_line.code} ({sum(alloc, _ZERO)}) "
                f"does not equal partnership total ({k_line.amount})"
            )
        fed_allocations[k_line.code] = alloc

    ca_adj_allocations: dict[str, tuple[Decimal, ...]] = {}
    if ca_schedule_k is not None:
        for ca_line in ca_schedule_k:
            adj_alloc = (
                tuple(_ZERO for _ in members)
                if ca_line.ca_adjustment == _ZERO
                else allocate_cents(ca_line.ca_adjustment, _shares_for_amount(members, ca_line.ca_adjustment))
            )
            ca_adj_allocations[ca_line.code] = adj_alloc
            ca_tot_alloc = tuple(_cents(f + a) for f, a in zip(fed_allocations[ca_line.code], adj_alloc, strict=True))
            if _cents(sum(adj_alloc, _ZERO)) != ca_line.ca_adjustment:
                raise TaxError(
                    f"CA K-1 adjustment sum for line {ca_line.code} ({sum(adj_alloc, _ZERO)}) "
                    f"!= partnership adjustment ({ca_line.ca_adjustment})"
                )
            if _cents(sum(ca_tot_alloc, _ZERO)) != ca_line.ca_total:
                raise TaxError(
                    f"CA K-1 total sum for line {ca_line.code} ({sum(ca_tot_alloc, _ZERO)}) "
                    f"!= partnership CA total ({ca_line.ca_total})"
                )
    return fed_allocations, ca_adj_allocations


def _build_one_member_k1(
    idx: int,
    member: MemberConfig,
    beginning: Decimal,
    contributed: Decimal,
    distributions: Decimal,
    federal_schedule_k: Sequence[LineAmount],
    ca_schedule_k: Sequence[CaScheduleKLine] | None,
    fed_allocations: Mapping[str, tuple[Decimal, ...]],
    ca_adj_allocations: Mapping[str, tuple[Decimal, ...]],
) -> MemberK1:
    fed_lines = tuple(
        LineAmount(
            code=k_line.code,
            label=k_line.label,
            amount=fed_allocations[k_line.code][idx],
            accounts=(member.distribution_account,) if k_line.code == "19a" else k_line.accounts,
        )
        for k_line in federal_schedule_k
    )
    fed_map = {line.code: line.amount for line in fed_lines}
    fed_net = _tax_net_income_from_k(fed_map)
    fed_other = _cents(-fed_map["18c"])
    fed_capital = CapitalRollforward(
        member_id=member.id,
        member_name=member.name,
        beginning=beginning,
        contributed=contributed,
        net_income_loss=fed_net,
        other_increase_decrease=fed_other,
        distributions=distributions,
        ending=_cents(beginning + contributed + fed_net + fed_other - distributions),
    )

    if ca_schedule_k is None:
        return MemberK1(
            member_id=member.id,
            member_name=member.name,
            profit_share=member.profit_share,
            loss_share=member.loss_share,
            capital_share=member.capital_share,
            lines=fed_lines,
            ca_lines=(),
            federal_capital=fed_capital,
            ca_capital=fed_capital,
        )

    ca_lines = tuple(
        CaScheduleKLine(
            code=ca_line.code,
            label=ca_line.label,
            federal=fed_allocations[ca_line.code][idx],
            ca_adjustment=ca_adj_allocations[ca_line.code][idx],
            ca_total=_cents(fed_allocations[ca_line.code][idx] + ca_adj_allocations[ca_line.code][idx]),
            accounts=(member.distribution_account,) if ca_line.code == "19a" else ca_line.accounts,
        )
        for ca_line in ca_schedule_k
    )
    for ml in ca_lines:
        if _cents(ml.federal + ml.ca_adjustment) != ml.ca_total:
            raise TaxError(
                f"CA K-1 ({member.id}) line {ml.code}: "
                f"federal ({ml.federal}) + ca_adjustment ({ml.ca_adjustment}) != ca_total ({ml.ca_total})"
            )
    ca_map = {line.code: line.ca_total for line in ca_lines}
    ca_net = _tax_net_income_from_k(ca_map)
    ca_other = _cents(-ca_map["18c"])
    ca_capital = CapitalRollforward(
        member_id=member.id,
        member_name=member.name,
        beginning=beginning,
        contributed=contributed,
        net_income_loss=ca_net,
        other_increase_decrease=ca_other,
        distributions=distributions,
        ending=_cents(beginning + contributed + ca_net + ca_other - distributions),
    )
    return MemberK1(
        member_id=member.id,
        member_name=member.name,
        profit_share=member.profit_share,
        loss_share=member.loss_share,
        capital_share=member.capital_share,
        lines=fed_lines,
        ca_lines=ca_lines,
        federal_capital=fed_capital,
        ca_capital=ca_capital,
    )


def compute_tax_return(
    tb: TrialBalance, config: TaxConfig, tax_year: TaxYear, *, allow_draft: bool = False
) -> TaxReturn:
    """Compute reconciled Federal Form 1065, California Form 568, K-1s, and capital rollforwards."""
    lines_by_num = {line.account.number: line for line in tb.lines}
    _check_preconditions(tb, config, lines_by_num, allow_draft=allow_draft)

    book_net_income, pl_items = _compute_pl_accounts(tb, config, allow_draft=allow_draft)
    federal_page1 = _build_page1(pl_items, use_ca=False)
    other_deductions = _build_other_deductions(pl_items)

    k_in = _collect_schedule_k_inputs(tb, config, pl_items)
    federal_schedule_k = _build_federal_schedule_k(_line_amount(federal_page1, "23"), k_in)
    fed_k_map = {line.code: line.amount for line in federal_schedule_k}
    federal_m1 = _build_m1(book_net_income, fed_k_map["18c"], _tax_net_income_from_k(fed_k_map), "Federal")

    schedule_l, sched_l_beg_capital, sched_l_end_capital = _build_schedule_l(tb, config, book_net_income)

    has_ca = "CA" in config.entity.states
    ca_schedule_iw: Decimal | None = None
    ca_schedule_b: tuple[LineAmount, ...] | None = None
    ca_schedule_k: tuple[CaScheduleKLine, ...] | None = None
    ca_m1: tuple[LineAmount, ...] | None = None
    if has_ca:
        ca_schedule_iw, ca_schedule_b, ca_schedule_k, ca_m1 = _build_ca_schedules(
            pl_items, book_net_income, fed_k_map, k_in
        )

    opening_by_member = _resolve_opening_capital(tb, config, tax_year, lines_by_num, sched_l_beg_capital)
    member_distributions = tuple(
        _cents(lines_by_num[m.distribution_account].period_debit - lines_by_num[m.distribution_account].period_credit)
        for m in config.members
    )
    member_contributions = tuple(
        _cents(lines_by_num[m.capital_account].period_credit - lines_by_num[m.capital_account].period_debit)
        for m in config.members
    )
    fed_allocations, ca_adj_allocations = _allocate_schedule_k(
        config.members, federal_schedule_k, ca_schedule_k, member_distributions
    )

    members_out = tuple(
        _build_one_member_k1(
            idx=idx,
            member=member,
            beginning=opening_by_member[member.id],
            contributed=member_contributions[idx],
            distributions=member_distributions[idx],
            federal_schedule_k=federal_schedule_k,
            ca_schedule_k=ca_schedule_k,
            fed_allocations=fed_allocations,
            ca_adj_allocations=ca_adj_allocations,
        )
        for idx, member in enumerate(config.members)
    )

    fed_end_sum = _cents(sum((m.federal_capital.ending for m in members_out), _ZERO))
    if fed_end_sum != sched_l_end_capital:
        raise TaxError(
            f"sum of member Federal ending capital ({fed_end_sum}) does not equal "
            f"Schedule L ending Partners' Capital ({sched_l_end_capital})"
        )
    if has_ca:
        ca_end_sum = _cents(sum((m.ca_capital.ending for m in members_out), _ZERO))
        if ca_end_sum != sched_l_end_capital:
            raise TaxError(
                f"sum of member CA ending capital ({ca_end_sum}) does not equal "
                f"Schedule L ending Partners' Capital ({sched_l_end_capital})"
            )

    return TaxReturn(
        tax_year=tax_year,
        book_net_income=book_net_income,
        federal_page1=federal_page1,
        other_deductions=other_deductions,
        federal_schedule_k=federal_schedule_k,
        schedule_l=schedule_l,
        federal_m1=federal_m1,
        ca_schedule_iw=ca_schedule_iw,
        ca_schedule_b=ca_schedule_b,
        ca_schedule_k=ca_schedule_k,
        ca_m1=ca_m1,
        members=members_out,
    )
