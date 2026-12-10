"""Render Form 1065, California Form 568, Schedule K-1, readiness, and manifest files."""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

from runningtab.period.csvfmt import money, render_csv
from runningtab.tax import TaxError
from runningtab.tax.check import TaxCheckReport, TaxFinding
from runningtab.tax.compute import (
    CapitalRollforward,
    CaScheduleKLine,
    LineAmount,
    MemberK1,
    TaxReturn,
)
from runningtab.tax.config import MemberConfig, TaxConfig

_ZERO = Decimal("0.00")
_CA_FEE_THRESHOLD = Decimal("250000.00")
_PCT_QUANT = Decimal("0.0001")


def _draft_suffix(is_draft: bool) -> str:
    return " — DRAFT" if is_draft else ""


def _draft_banner(tax_return: TaxReturn, is_draft: bool) -> str | None:
    if not is_draft:
        return None
    year = tax_return.tax_year
    scope = (
        f"year-to-date through {year.end.isoformat()}"
        if year.is_partial
        else f"draft review for {year.start.isoformat()} through {year.end.isoformat()}"
    )
    return (
        f"> **DRAFT — NOT FOR FILING.** Generated for {scope}. "
        "Re-run `runningtab tax export` after year-end close with zero blockers before filing."
    )


def _format_accounts(accounts: Sequence[str]) -> str:
    return ", ".join(accounts) if accounts else "—"


def _format_share(share: Fraction) -> str:
    pct = (Decimal(share.numerator) * Decimal(100) / Decimal(share.denominator)).quantize(
        _PCT_QUANT, rounding=ROUND_HALF_UP
    )
    return f"{pct}% ({share})"


def _md_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(str(cell).replace("|", "\\|") for cell in row) + " |")
    return "\n".join(lines)


def _line_table(lines: Sequence[LineAmount], *, include_accounts: bool = True) -> str:
    if include_accounts:
        headers = ["Line", "Description", "Amount", "Source GL Accounts"]
        rows = [[line.code, line.label, money(line.amount), _format_accounts(line.accounts)] for line in lines]
    else:
        headers = ["Line", "Description", "Amount"]
        rows = [[line.code, line.label, money(line.amount)] for line in lines]
    return _md_table(headers, rows)


def _capital_rollforwards(members: Sequence[MemberK1], *, use_ca: bool) -> tuple[CapitalRollforward, ...]:
    return tuple(m.ca_capital if use_ca else m.federal_capital for m in members)


def _render_capital_section(
    heading: str,
    tax_return: TaxReturn,
    *,
    use_ca: bool,
) -> str:
    caps = _capital_rollforwards(tax_return.members, use_ca=use_ca)
    beg = sum((c.beginning for c in caps), _ZERO)
    contrib = sum((c.contributed for c in caps), _ZERO)
    dist = sum((c.distributions for c in caps), _ZERO)
    end = sum((c.ending for c in caps), _ZERO)

    m2_rows = [
        ["1", "Balance at beginning of year", money(beg)],
        ["2", "Capital contributed: cash & property", money(contrib)],
        ["3", "Net income (loss) per books", money(tax_return.book_net_income)],
        ["6", "Distributions: cash & marketable securities", money(dist)],
        ["9", "Balance at end of year (matches Schedule L line 21)", money(end)],
    ]
    member_rows = [
        [
            cap.member_name,
            money(cap.beginning),
            money(cap.contributed),
            money(cap.net_income_loss),
            money(cap.other_increase_decrease),
            money(cap.distributions),
            money(cap.ending),
        ]
        for cap in caps
    ]
    return "\n\n".join([
        f"## {heading}",
        _md_table(["Line", "Description", "Amount"], m2_rows),
        "### Per-Member Tax-Basis Capital Summary",
        _md_table(
            [
                "Member",
                "Beginning",
                "Contributed",
                "Tax Net Income / (Loss)",
                "Other Increase / (Decrease)",
                "Distributions",
                "Ending",
            ],
            member_rows,
        ),
    ])


