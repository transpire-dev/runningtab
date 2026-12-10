"""Worksheet rendering and atomic checksummed package writer (`tax.render`, `tax.package`) tests."""

from __future__ import annotations

import csv
import dataclasses
import datetime as dt
import hashlib
import io
import os
import pathlib
import tempfile
from collections.abc import Sequence
from decimal import Decimal
from fractions import Fraction

import pytest

from runningtab.chart import load_chart
from runningtab.period.balances import TrialBalance, trial_balance
from runningtab.period.csvfmt import money
from runningtab.period.ledger import AccountIndex, GLRow, index_accounts
from runningtab.period.package import sha256sums
from runningtab.period.quarter import FiscalYear, TaxYear
from runningtab.tax import TaxError
from runningtab.tax.check import TaxCheckReport, TaxFinding
from runningtab.tax.compute import TaxReturn, compute_tax_return
from runningtab.tax.config import (
    AccountTaxMap,
    EntityConfig,
    MemberConfig,
    TaxConfig,
    validate_tax_config,
)
from runningtab.tax.package import TaxPackage, build_tax_package, write_tax_package
from runningtab.tax.render import render_tax_manifest
from tests.conftest import EXAMPLE_BOOKS, PERIOD_ABBR

_FY2026 = FiscalYear("2026", dt.date(2026, 1, 1), dt.date(2026, 12, 31))
_TAX_YEAR = TaxYear(2026, as_of=dt.date(2026, 12, 10))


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


def _sample_config(*, states: tuple[str, ...] = ("CA",), state_of_formation: str = "DE") -> TaxConfig:
    chart = load_chart(EXAMPLE_BOOKS.chart_path)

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
            note="Verify CA IRC §174A conformity before filing Form 568.",
        ),
        _acct("5220", "deductions.12"),
        _acct("5221", "schedule_k.10"),
        _acct("5222", "deductions.20", other_deduction_label="Vehicle expenses"),
        _acct("5223", "deductions.15"),
        _acct("5299", "excluded"),
    ]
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
        ),
    )
    config = TaxConfig(
        entity=EntityConfig(
            structure="partnership",
            method="accrual",
            states=states,
            active_business=True,
            business_start_date=dt.date(2026, 7, 27),
            state_of_formation=state_of_formation,
        ),
        members=members,
        accounts={a.number: a for a in account_list},
    )
    validate_tax_config(config, chart)
    return config


