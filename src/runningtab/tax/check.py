"""Year-end and mid-year tax readiness audit (`runningtab tax check`).

Distinguishes hard blockers (unresolved suspense, non-zero excluded or
disputed-charge accounts, unreconciled Bank Transactions, draft vouchers,
misaligned Fiscal Years, Period Closing Vouchers, and Trial Balance mismatches)
from self-filer review items (partial deductions, member loans, fixed assets
and depreciation, contractors, org/startup costs, domestic R&D, unclosed
quarters, nonresident CA members, and placeholder member names).

Every ERPNext read goes through `books_readonly` calls (`iter_all`, `get`,
`call`); GCS and Mercury are never touched.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import re
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from runningtab.chart import SUSPENSE_ACCOUNT_NUMBER, ChartEntry, pending_resolution_account
from runningtab.period.balances import AccountBalance, TrialBalance
from runningtab.period.crosscheck import read_trial_balance_report, trial_balance_mismatches
from runningtab.period.csvfmt import money
from runningtab.period.ledger import AccountIndex, GLRow
from runningtab.period.lock import read_visible_lock
from runningtab.period.quarter import FiscalYear, Quarter, TaxYear
from runningtab.period.readiness import draft_blockers, suspense_blockers, unreconciled_blockers
from runningtab.site import Profile
from runningtab.tax.config import TaxConfig

_ZERO = Decimal("0.00")
_CENT = Decimal("0.01")
_HUNDRED = Decimal(100)
_ORG_STARTUP_THRESHOLD = Decimal("5000.00")
_ORG_STARTUP_APPROACH = Decimal("4000.00")
_FIXED_ASSET_TARGETS: frozenset[str] = frozenset({"schedule_l.9a", "schedule_l.9b", "deductions.16"})
_PLACEHOLDER_MEMBER_RE = re.compile(r"Member \d+")


@dataclasses.dataclass(frozen=True)
class TaxFinding:
    """One readiness finding, either a hard blocker or a self-filer review item."""

    kind: str
    severity: Literal["blocker", "review"]
    detail: str


@dataclasses.dataclass(frozen=True)
class TaxCheckReport:
    """Result of running `runningtab tax check` for a tax year."""

    tax_year: TaxYear
    findings: tuple[TaxFinding, ...]

    @property
    def blockers(self) -> tuple[TaxFinding, ...]:
        return tuple(finding for finding in self.findings if finding.severity == "blocker")

    @property
    def reviews(self) -> tuple[TaxFinding, ...]:
        return tuple(finding for finding in self.findings if finding.severity == "review")

    @property
    def ok(self) -> bool:
        return not self.blockers


def _cents(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _has_activity(line: AccountBalance) -> bool:
    return any(_cents(v) != _ZERO for v in (line.opening, line.period_debit, line.period_credit, line.closing))


def _tag_lines(tb: TrialBalance, config: TaxConfig, tag: str) -> list[AccountBalance]:
    lines: list[AccountBalance] = []
    for line in tb.lines:
        mapping = config.accounts.get(line.account.number)
        if mapping is not None and tag in mapping.review_tags and _has_activity(line):
            lines.append(line)
    return lines


def _suspense_and_balance_blockers(
    tb: TrialBalance,
    config: TaxConfig,
    chart_entries: Sequence[ChartEntry],
    rows: Sequence[GLRow],
    index: AccountIndex,
    tax_year: TaxYear,
) -> list[TaxFinding]:
    findings: list[TaxFinding] = []
    lines_by_num = {line.account.number: line for line in tb.lines}

    # 1. Any GL entry in 5299 UNCATEGORISED during the tax year.
    suspense_doc = next((doc for doc, acct in index.items() if acct.number == SUSPENSE_ACCOUNT_NUMBER), None)
    if suspense_doc is not None:
        for blocker in suspense_blockers(rows, suspense_doc, tax_year):
            findings.append(
                TaxFinding(
                    kind="suspense",
                    severity="blocker",
                    detail=f"{SUSPENSE_ACCOUNT_NUMBER} suspense {blocker.name}: {blocker.detail}",
                )
            )

    # 2. Any non-zero closing balance on an excluded account (e.g. 1310, 3310, 5299).
    for line in tb.lines:
        mapping = config.accounts.get(line.account.number)
        if mapping is not None and mapping.form1065 == "excluded" and _cents(line.closing) != _ZERO:
            findings.append(
                TaxFinding(
                    kind="excluded_account",
                    severity="blocker",
                    detail=(
                        f"Excluded account {line.account.number} ({line.account.name}) has non-zero "
                        f"closing balance {money(_cents(line.closing))}"
                    ),
                )
            )

    # 3. Any open balance in the pending-resolution (Disputed Charges) account.
    pending = pending_resolution_account(list(chart_entries))
    if pending is not None and pending.number in lines_by_num:
        pending_closing = _cents(lines_by_num[pending.number].closing)
        if pending_closing != _ZERO:
            findings.append(
                TaxFinding(
                    kind="pending_resolution",
                    severity="blocker",
                    detail=(
                        f"Pending-resolution account {pending.number} ({pending.name}) has open "
                        f"balance {money(pending_closing)}"
                    ),
                )
            )

    return findings


def _collect_blockers(
    tb: TrialBalance,
    config: TaxConfig,
    chart_entries: Sequence[ChartEntry],
    rows: Sequence[GLRow],
    index: AccountIndex,
    client: Any,
    company: str,
    fiscal_year: FiscalYear,
    tax_year: TaxYear,
) -> list[TaxFinding]:
    findings = _suspense_and_balance_blockers(tb, config, chart_entries, rows, index, tax_year)

    # 4. Any submitted, unreconciled Bank Transaction dated in the tax year.
    for blocker in unreconciled_blockers(client, company, tax_year):
        findings.append(
            TaxFinding(
                kind="unreconciled",
                severity="blocker",
                detail=f"{blocker.doctype} {blocker.name}: {blocker.detail}",
            )
        )

    # 5. Any draft Journal Entry or Purchase Invoice dated in the tax year.
    for blocker in draft_blockers(client, company, tax_year):
        findings.append(
            TaxFinding(
                kind="draft",
                severity="blocker",
                detail=f"{blocker.doctype} {blocker.name}: {blocker.detail}",
            )
        )

    # 6. Misaligned ERPNext Fiscal Year for YYYY.
    expected_start = dt.date(tax_year.year, 1, 1)
    expected_end = dt.date(tax_year.year, 12, 31)
    if fiscal_year.start != expected_start or fiscal_year.end != expected_end:
        findings.append(
            TaxFinding(
                kind="fiscal_year",
                severity="blocker",
                detail=(
                    f"ERPNext Fiscal Year {fiscal_year.name!r} spans "
                    f"{fiscal_year.start.isoformat()}..{fiscal_year.end.isoformat()}, "
                    f"expected {expected_start.isoformat()}..{expected_end.isoformat()}"
                ),
            )
        )

    # 7. Any Period Closing Voucher in the GL.
    pcv = sorted({row.voucher_no for row in rows if row.voucher_type == "Period Closing Voucher"})
    if pcv:
        findings.append(
            TaxFinding(
                kind="period_closing_voucher",
                severity="blocker",
                detail=f"Period Closing Voucher(s) in GL are not supported yet: {', '.join(pcv)}",
            )
        )

    # 8. Trial Balance mismatch against ERPNext's own Trial Balance report.
    theirs_tb = read_trial_balance_report(client, company, fiscal_year, tax_year)
    for mismatch in trial_balance_mismatches(tb, theirs_tb, index):
        findings.append(
            TaxFinding(
                kind="trial_balance_mismatch",
                severity="blocker",
                detail=mismatch,
            )
        )

    return findings


def _partial_deduction_review(
    tb: TrialBalance, config: TaxConfig, rows: Sequence[GLRow], index: AccountIndex, tax_year: TaxYear
) -> TaxFinding | None:
    partial_lines: list[tuple[AccountBalance, int]] = []
    for line in tb.lines:
        mapping = config.accounts.get(line.account.number)
        if mapping is not None and mapping.deductible_pct < 100 and _cents(line.closing) != _ZERO:
            partial_lines.append((line, mapping.deductible_pct))
    if not partial_lines:
        return None
    numbers = {line.account.number for line, _ in partial_lines}
    entry_count = sum(
        1
        for row in rows
        if tax_year.start <= row.posting_date <= tax_year.end
        and row.account in index
        and index[row.account].number in numbers
    )
    total = _cents(sum((_cents(line.closing) for line, _ in partial_lines), _ZERO))
    disallowed = _cents(
        sum(
            (
                _cents(line.closing) - _cents(_cents(line.closing) * Decimal(pct) / _HUNDRED)
                for line, pct in partial_lines
            ),
            _ZERO,
        )
    )
    return TaxFinding(
        kind="partial_deduction",
        severity="review",
        detail=(
            f"Partially deductible expenses ({', '.join(sorted(numbers))}): {entry_count} GL entry(s) "
            f"totaling {money(total)} ({money(disallowed)} nondeductible disallowance applied); "
            "verify business purpose and attendees on receipts."
        ),
    )


def _member_loan_review(tb: TrialBalance, config: TaxConfig) -> TaxFinding | None:
    loan_lines = _tag_lines(tb, config, "member_loan")
    if not loan_lines:
        return None
    loan_summary = ", ".join(f"{line.account.number} ({money(_cents(-line.closing))})" for line in loan_lines)
    return TaxFinding(
        kind="member_loan",
        severity="review",
        detail=(
            f"Member loan activity ({loan_summary}): member loans affect debt basis "
            "(Schedule K-1 Item K) differently from capital contributions (31xx)."
        ),
    )


def _fixed_assets_review(tb: TrialBalance, config: TaxConfig) -> TaxFinding | None:
    fa_lines = [
        line
        for line in tb.lines
        if (m := config.accounts.get(line.account.number)) is not None
        and m.form1065 in _FIXED_ASSET_TARGETS
        and _has_activity(line)
    ]
    if not fa_lines:
        return None
    fa_summary = ", ".join(f"{line.account.number} ({money(_cents(line.closing))})" for line in fa_lines)
    return TaxFinding(
        kind="fixed_assets_depreciation",
        severity="review",
        detail=(
            f"Fixed assets / depreciation activity ({fa_summary}): Form 4562 / MACRS "
            "book-vs-tax depreciation is not computed automatically."
        ),
    )


def _tag_total_review(
    tb: TrialBalance,
    config: TaxConfig,
    *,
    tag: str,
    kind: str,
    label: str,
    guidance: str,
) -> TaxFinding | None:
    lines = _tag_lines(tb, config, tag)
    if not lines:
        return None
    total = _cents(sum((_cents(line.closing) for line in lines), _ZERO))
    accounts_str = ", ".join(line.account.number for line in lines)
    return TaxFinding(
        kind=kind,
        severity="review",
        detail=f"{label} ({accounts_str}) total {money(total)}; {guidance}",
    )


def _org_startup_review(tb: TrialBalance, config: TaxConfig) -> TaxFinding | None:
    lines = _tag_lines(tb, config, "org_startup_costs")
    if not lines:
        return None
    total = _cents(sum((_cents(line.closing) for line in lines), _ZERO))
    accounts_str = ", ".join(line.account.number for line in lines)
    if total > _ORG_STARTUP_THRESHOLD:
        threshold_note = "exceeds the $5,000 IRC §709 / §195 immediate deduction threshold"
    elif total >= _ORG_STARTUP_APPROACH:
        threshold_note = "approaches the $5,000 IRC §709 / §195 immediate deduction threshold"
    else:
        threshold_note = "compare against the $5,000 IRC §709 / §195 immediate deduction threshold"
    return TaxFinding(
        kind="org_startup_costs",
        severity="review",
        detail=f"Organizational & startup costs ({accounts_str}) combined total {money(total)}; {threshold_note}.",
    )


def _unclosed_quarters_review(client: Any, company: str, tax_year: TaxYear, today: dt.date) -> TaxFinding | None:
    lock = read_visible_lock(client, company, Profile.READER)
    unclosed = [
        Quarter(tax_year.year, q)
        for q in (1, 2, 3, 4)
        if Quarter(tax_year.year, q).end >= tax_year.start
        and (lock.closed_through is None or lock.closed_through < Quarter(tax_year.year, q).end)
    ]
    if not unclosed:
        return None
    year_end = dt.date(tax_year.year, 12, 31)
    level = "warning (after Dec 31)" if today > year_end else "informational (before year-end)"
    closed_str = lock.closed_through.isoformat() if lock.closed_through else "unset"
    quarters_str = ", ".join(q.label for q in unclosed)
    return TaxFinding(
        kind="unclosed_quarters",
        severity="review",
        detail=f"Unclosed quarters ({level}): {quarters_str} (Books Closed Through: {closed_str}).",
    )


def _member_config_reviews(config: TaxConfig) -> list[TaxFinding]:
    findings: list[TaxFinding] = []
    if "CA" in config.entity.states:
        non_ca = [m for m in config.members if m.resident_state != "CA"]
        if non_ca:
            members_str = ", ".join(f"{m.name} ({m.resident_state})" for m in non_ca)
            findings.append(
                TaxFinding(
                    kind="ca_nonresident_members",
                    severity="review",
                    detail=(
                        f"Nonresident CA member(s): {members_str}; review California Form 3832 "
                        "(Nonresident Member's Consent) and nonresident withholding rules."
                    ),
                )
            )

    placeholders = [m for m in config.members if _PLACEHOLDER_MEMBER_RE.fullmatch(m.name.strip())]
    if placeholders:
        names_str = ", ".join(f"{m.id} ({m.name!r})" for m in placeholders)
        findings.append(
            TaxFinding(
                kind="placeholder_member_names",
                severity="review",
                detail=f"Placeholder member name(s) in tax.toml: {names_str}; replace with legal member names.",
            )
        )
    return findings


def _collect_reviews(
    tb: TrialBalance,
    config: TaxConfig,
    rows: Sequence[GLRow],
    index: AccountIndex,
    client: Any,
    company: str,
    tax_year: TaxYear,
    today: dt.date,
) -> list[TaxFinding]:
    candidates = [
        _partial_deduction_review(tb, config, rows, index, tax_year),
        _member_loan_review(tb, config),
        _fixed_assets_review(tb, config),
        _tag_total_review(
            tb,
            config,
            tag="contractors",
            kind="contractors",
            label="Contractor expenses",
            guidance="verify whether any vendor requires Form 1099-NEC (due Jan 31).",
        ),
        _org_startup_review(tb, config),
        _tag_total_review(
            tb,
            config,
            tag="domestic_rd",
            kind="domestic_rd",
            label="Domestic R&D expenses",
            guidance="verify federal IRC §174A immediate expensing vs. California conformity check before filing Form 568.",
        ),
        _unclosed_quarters_review(client, company, tax_year, today),
    ]
    return [finding for finding in candidates if finding is not None] + _member_config_reviews(config)


def run_tax_check(
    tb: TrialBalance,
    config: TaxConfig,
    chart_entries: Sequence[ChartEntry],
    rows: Sequence[GLRow],
    index: AccountIndex,
    client: Any,
    company: str,
    fiscal_year: FiscalYear,
    tax_year: TaxYear,
    today: dt.date,
) -> TaxCheckReport:
    """Audit `tb`, `config`, `rows`, and live read-only ERPNext state for year-end tax readiness."""
    blockers = _collect_blockers(
        tb=tb,
        config=config,
        chart_entries=chart_entries,
        rows=rows,
        index=index,
        client=client,
        company=company,
        fiscal_year=fiscal_year,
        tax_year=tax_year,
    )
    reviews = _collect_reviews(
        tb=tb,
        config=config,
        rows=rows,
        index=index,
        client=client,
        company=company,
        tax_year=tax_year,
        today=today,
    )
    return TaxCheckReport(tax_year=tax_year, findings=(*blockers, *reviews))