def _render_m1_section(heading: str, m1_lines: Sequence[LineAmount]) -> str:
    by_code = {line.code: line.amount for line in m1_lines}
    identity = (
        f"Reconciliation check: Book Net Income (`{money(by_code['1'])}`) "
        f"+ Nondeductible Expenses (`{money(by_code['4b'])}`) "
        f"= Tax Net Income (`{money(by_code['9'])}`)."
    )
    return "\n\n".join([f"## {heading}", _line_table(m1_lines, include_accounts=False), identity])


def _join_sections(parts: Sequence[str | None]) -> bytes:
    return ("\n\n".join(part for part in parts if part) + "\n").encode("utf-8")


def _member_config_map(config: TaxConfig) -> dict[str, MemberConfig]:
    return {m.id: m for m in config.members}


def _de_franchise_note(config: TaxConfig) -> str | None:
    if config.entity.state_of_formation != "DE":
        return None
    return (
        "**Delaware Annual LLC Franchise Tax (Non-Income Filing):** Delaware LLCs owe a flat "
        "$300 annual franchise tax due **June 1** each year (separate from federal Form 1065 and state income returns)."
    )


def render_readiness_report(report: TaxCheckReport, *, is_draft: bool) -> bytes:
    """Render `readiness-report.md` from `TaxCheckReport`."""
    year = report.tax_year
    status = "READY (0 blockers)" if report.ok else f"BLOCKERS PRESENT ({len(report.blockers)})"
    banner = (
        f"> **DRAFT — NOT FOR FILING.** Readiness snapshot for {year.start.isoformat()} through {year.end.isoformat()}."
        if is_draft
        else None
    )

    def _bullet_list(items: Sequence[TaxFinding], empty_msg: str) -> str:
        if not items:
            return empty_msg
        return "\n".join(f"- **`{item.kind}`**: {item.detail}" for item in items)

    parts = [
        f"# Tax Readiness Report — {year.year}{_draft_suffix(is_draft)}",
        banner,
        "\n".join([
            f"- **Tax year:** {year.year} ({year.start.isoformat()} through {year.end.isoformat()})",
            f"- **YTD partial period:** {'Yes' if year.is_partial else 'No'}",
            f"- **Status:** {status}",
            f"- **Blockers:** {len(report.blockers)}",
            f"- **Review items:** {len(report.reviews)}",
        ]),
        "## Blockers\n\n" + _bullet_list(report.blockers, "None — no hard blockers found."),
        "## Review Items\n\n" + _bullet_list(report.reviews, "None — no self-filer review items flagged."),
    ]
    return _join_sections(parts)


def _entity_field(value: str | None) -> str:
    return value if value is not None else "[enter on form]"


def _entity_name_and_address(config: TaxConfig) -> str:
    parts = [p for p in (config.entity.legal_name, config.entity.address) if p]
    return ", ".join(parts) if parts else "[enter on form]"


def _entity_activity(config: TaxConfig) -> str:
    parts = [p for p in (config.entity.business_activity, config.entity.business_activity_code) if p]
    return " / ".join(parts) if parts else "[enter on form]"


