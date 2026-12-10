"""CLI tests for `runningtab tax check` and `runningtab tax export`."""

from __future__ import annotations

import builtins
import datetime as dt
import hashlib
import pathlib
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
from icedcoffee_sync.frappe.client import SiteConfig
from typer.testing import CliRunner

from runningtab import cli
from runningtab.chart import load_chart_entries
from runningtab.period.balances import TrialBalance, trial_balance
from runningtab.period.ledger import AccountIndex, GLRow, index_accounts
from runningtab.period.quarter import FiscalYear, TaxYear
from tests.conftest import EXAMPLE_BOOKS, PERIOD_ABBR

runner = CliRunner()

_COMPANY = "Example LLC"
_FY2026 = FiscalYear("2026", dt.date(2026, 1, 1), dt.date(2026, 12, 31))

_OPS = {
    "=": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    "in": lambda a, b: a in b,
}


def _fake_site_config(site: Any, target: Any, *, readonly: bool = False) -> SiteConfig:
    return SiteConfig(url="https://test-ledger.example", api_key="k", api_secret="s")  # noqa: S106


def _no_secret_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    def _tripwire(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Secret Manager should not be reached by this test")

    monkeypatch.setattr(cli, "site_config", _fake_site_config)
    monkeypatch.setattr("runningtab.site._fetch_test_credential", _tripwire)
    monkeypatch.setattr("runningtab.site._secret_payload", _tripwire)


def _acct_name(index: AccountIndex, number: str) -> str:
    for full_name, acct in index.items():
        if acct.number == number:
            return full_name
    raise KeyError(number)


def _gl_raw_rows(
    index: AccountIndex,
    voucher_no: str,
    posting_date: dt.date,
    legs: Sequence[tuple[str, Decimal, Decimal]],
) -> tuple[list[dict[str, Any]], list[GLRow]]:
    raw_rows: list[dict[str, Any]] = []
    gl_rows: list[GLRow] = []
    for idx, (number, debit, credit) in enumerate(legs, start=1):
        acct = _acct_name(index, number)
        name = f"GLE-{voucher_no}-{idx}"
        raw_rows.append({
            "name": name,
            "posting_date": posting_date.isoformat(),
            "account": acct,
            "party_type": None,
            "party": None,
            "debit": float(debit),
            "credit": float(credit),
            "voucher_type": "Journal Entry",
            "voucher_no": voucher_no,
            "against_voucher_type": None,
            "against_voucher": None,
            "due_date": None,
            "remarks": "",
            "is_opening": "No",
            "company": _COMPANY,
            "is_cancelled": 0,
        })
        gl_rows.append(
            GLRow(
                name=name,
                posting_date=posting_date,
                account=acct,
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
        )
    return raw_rows, gl_rows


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


class _FakeTaxClient:
    """In-memory Frappe read-only double implementing Client's context-manager interface."""

    def __init__(
        self,
        *,
        gl_raw: builtins.list[dict[str, Any]],
        tb_rows: builtins.list[dict[str, Any]],
        closed_through: dt.date | None = dt.date(2026, 12, 31),
        company: str = _COMPANY,
        abbr: str = PERIOD_ABBR,
    ) -> None:
        self._company = company
        self._abbr = abbr
        self._closed_through = closed_through
        self._tb_rows = tb_rows
        self._doctypes: dict[str, list[dict[str, Any]]] = {
            "Company": [{"name": company, "abbr": abbr}],
            "Fiscal Year": [
                {
                    "name": "2026",
                    "year_start_date": "2026-01-01",
                    "year_end_date": "2026-12-31",
                    "disabled": 0,
                    "year": "2026",
                    "company": None,
                }
            ],
            "GL Entry": gl_raw,
        }

    def __enter__(self) -> _FakeTaxClient:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def list(self, doctype: str, **kwargs: Any) -> builtins.list[dict[str, Any]]:
        return builtins.list(self.iter_all(doctype, **kwargs))

    def iter_all(self, doctype: str, **kwargs: Any) -> Any:
        rows = self._doctypes.get(doctype, [])
        for field, op, value in kwargs.get("filters", []):
            rows = [r for r in rows if field in r and _OPS[op](r[field], value)]
        return iter(rows)

    def get(self, doctype: str, name: str) -> Any:
        assert doctype == "Company"
        return {
            "name": name,
            "abbr": self._abbr,
            "accounts_frozen_till_date": self._closed_through.isoformat() if self._closed_through else None,
            "role_allowed_for_frozen_entries": None,
        }

    def call(self, dotted_path: str, params: dict[str, Any] | None = None) -> Any:
        assert dotted_path == "frappe.desk.query_report.run"
        assert params is not None and params["report_name"] == "Trial Balance"
        return {"result": self._tb_rows}


def _build_fake_client(
    extra_entries: Sequence[tuple[str, dt.date, Sequence[tuple[str, Decimal, Decimal]]]] = (),
    *,
    closed_through: dt.date | None = dt.date(2026, 12, 31),
) -> _FakeTaxClient:
    entries = load_chart_entries(EXAMPLE_BOOKS.chart_path)
    index = index_accounts([e.account for e in entries], PERIOD_ABBR)
    base_entries: list[tuple[str, dt.date, Sequence[tuple[str, Decimal, Decimal]]]] = [
        (
            "JV-CAP",
            dt.date(2026, 1, 15),
            [
                ("1111", Decimal("3000.00"), Decimal("0.00")),
                ("3110", Decimal("0.00"), Decimal("1000.00")),
                ("3120", Decimal("0.00"), Decimal("1000.00")),
                ("3130", Decimal("0.00"), Decimal("1000.00")),
            ],
        ),
        (
            "JV-REV",
            dt.date(2026, 6, 1),
            [
                ("1111", Decimal("9000.00"), Decimal("0.00")),
                ("4110", Decimal("0.00"), Decimal("9000.00")),
            ],
        ),
        (
            "JV-EXP",
            dt.date(2026, 8, 1),
            [
                ("5110", Decimal("1500.00"), Decimal("0.00")),
                ("1111", Decimal("0.00"), Decimal("1500.00")),
            ],
        ),
        *extra_entries,
    ]
    gl_raw: list[dict[str, Any]] = []
    gl_rows: list[GLRow] = []
    for voucher_no, posting_date, legs in base_entries:
        raw, parsed = _gl_raw_rows(index, voucher_no, posting_date, legs)
        gl_raw.extend(raw)
        gl_rows.extend(parsed)
    tb = trial_balance(gl_rows, index, TaxYear(2026), _FY2026)
    return _FakeTaxClient(
        gl_raw=gl_raw,
        tb_rows=_tb_report_rows(tb, index),
        closed_through=closed_through,
    )


def _verify_sha256sums(directory: pathlib.Path) -> None:
    sums_text = (directory / "SHA256SUMS").read_text(encoding="utf-8")
    lines = [line for line in sums_text.splitlines() if line.strip()]
    assert lines, "SHA256SUMS should list exported files"
    for line in lines:
        digest, relpath = line.split("  ", 1)
        actual = hashlib.sha256((directory / relpath).read_bytes()).hexdigest()
        assert actual == digest, f"checksum mismatch for {relpath}"


def test_tax_check_offline_example_books(monkeypatch: pytest.MonkeyPatch) -> None:
    def _tripwire(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("offline check must not contact ERPNext or Secret Manager")

    monkeypatch.setattr(cli, "site_config", _tripwire)
    monkeypatch.setattr(cli, "Client", _tripwire)

    result = runner.invoke(
        cli.app,
        ["--books", str(EXAMPLE_BOOKS.directory), "tax", "check", "--year", "2026", "--offline"],
    )
    assert result.exit_code == 0, result.output
    assert "tax.toml" in result.output


def test_tax_check_offline_with_target_makes_no_network_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    def _tripwire(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("offline check with --target must not contact ERPNext or Secret Manager")

    monkeypatch.setattr(cli, "site_config", _tripwire)
    monkeypatch.setattr(cli, "Client", _tripwire)
    monkeypatch.setattr("runningtab.site._fetch_test_credential", _tripwire)
    monkeypatch.setattr("runningtab.site._secret_payload", _tripwire)

    result = runner.invoke(
        cli.app,
        [
            "--books",
            str(EXAMPLE_BOOKS.directory),
            "tax",
            "check",
            "--target",
            "books",
            "--year",
            "2026",
            "--offline",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "tax.toml" in result.output


def test_tax_check_requires_target_without_offline() -> None:
    result = runner.invoke(
        cli.app,
        ["--books", str(EXAMPLE_BOOKS.directory), "tax", "check", "--year", "2026"],
    )
    assert result.exit_code == 2
    assert "--target" in result.output


def test_tax_check_live_reports_blockers_and_reviews(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_secret_manager(monkeypatch)
    monkeypatch.setattr(cli, "_today", lambda: dt.date(2027, 2, 15))
    fake = _build_fake_client([
        (
            "JV-SUSP",
            dt.date(2026, 9, 10),
            [("5299", Decimal("75.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("75.00"))],
        ),
        (
            "JV-MEAL",
            dt.date(2026, 9, 15),
            [("5207", Decimal("120.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("120.00"))],
        ),
    ])
    monkeypatch.setattr(cli, "Client", lambda config: fake)

    result = runner.invoke(
        cli.app,
        ["--books", str(EXAMPLE_BOOKS.directory), "tax", "check", "--target", "test", "--year", "2026"],
    )
    assert result.exit_code == 1
    assert "5299" in result.output
    assert "5207" in result.output


def test_tax_export_refuses_blockers_without_allow_draft(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_secret_manager(monkeypatch)
    monkeypatch.setattr(cli, "_today", lambda: dt.date(2027, 2, 15))
    monkeypatch.chdir(tmp_path)
    fake = _build_fake_client([
        (
            "JV-SUSP",
            dt.date(2026, 10, 5),
            [("5299", Decimal("100.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("100.00"))],
        ),
    ])
    monkeypatch.setattr(cli, "Client", lambda config: fake)

    refused = runner.invoke(
        cli.app,
        ["--books", str(EXAMPLE_BOOKS.directory), "tax", "export", "--target", "test", "--year", "2026"],
    )
    assert refused.exit_code == 1
    assert not (tmp_path / "2026-TAX").exists()
    assert not (tmp_path / "2026-TAX-DRAFT").exists()
    assert "--allow-draft" in refused.output

    draft = runner.invoke(
        cli.app,
        [
            "--books",
            str(EXAMPLE_BOOKS.directory),
            "tax",
            "export",
            "--target",
            "test",
            "--year",
            "2026",
            "--allow-draft",
        ],
    )
    assert draft.exit_code == 0, draft.output
    draft_dir = tmp_path / "2026-TAX-DRAFT"
    assert draft_dir.is_dir()
    assert "DRAFT" in (draft_dir / "MANIFEST.md").read_text(encoding="utf-8")
    _verify_sha256sums(draft_dir)


def test_tax_export_clean_writes_final_package(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_secret_manager(monkeypatch)
    monkeypatch.setattr(cli, "_today", lambda: dt.date(2027, 2, 15))
    monkeypatch.chdir(tmp_path)
    fake = _build_fake_client()
    monkeypatch.setattr(cli, "Client", lambda config: fake)

    result = runner.invoke(
        cli.app,
        ["--books", str(EXAMPLE_BOOKS.directory), "tax", "export", "--target", "test", "--year", "2026"],
    )
    assert result.exit_code == 0, result.output
    final_dir = tmp_path / "2026-TAX"
    assert final_dir.is_dir()
    manifest = (final_dir / "MANIFEST.md").read_text(encoding="utf-8")
    assert "DRAFT" not in manifest
    assert (final_dir / "form-1065-worksheet.md").is_file()
    assert (final_dir / "ca-form-568-worksheet.md").is_file()
    _verify_sha256sums(final_dir)


def test_tax_export_before_year_end_writes_draft_automatically(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_secret_manager(monkeypatch)
    monkeypatch.setattr(cli, "_today", lambda: dt.date(2026, 11, 15))
    monkeypatch.chdir(tmp_path)
    fake = _build_fake_client(closed_through=dt.date(2026, 9, 30))
    monkeypatch.setattr(cli, "Client", lambda config: fake)

    result = runner.invoke(
        cli.app,
        ["--books", str(EXAMPLE_BOOKS.directory), "tax", "export", "--target", "test", "--year", "2026"],
    )
    assert result.exit_code == 0, result.output
    draft_dir = tmp_path / "2026-TAX-DRAFT"
    assert draft_dir.is_dir()
    assert "DRAFT" in (draft_dir / "MANIFEST.md").read_text(encoding="utf-8")
    _verify_sha256sums(draft_dir)


def test_tax_export_custom_output_and_refuses_existing(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_secret_manager(monkeypatch)
    monkeypatch.setattr(cli, "_today", lambda: dt.date(2027, 2, 15))
    fake = _build_fake_client()
    monkeypatch.setattr(cli, "Client", lambda config: fake)
    out = tmp_path / "custom-tax-pkg"

    first = runner.invoke(
        cli.app,
        [
            "--books",
            str(EXAMPLE_BOOKS.directory),
            "tax",
            "export",
            "--target",
            "test",
            "--year",
            "2026",
            "--output",
            str(out),
        ],
    )
    assert first.exit_code == 0, first.output
    assert out.is_dir()
    _verify_sha256sums(out)

    second = runner.invoke(
        cli.app,
        [
            "--books",
            str(EXAMPLE_BOOKS.directory),
            "tax",
            "export",
            "--target",
            "test",
            "--year",
            "2026",
            "--output",
            str(out),
        ],
    )
    assert second.exit_code == 1
    assert "already exists" in second.output


def test_tax_check_rejects_invalid_as_of() -> None:
    result = runner.invoke(
        cli.app,
        [
            "--books",
            str(EXAMPLE_BOOKS.directory),
            "tax",
            "check",
            "--year",
            "2026",
            "--as-of",
            "2027-01-01",
            "--offline",
        ],
    )
    assert result.exit_code == 2
    assert "--as-of" in result.output


def test_tax_export_allow_draft_post_year_end_without_blockers_still_refuses_excluded_activity(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_secret_manager(monkeypatch)
    monkeypatch.setattr(cli, "_today", lambda: dt.date(2027, 2, 15))
    monkeypatch.chdir(tmp_path)
    fake = _build_fake_client([
        (
            "JV-EXCL-IN",
            dt.date(2026, 6, 5),
            [("1310", Decimal("500.00"), Decimal("0.00")), ("1111", Decimal("0.00"), Decimal("500.00"))],
        ),
        (
            "JV-EXCL-OUT",
            dt.date(2026, 6, 10),
            [("1111", Decimal("500.00"), Decimal("0.00")), ("1310", Decimal("0.00"), Decimal("500.00"))],
        ),
    ])
    monkeypatch.setattr(cli, "Client", lambda config: fake)

    result = runner.invoke(
        cli.app,
        [
            "--books",
            str(EXAMPLE_BOOKS.directory),
            "tax",
            "export",
            "--target",
            "test",
            "--year",
            "2026",
            "--allow-draft",
        ],
    )
    assert result.exit_code == 1
    assert "0 blocker(s)" in result.output
    assert "1310" in result.output
    assert not (tmp_path / "2026-TAX").exists()
    assert not (tmp_path / "2026-TAX-DRAFT").exists()
