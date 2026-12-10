"""Build and atomically write a checksummed annual tax worksheet package."""

from __future__ import annotations

import dataclasses
import os
import pathlib
import shutil
import tempfile

from runningtab.period.balances import TrialBalance, balance_sheet_csv, profit_and_loss_csv, trial_balance_csv
from runningtab.period.package import sha256sums
from runningtab.tax import TaxError
from runningtab.tax.check import TaxCheckReport
from runningtab.tax.compute import TaxReturn
from runningtab.tax.config import TaxConfig
from runningtab.tax.render import (
    render_ca_568_lines_csv,
    render_ca_568_worksheet,
    render_ca_k1,
    render_capital_accounts_csv,
    render_federal_k1,
    render_form_1065_lines_csv,
    render_form_1065_worksheet,
    render_readiness_report,
)
from runningtab.tax.render import render_tax_manifest as render_tax_manifest


@dataclasses.dataclass(frozen=True)
class TaxPackage:
    """Every deterministic content file for an annual tax worksheet export."""

    files: dict[str, bytes]
    is_draft: bool


def build_tax_package(
    tb: TrialBalance,
    tax_return: TaxReturn,
    report: TaxCheckReport,
    config: TaxConfig,
    is_draft: bool,
) -> TaxPackage:
    """Assemble every deterministic CSV and Markdown worksheet for a tax year export."""
    include_ca = "CA" in config.entity.states
    files: dict[str, bytes] = {
        "trial-balance.csv": trial_balance_csv(tb),
        "profit-and-loss.csv": profit_and_loss_csv(tb),
        "balance-sheet.csv": balance_sheet_csv(tb),
        "readiness-report.md": render_readiness_report(report, is_draft=is_draft),
        "form-1065-worksheet.md": render_form_1065_worksheet(tax_return, config, is_draft=is_draft),
        "form-1065-lines.csv": render_form_1065_lines_csv(tax_return),
        "capital-accounts.csv": render_capital_accounts_csv(tax_return, config),
    }
    if include_ca:
        files["ca-form-568-worksheet.md"] = render_ca_568_worksheet(tax_return, config, is_draft=is_draft)
        files["ca-form-568-lines.csv"] = render_ca_568_lines_csv(tax_return)

    for member in tax_return.members:
        files[f"k1/{member.member_id}-federal-k1.md"] = render_federal_k1(member, tax_return, config, is_draft=is_draft)
        if include_ca:
            files[f"k1/{member.member_id}-ca-k1.md"] = render_ca_k1(member, tax_return, config, is_draft=is_draft)

    return TaxPackage(files=dict(sorted(files.items())), is_draft=is_draft)


def write_tax_package(directory: pathlib.Path, package: TaxPackage, manifest: bytes) -> None:
    """Write a new tax package directory atomically; never overwrites an existing directory."""
    if "MANIFEST.md" in package.files or "SHA256SUMS" in package.files:
        raise TaxError("package.files must not contain MANIFEST.md or SHA256SUMS")
    try:
        directory.mkdir()
    except FileExistsError:
        raise TaxError(f"{directory} already exists; move it aside or choose another --output") from None

    staging: pathlib.Path | None = None
    try:
        staging = pathlib.Path(tempfile.mkdtemp(dir=directory.parent, prefix=f".{directory.name}.partial-"))
        for path, data in package.files.items():
            target = staging / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (staging / "MANIFEST.md").write_bytes(manifest)
        (staging / "SHA256SUMS").write_bytes(sha256sums(package.files))
        os.replace(staging, directory)
    except Exception:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        if directory.exists() and not any(directory.iterdir()):
            directory.rmdir()
        raise