def render_form_1065_worksheet(tax_return: TaxReturn, config: TaxConfig, *, is_draft: bool) -> bytes:
    """Render `form-1065-worksheet.md` covering Page 1, Line 20 statement, Schedules K, L, M-1, M-2, and checklist."""
    year = tax_return.tax_year
    meta_rows = [
        ["Entity name", _entity_field(config.entity.legal_name)],
        ["Employer Identification Number (Box D)", _entity_field(config.entity.ein)],
        ["Street address, city, state, ZIP", _entity_field(config.entity.address)],
        ["Principal business activity / code (Boxes A-C)", _entity_activity(config)],
        ["Tax year", f"{year.year} ({year.start.isoformat()} through {year.end.isoformat()})"],
        ["Date business started (Box E)", config.entity.business_start_date.isoformat()],
        ["State of formation", config.entity.state_of_formation],
        ["Accounting method (Box H)", config.entity.method],
        ["Number of Schedules K-1 (Box I)", str(len(tax_return.members))],
    ]

    if tax_return.other_deductions:
        line20_total = sum((item.amount for item in tax_return.other_deductions), _ZERO)
        od_rows = [
            [
                item.label,
                money(item.amount),
                _format_accounts(item.accounts),
                item.note or "—",
            ]
            for item in tax_return.other_deductions
        ]
        od_rows.append([
            "**Total Line 20 Other Deductions**",
            f"**{money(line20_total)}**",
            "—",
            "Matches Page 1 line 20",
        ])
        other_ded_body = _md_table(["Label", "Amount", "Source GL Accounts", "Notes"], od_rows)
    else:
        other_ded_body = "No Line 20 other deductions ($0.00)."

    sched_l_rows = [[code, label, money(beg), money(end)] for code, label, beg, end in tax_return.schedule_l]

    checklist_items = [
        (
            "**Complete Form 1065 Schedule B (Other Information):** answer entity ownership, foreign/domestic, "
            "and partnership questions directly on the form."
        ),
        (
            "**BBA Centralized Partnership Audit Regime (Schedule B-2 / Partnership Representative):** "
            "complete **Schedule B-2** to elect out of the BBA audit regime under IRC §6221(b) if all partners are "
            "eligible, or designate the Partnership Representative (name, address, phone, TIN: `[enter on form]`) "
            "per the Operating Agreement."
        ),
        (
            "**Enter PII directly on the IRS forms / tax software:** enter entity EIN, mailing address, "
            "principal business activity code, and member SSNs/TINs (`[enter on form]`) at filing time; none are "
            "stored in git."
        ),
    ]
    if (de_note := _de_franchise_note(config)) is not None:
        checklist_items.append(de_note)

    parts = [
        f"# IRS Form 1065 Worksheet — Tax Year {year.year}{_draft_suffix(is_draft)}",
        _draft_banner(tax_return, is_draft),
        "## Entity & Return Header\n\n" + _md_table(["Field", "Value"], meta_rows),
        "## Page 1 — Income and Deductions (Lines 1a-23)\n\n" + _line_table(tax_return.federal_page1),
        "## Page 1, Line 20 — Itemized Other Deductions Statement\n\n" + other_ded_body,
        "## Schedule K — Partners' Distributive Share Items\n\n" + _line_table(tax_return.federal_schedule_k),
        "## Schedule L — Balance Sheets per Books\n\n"
        + _md_table(["Line", "Description", "Beginning of Tax Year", "End of Tax Year"], sched_l_rows),
        _render_m1_section("Schedule M-1 — Book-to-Tax Reconciliation", tax_return.federal_m1),
        _render_capital_section("Schedule M-2 — Analysis of Partners' Capital Accounts", tax_return, use_ca=False),
        "## Filing Checklist\n\n" + "\n".join(f"- {item}" for item in checklist_items),
    ]
    return _join_sections(parts)


def render_form_1065_lines_csv(tax_return: TaxReturn) -> bytes:
    """Render `form-1065-lines.csv` with every Page 1, Line 20, Schedule K, L, and M-1 line."""
    header = ["schedule", "line", "description", "amount", "beginning", "ending", "accounts", "note"]
    rows: list[list[str]] = []

    def _add_lines(schedule: str, lines: Sequence[LineAmount]) -> None:
        for line in lines:
            rows.append([
                schedule,
                line.code,
                line.label,
                money(line.amount),
                "",
                "",
                ";".join(line.accounts),
                line.note,
            ])

    _add_lines("page1", tax_return.federal_page1)
    _add_lines("other_deductions", tax_return.other_deductions)
    _add_lines("schedule_k", tax_return.federal_schedule_k)
    for code, label, beg, end in tax_return.schedule_l:
        rows.append(["schedule_l", code, label, "", money(beg), money(end), "", ""])
    _add_lines("schedule_m1", tax_return.federal_m1)
    return render_csv(header, rows)