def _sample_inputs(
    *,
    states: tuple[str, ...] = ("CA",),
    state_of_formation: str = "DE",
    tax_year: TaxYear = _TAX_YEAR,
) -> tuple[TrialBalance, TaxReturn, TaxCheckReport, TaxConfig]:
    index = _chart_index()
    rows = [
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
                ("1111", Decimal("100.00"), Decimal("0.00")),
                ("4210", Decimal("0.00"), Decimal("100.00")),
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
    tb = trial_balance(rows, index, tax_year, _FY2026)
    config = _sample_config(states=states, state_of_formation=state_of_formation)
    tax_return = compute_tax_return(tb, config, tax_year)
    report = TaxCheckReport(
        tax_year=tax_year,
        findings=(
            TaxFinding(
                kind="partial_deduction",
                severity="review",
                detail="Partially deductible expenses (5207): 1 GL entry(s) totaling 100.00 (50.00 nondeductible).",
            ),
        ),
    )
    return tb, tax_return, report, config


def test_build_tax_package_file_set_and_contents() -> None:
    tb, tax_return, report, config = _sample_inputs()
    expected_files = {
        "trial-balance.csv",
        "profit-and-loss.csv",
        "balance-sheet.csv",
        "readiness-report.md",
        "form-1065-worksheet.md",
        "form-1065-lines.csv",
        "ca-form-568-worksheet.md",
        "ca-form-568-lines.csv",
        "capital-accounts.csv",
        "k1/alice-federal-k1.md",
        "k1/alice-ca-k1.md",
        "k1/bob-federal-k1.md",
        "k1/bob-ca-k1.md",
        "k1/carol-federal-k1.md",
        "k1/carol-ca-k1.md",
    }

    pkg1 = build_tax_package(tb, tax_return, report, config, is_draft=False)
    pkg2 = build_tax_package(tb, tax_return, report, config, is_draft=False)

    assert isinstance(pkg1, TaxPackage)
    assert not pkg1.is_draft
    assert set(pkg1.files) == expected_files
    assert pkg1.files == pkg2.files
    assert sha256sums(pkg1.files) == sha256sums(pkg2.files)

    # Final package carries no DRAFT marker in any worksheet
    for path, content in pkg1.files.items():
        if path.endswith(".md"):
            assert "DRAFT" not in content.decode("utf-8"), f"unexpected DRAFT marker in final {path}"

    # Form 1065 worksheet checks
    f1065 = pkg1.files["form-1065-worksheet.md"].decode("utf-8")
    assert "[enter on form]" in f1065
    assert "Page 1" in f1065
    assert "Other Deductions" in f1065
    assert "5219" in f1065
    assert "Verify CA IRC §174A conformity before filing Form 568." in f1065
    assert "5207" in f1065
    assert "Schedule K" in f1065
    assert "Schedule L" in f1065
    assert "Schedule M-1" in f1065
    assert "Schedule M-2" in f1065
    assert "Schedule B" in f1065
    assert "Schedule B-2" in f1065
    assert "BBA" in f1065
    assert "Partnership Representative" in f1065

    # CA Form 568 worksheet checks
    ca568 = pkg1.files["ca-form-568-worksheet.md"].decode("utf-8")
    assert "[enter on form]" in ca568
    assert "Schedule IW" in ca568
    assert "$0" in ca568
    assert "250,000" in ca568
    assert "Schedule B" in ca568
    assert "Schedule K" in ca568
    assert "Federal" in ca568
    assert "CA Adjustment" in ca568
    assert "CA Total" in ca568
    assert "Schedule M-1" in ca568
    assert "800" in ca568
    assert "3522" in ca568
    assert "Delaware" in ca568
    assert "300" in ca568
    assert "June 1" in ca568
    assert "California disallowances applied for GL account(s): 5212." in ca568
    disallowance_line = next(line for line in ca568.splitlines() if "California disallowances applied" in line)
    assert "5212" in disallowance_line
    assert "5207" not in disallowance_line

    # K-1 checks: PII placeholders + exact cent allocations + Item L / Item K capital rollforward
    alice_fed_k1 = pkg1.files["k1/alice-federal-k1.md"].decode("utf-8")
    assert "[enter on form]" in alice_fed_k1
    assert "Alice Member" in alice_fed_k1
    assert "Item L" in alice_fed_k1
    alice_member = next(m for m in tax_return.members if m.member_id == "alice")
    assert money(alice_member.federal_capital.ending) in alice_fed_k1
    assert money(alice_member.lines[0].amount) in alice_fed_k1

    alice_ca_k1 = pkg1.files["k1/alice-ca-k1.md"].decode("utf-8")
    assert "[enter on form]" in alice_ca_k1
    assert "Alice Member" in alice_ca_k1
    assert "Item K" in alice_ca_k1
    assert money(alice_member.ca_capital.ending) in alice_ca_k1
    assert money(alice_member.ca_lines[0].ca_total) in alice_ca_k1

    # Capital accounts CSV has 6 rows (3 Federal + 3 CA)
    cap_rows = list(csv.DictReader(io.StringIO(pkg1.files["capital-accounts.csv"].decode("utf-8"))))
    assert len(cap_rows) == 6
    fed_end_sum = sum(Decimal(r["ending"]) for r in cap_rows if r["jurisdiction"] == "Federal")
    ca_end_sum = sum(Decimal(r["ending"]) for r in cap_rows if r["jurisdiction"] == "CA")
    assert fed_end_sum == Decimal("1600.00")
    assert ca_end_sum == Decimal("1600.00")

    # Form 1065 CSV and CA 568 CSV parse cleanly with expected lines
    f1065_csv = list(csv.DictReader(io.StringIO(pkg1.files["form-1065-lines.csv"].decode("utf-8"))))
    assert any(r["schedule"] == "page1" and r["line"] == "23" and r["amount"] == "-1150.00" for r in f1065_csv)
    assert any(r["schedule"] == "other_deductions" and "5219" in r["accounts"] for r in f1065_csv)
    assert any(r["schedule"] == "schedule_l" and r["line"] == "21" and r["ending"] == "1600.00" for r in f1065_csv)

    ca568_csv = list(csv.DictReader(io.StringIO(pkg1.files["ca-form-568-lines.csv"].decode("utf-8"))))
    assert any(r["schedule"] == "schedule_iw" and r["ca_total"] == "100.00" for r in ca568_csv)
    assert any(
        r["schedule"] == "schedule_k"
        and r["line"] == "1"
        and r["federal"] == "-1150.00"
        and r["ca_adjustment"] == "800.00"
        and r["ca_total"] == "-350.00"
        for r in ca568_csv
    )

    # Manifest for final export has no DRAFT
    final_manifest = render_tax_manifest(
        tax_return=tax_return,
        report=report,
        config=config,
        company="Transpire LLC",
        site_url="https://erp.example.com",
        generated_at=dt.datetime(2027, 2, 1, 12, 0, tzinfo=dt.UTC),
        is_draft=False,
    ).decode("utf-8")
    assert "DRAFT" not in final_manifest
    assert "sha256sum -c SHA256SUMS" in final_manifest


def test_build_tax_package_omits_ca_when_not_configured() -> None:
    tb, tax_return, report, config = _sample_inputs(states=(), tax_year=TaxYear(2026))
    pkg = build_tax_package(tb, tax_return, report, config, is_draft=False)

    assert "ca-form-568-worksheet.md" not in pkg.files
    assert "ca-form-568-lines.csv" not in pkg.files
    assert all(not path.endswith("-ca-k1.md") for path in pkg.files)
    assert "k1/alice-federal-k1.md" in pkg.files
    assert "300" in pkg.files["form-1065-worksheet.md"].decode("utf-8")  # DE franchise tax note


def test_write_tax_package_draft_and_refusal(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tb, tax_return, report, config = _sample_inputs()
    pkg = build_tax_package(tb, tax_return, report, config, is_draft=True)
    manifest = render_tax_manifest(
        tax_return=tax_return,
        report=report,
        config=config,
        company="Transpire LLC",
        site_url="https://erp.example.com",
        generated_at=dt.datetime(2026, 12, 10, 18, 0, tzinfo=dt.UTC),
        is_draft=True,
    )

    assert "DRAFT" in manifest.decode("utf-8")
    for path, content in pkg.files.items():
        if path.endswith(".md"):
            assert "DRAFT" in content.decode("utf-8"), f"missing DRAFT banner in {path}"

    target = tmp_path / "2026-TAX-DRAFT"
    write_tax_package(target, pkg, manifest)

    # Only the target directory exists in tmp_path (no leftover staging dir)
    assert [p.name for p in tmp_path.iterdir()] == ["2026-TAX-DRAFT"]
    assert (target / "MANIFEST.md").read_bytes() == manifest

    # SHA256SUMS covers package.files only (excludes MANIFEST.md) and verifies every file
    sums_text = (target / "SHA256SUMS").read_text(encoding="utf-8")
    assert "MANIFEST.md" not in sums_text
    verified_paths: set[str] = set()
    for line in sums_text.splitlines():
        digest, relpath = line.split("  ", 1)
        verified_paths.add(relpath)
        assert hashlib.sha256((target / relpath).read_bytes()).hexdigest() == digest
    assert verified_paths == set(pkg.files)

    # Refuses to overwrite an existing directory without leaving partial staging artifacts
    with pytest.raises(TaxError, match="already exists"):
        write_tax_package(target, pkg, manifest)
    assert [p.name for p in tmp_path.iterdir()] == ["2026-TAX-DRAFT"]

    # Failure mid-write leaves neither destination nor temp directory behind
    failed_target = tmp_path / "2026-TAX-FAILED"
    real_write_bytes = pathlib.Path.write_bytes
    calls = 0

    def flaky_write_bytes(self: pathlib.Path, data: bytes) -> int:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError("disk full")
        return real_write_bytes(self, data)

    monkeypatch.setattr(pathlib.Path, "write_bytes", flaky_write_bytes)
    with pytest.raises(OSError, match="disk full"):
        write_tax_package(failed_target, pkg, manifest)

    assert not failed_target.exists()
    assert [p.name for p in tmp_path.iterdir()] == ["2026-TAX-DRAFT"]

    # Failed mkdtemp does not strand an empty reserved directory
    monkeypatch.undo()
    mkdtemp_target = tmp_path / "2026-TAX-MKDTEMP-FAIL"

    def failing_mkdtemp(*args, **kwargs):
        raise OSError("no space left on device")

    monkeypatch.setattr(tempfile, "mkdtemp", failing_mkdtemp)
    with pytest.raises(OSError, match="no space left on device"):
        write_tax_package(mkdtemp_target, pkg, manifest)

    assert not mkdtemp_target.exists()
    assert [p.name for p in tmp_path.iterdir()] == ["2026-TAX-DRAFT"]


def test_write_tax_package_preserves_intruder_on_os_replace_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tb, tax_return, report, config = _sample_inputs()
    pkg = build_tax_package(tb, tax_return, report, config, is_draft=True)
    manifest = b"# DRAFT\n"
    target = tmp_path / "2026-TAX-DRAFT"
    real_replace = os.replace
    intruder = b"concurrent file"

    def sneaky_replace(src, dst, *args, **kwargs):
        pathlib.Path(dst, "intruder.txt").write_bytes(intruder)
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", sneaky_replace)
    with pytest.raises(OSError):
        write_tax_package(target, pkg, manifest)

    assert target.exists()
    assert (target / "intruder.txt").read_bytes() == intruder
    # Staging directory was cleaned up
    assert [p.name for p in tmp_path.iterdir()] == ["2026-TAX-DRAFT"]


def test_build_tax_package_rejects_mismatched_ca_state() -> None:
    tb, tax_return, report, config = _sample_inputs(states=("CA",))
    no_ca_return = dataclasses.replace(tax_return, ca_schedule_k=None)
    with pytest.raises(TaxError, match="CA"):
        build_tax_package(tb, no_ca_return, report, config, is_draft=True)


def test_render_tax_manifest_handles_non_ca_and_blockers() -> None:
    _tb, tax_return, _, config = _sample_inputs(states=(), tax_year=TaxYear(2026))
    report = TaxCheckReport(
        tax_year=TaxYear(2026),
        findings=(TaxFinding(kind="suspense", severity="blocker", detail="5299 has balance"),),
    )
    manifest = render_tax_manifest(
        tax_return=tax_return,
        report=report,
        config=config,
        company="Transpire LLC",
        site_url="https://erp.example.com",
        generated_at=dt.datetime(2027, 2, 1, 12, 0, tzinfo=dt.UTC),
        is_draft=True,
    ).decode("utf-8")
    assert "DRAFT" in manifest
    assert "ca-form-568-worksheet.md" not in manifest
    assert "Blockers:** 1" in manifest


def test_nonresident_ca_member_and_high_iw_fee_notes(tmp_path: pathlib.Path) -> None:
    tb, tax_return, report, config = _sample_inputs()
    updated_members = (
        dataclasses.replace(config.members[0], resident_state="NV"),
        *config.members[1:],
    )
    nonres_config = dataclasses.replace(config, members=updated_members)
    high_iw_return = dataclasses.replace(tax_return, ca_schedule_iw=Decimal("300000.00"), other_deductions=())

    pkg = build_tax_package(tb, high_iw_return, report, nonres_config, is_draft=False)
    ca568 = pkg.files["ca-form-568-worksheet.md"].decode("utf-8")
    assert "Form 3832" in ca568
    assert "Alice Member (NV)" in ca568
    assert ">= `$250,000`" in ca568
    assert "No Line 20 other deductions ($0.00)." in pkg.files["form-1065-worksheet.md"].decode("utf-8")
    assert "Form 3832" in pkg.files["k1/alice-ca-k1.md"].decode("utf-8")

    bad_pkg = TaxPackage(files={"MANIFEST.md": b"bad"}, is_draft=True)
    with pytest.raises(TaxError, match=r"MANIFEST\.md"):
        write_tax_package(tmp_path / "bad-pkg", bad_pkg, b"# manifest\n")