def _require_ca_schedules(
    tax_return: TaxReturn,
) -> tuple[Decimal, tuple[LineAmount, ...], tuple[CaScheduleKLine, ...], tuple[LineAmount, ...]]:
    if (
        tax_return.ca_schedule_iw is None
        or tax_return.ca_schedule_b is None
        or tax_return.ca_schedule_k is None
        or tax_return.ca_m1 is None
    ):
        raise TaxError("CA is enabled in config.entity.states, but TaxReturn has no California schedules computed")
    return tax_return.ca_schedule_iw, tax_return.ca_schedule_b, tax_return.ca_schedule_k, tax_return.ca_m1


def _ca_schedule_k_table(lines: Sequence[CaScheduleKLine]) -> str:
    headers = ["Line", "Description", "(b) Federal", "(c) CA Adjustment", "(d) CA Total", "Source GL Accounts"]
    rows = [
        [
            line.code,
            line.label,
            money(line.federal),
            money(line.ca_adjustment),
            money(line.ca_total),
            _format_accounts(line.accounts),
        ]
        for line in lines
    ]
    return _md_table(headers, rows)


def render_ca_568_worksheet(tax_return: TaxReturn, config: TaxConfig, *, is_draft: bool) -> bytes:
    """Render `ca-form-568-worksheet.md` covering Schedule IW, B, K (568), M-1, M-2, and non-income filing notes."""
    ca_iw, ca_b, ca_k, ca_m1 = _require_ca_schedules(tax_return)
    year = tax_return.tax_year

    meta_rows = [
        ["LLC name", _entity_field(config.entity.legal_name)],
        ["FEIN", _entity_field(config.entity.ein)],
        ["California SOS File Number", _entity_field(config.entity.ca_sos_file_number)],
        ["Street address, city, state, ZIP", _entity_field(config.entity.address)],
        ["Tax year", f"{year.year} ({year.start.isoformat()} through {year.end.isoformat()})"],
        ["Date business started", config.entity.business_start_date.isoformat()],
        ["State of formation", config.entity.state_of_formation],
        ["Accounting method", config.entity.method],
    ]

    fee_note = (
        f"Total California income is `{money(ca_iw)}` (< `$250,000`), so the California LLC gross receipts fee is **$0**."
        if ca_iw < _CA_FEE_THRESHOLD
        else f"Total California income is `{money(ca_iw)}` (>= `$250,000`); determine the LLC gross receipts fee from Form 568 Schedule IW brackets."
    )
    iw_section = "\n\n".join([
        "## Schedule IW — Limited Liability Company Income Worksheet",
        _md_table(["Line", "Description", "Amount"], [["1", "Total California income", money(ca_iw)]]),
        fee_note,
    ])

    disallowed_accounts = sorted({
        acct
        for line in ca_k
        if line.ca_adjustment != _ZERO
        for acct in line.accounts
        if (mapping := config.accounts.get(acct)) is not None and mapping.ca_adjustment == "disallow"
    })
    disallowed_note = (
        f"California disallowances applied for GL account(s): {', '.join(disallowed_accounts)}."
        if disallowed_accounts
        else "No California expense disallowances applied."
    )

    notes = [
        (
            "**California Annual LLC Tax (FTB Form 3522):** separate **$800** annual LLC tax payment due by the "
            "15th day of the 4th month of the taxable year (April 15 for calendar-year LLCs)."
        ),
    ]
    if (de_note := _de_franchise_note(config)) is not None:
        notes.append(de_note)
    non_ca = [m for m in config.members if m.resident_state != "CA"]
    if non_ca:
        names = ", ".join(f"{m.name} ({m.resident_state})" for m in non_ca)
        notes.append(
            f"**Nonresident Member Consent (Form 3832):** verify Form 3832 and CA nonresident withholding for {names}."
        )

    parts = [
        f"# California FTB Form 568 Worksheet — Tax Year {year.year}{_draft_suffix(is_draft)}",
        _draft_banner(tax_return, is_draft),
        "## Entity Header\n\n" + _md_table(["Field", "Value"], meta_rows),
        iw_section,
        "## Schedule B — Income and Deductions (California Law)\n\n" + _line_table(ca_b) + "\n\n" + disallowed_note,
        "## Schedule K (568) — Members' Shares of Income, Deductions, Credits, etc.\n\n" + _ca_schedule_k_table(ca_k),
        _render_m1_section("Schedule M-1 — California Book-to-Tax Reconciliation", ca_m1),
        _render_capital_section(
            "Schedule M-2 — California Analysis of Members' Capital Accounts", tax_return, use_ca=True
        ),
        "## Non-Income Filings & Compliance Notes\n\n" + "\n".join(f"- {note}" for note in notes),
    ]
    return _join_sections(parts)


def render_ca_568_lines_csv(tax_return: TaxReturn) -> bytes:
    """Render `ca-form-568-lines.csv` covering Schedule IW, B, K (568), and M-1."""
    ca_iw, ca_b, ca_k, ca_m1 = _require_ca_schedules(tax_return)
    header = ["schedule", "line", "description", "federal", "ca_adjustment", "ca_total", "accounts"]
    rows: list[list[str]] = [["schedule_iw", "1", "Total California income", "", "", money(ca_iw), ""]]
    for line in ca_b:
        rows.append(["schedule_b", line.code, line.label, "", "", money(line.amount), ";".join(line.accounts)])
    for ca_line in ca_k:
        rows.append([
            "schedule_k",
            ca_line.code,
            ca_line.label,
            money(ca_line.federal),
            money(ca_line.ca_adjustment),
            money(ca_line.ca_total),
            ";".join(ca_line.accounts),
        ])
    for line in ca_m1:
        rows.append(["schedule_m1", line.code, line.label, "", "", money(line.amount), ""])
    return render_csv(header, rows)


def render_capital_accounts_csv(tax_return: TaxReturn, config: TaxConfig) -> bytes:
    """Render `capital-accounts.csv` with per-member Federal (and CA when enabled) capital rollforwards."""
    header = [
        "jurisdiction",
        "member_id",
        "member_name",
        "beginning",
        "contributed",
        "net_income_loss",
        "other_increase_decrease",
        "distributions",
        "ending",
    ]
    include_ca = "CA" in config.entity.states
    if include_ca:
        _require_ca_schedules(tax_return)

    def _cap_row(jurisdiction: str, cap: CapitalRollforward) -> list[str]:
        return [
            jurisdiction,
            cap.member_id,
            cap.member_name,
            money(cap.beginning),
            money(cap.contributed),
            money(cap.net_income_loss),
            money(cap.other_increase_decrease),
            money(cap.distributions),
            money(cap.ending),
        ]

    rows = [_cap_row("Federal", m.federal_capital) for m in tax_return.members]
    if include_ca:
        rows.extend(_cap_row("CA", m.ca_capital) for m in tax_return.members)
    return render_csv(header, rows)


def _capital_analysis_table(cap: CapitalRollforward) -> str:
    rows = [
        ["Beginning capital account", money(cap.beginning)],
        ["Capital contributed during the year", money(cap.contributed)],
        ["Current year net income (loss)", money(cap.net_income_loss)],
        ["Other increase (decrease)", money(cap.other_increase_decrease)],
        ["Withdrawals and distributions", money(cap.distributions)],
        ["Ending capital account", money(cap.ending)],
    ]
    return _md_table(["Item", "Amount"], rows)


def render_federal_k1(
    member: MemberK1,
    tax_return: TaxReturn,
    config: TaxConfig,
    *,
    is_draft: bool,
) -> bytes:
    """Render `k1/<id>-federal-k1.md` (IRS Schedule K-1 (Form 1065)) with PII placeholders."""
    year = tax_return.tax_year
    member_cfg = _member_config_map(config)[member.member_id]
    part1_rows = [
        ["A. Partnership's EIN", _entity_field(config.entity.ein)],
        ["B. Partnership's name, address, city, state, ZIP", _entity_name_and_address(config)],
        ["C. IRS Center where partnership filed return", "[enter on form]"],
    ]
    part2_rows = [
        ["E. Partner's SSN or TIN", "[enter on form]"],
        ["F. Partner's name", member.member_name],
        ["F. Partner's address, city, state, ZIP", "[enter on form]"],
        ["Partner resident state (from tax.toml)", member_cfg.resident_state],
        ["J. Share of profit", _format_share(member.profit_share)],
        ["J. Share of loss", _format_share(member.loss_share)],
        ["J. Share of capital", _format_share(member.capital_share)],
        ["K. Partner's share of liabilities (nonrecourse / qualified / recourse)", "[enter on form]"],
    ]
    parts = [
        f"# Schedule K-1 (Form 1065) — {member.member_name} ({year.year}){_draft_suffix(is_draft)}",
        _draft_banner(tax_return, is_draft),
        "## Part I — Information About the Partnership\n\n" + _md_table(["Box", "Value"], part1_rows),
        "## Part II — Information About the Partner\n\n" + _md_table(["Item", "Value"], part2_rows),
        "### Item L — Partner's Capital Account Analysis (Tax Basis)\n\n"
        + _capital_analysis_table(member.federal_capital),
        "## Part III — Partner's Share of Current Year Income, Deductions, Credits, and Other Items\n\n"
        + _line_table(member.lines),
    ]
    return _join_sections(parts)


def render_ca_k1(
    member: MemberK1,
    tax_return: TaxReturn,
    config: TaxConfig,
    *,
    is_draft: bool,
) -> bytes:
    """Render `k1/<id>-ca-k1.md` (California Schedule K-1 (568)) with PII placeholders."""
    _require_ca_schedules(tax_return)
    year = tax_return.tax_year
    member_cfg = _member_config_map(config)[member.member_id]
    header_rows = [
        ["Partnership's FEIN", _entity_field(config.entity.ein)],
        ["California SOS File Number", _entity_field(config.entity.ca_sos_file_number)],
        ["Partnership's name and address", _entity_name_and_address(config)],
        ["Member's SSN or ITIN", "[enter on form]"],
        ["Member's name", member.member_name],
        ["Member's address", "[enter on form]"],
        ["Member resident state (from tax.toml)", member_cfg.resident_state],
        ["Share of profit", _format_share(member.profit_share)],
        ["Share of loss", _format_share(member.loss_share)],
        ["Share of capital", _format_share(member.capital_share)],
    ]
    nonresident_note = (
        f"> **Nonresident CA Member ({member_cfg.resident_state}):** review California Form 3832 and nonresident withholding."
        if member_cfg.resident_state != "CA"
        else None
    )
    parts = [
        f"# California Schedule K-1 (Form 568) — {member.member_name} ({year.year}){_draft_suffix(is_draft)}",
        _draft_banner(tax_return, is_draft),
        nonresident_note,
        "## Partnership & Member Information\n\n" + _md_table(["Field", "Value"], header_rows),
        "## Item K — Member's Capital Account Analysis (California Tax Basis)\n\n"
        + _capital_analysis_table(member.ca_capital),
        "## Member's Share of Income, Deductions, Credits, etc.\n\n" + _ca_schedule_k_table(member.ca_lines),
    ]
    return _join_sections(parts)


@dataclasses.dataclass(frozen=True)
class _ManifestFileEntry:
    path: str
    description: str


def _expected_manifest_entries(tax_return: TaxReturn, config: TaxConfig) -> list[_ManifestFileEntry]:
    entries = [
        _ManifestFileEntry("trial-balance.csv", "Full-year trial balance (opening, period debit/credit, closing)."),
        _ManifestFileEntry("profit-and-loss.csv", "Full-year income and expenses in natural sign."),
        _ManifestFileEntry("balance-sheet.csv", "Balance sheet as of tax year end / cutoff."),
        _ManifestFileEntry("readiness-report.md", "Tax readiness audit (hard blockers and self-filer review items)."),
        _ManifestFileEntry(
            "form-1065-worksheet.md",
            "IRS Form 1065 worksheet (Page 1, Line 20 statement, Schedules K, L, M-1, M-2, and checklist).",
        ),
        _ManifestFileEntry("form-1065-lines.csv", "Machine-readable Form 1065 lines (Page 1, Schedules K, L, M-1)."),
        _ManifestFileEntry("capital-accounts.csv", "Per-member tax-basis capital rollforward."),
    ]
    include_ca = "CA" in config.entity.states
    if include_ca:
        entries.extend([
            _ManifestFileEntry(
                "ca-form-568-worksheet.md",
                "California FTB Form 568 worksheet (Schedule IW, B, K (568), M-1, M-2, and compliance notes).",
            ),
            _ManifestFileEntry("ca-form-568-lines.csv", "Machine-readable California Form 568 lines."),
        ])
    for member in tax_return.members:
        entries.append(
            _ManifestFileEntry(
                f"k1/{member.member_id}-federal-k1.md",
                f"Federal Schedule K-1 (1065) worksheet for {member.member_name}.",
            )
        )
        if include_ca:
            entries.append(
                _ManifestFileEntry(
                    f"k1/{member.member_id}-ca-k1.md",
                    f"California Schedule K-1 (568) worksheet for {member.member_name}.",
                )
            )
    return sorted(entries, key=lambda item: item.path)


def render_tax_manifest(
    tax_return: TaxReturn,
    report: TaxCheckReport,
    config: TaxConfig,
    company: str,
    site_url: str,
    generated_at: dt.datetime,
    is_draft: bool,
) -> bytes:
    """Render `MANIFEST.md` for an annual tax worksheet package."""
    year = tax_return.tax_year
    states_label = ", ".join(config.entity.states) if config.entity.states else "Federal only"
    meta_lines = [
        f"- **Tax year:** {year.year}, {year.start.isoformat()} through {year.end.isoformat()}",
        f"- **Company:** {company}",
        f"- **Site:** {site_url}",
        f"- **Structure & method:** {config.entity.structure}, {config.entity.method}",
        f"- **Formation:** {config.entity.state_of_formation} (business started {config.entity.business_start_date.isoformat()})",
        f"- **Filing states:** {states_label}",
        f"- **Generated:** {generated_at.astimezone(dt.UTC).strftime('%Y-%m-%d %H:%M UTC')}",
        f"- **Blockers:** {len(report.blockers)}",
        f"- **Review items:** {len(report.reviews)}",
    ]

    file_lines = [
        "- **`MANIFEST.md`** — this document.",
        "- **`SHA256SUMS`** — SHA-256 checksums for every other file in this package.",
        *[f"- **`{entry.path}`** — {entry.description}" for entry in _expected_manifest_entries(tax_return, config)],
    ]

    reminders = [
        "All sensitive identifiers (EIN, member SSNs/TINs, and mailing addresses) are omitted and marked `[enter on form]`.",
        "Complete Form 1065 Schedule B and Schedule B-2 (BBA audit-regime opt-out or Partnership Representative designation).",
    ]
    if "CA" in config.entity.states:
        reminders.append("California LLCs owe the $800 annual LLC tax (FTB Form 3522) plus any Schedule IW LLC fee.")
    if (de_note := _de_franchise_note(config)) is not None:
        reminders.append(de_note)

    verifying = (
        "## Verifying this package\n\n"
        "Run `sha256sum -c SHA256SUMS` from inside this directory. Every listed file should report `OK`. "
        "`MANIFEST.md` carries the generation timestamp above and is excluded from `SHA256SUMS` so identical "
        "ledger inputs always produce identical checksums."
    )

    parts = [
        f"# {company} — Tax Year {year.year} Worksheets{_draft_suffix(is_draft)}",
        _draft_banner(tax_return, is_draft),
        "\n".join(meta_lines),
        "## Files\n\n" + "\n".join(file_lines),
        "## Filing Reminders\n\n" + "\n".join(f"- {item}" for item in reminders),
        verifying,
    ]
    return _join_sections(parts)
