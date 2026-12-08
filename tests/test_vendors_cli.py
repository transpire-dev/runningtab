"""The `runningtab vendors` commands."""

from __future__ import annotations

import httpx2
import pytest
from icedcoffee_sync.frappe.client import Client, SiteConfig
from typer.testing import CliRunner

from runningtab import cli
from runningtab.cli import app
from tests.test_mercury_posting import _Site

runner = CliRunner()


def _site_with_fields(*, allow_on_submit: int) -> _Site:
    site = _Site()
    site.documents[("Accounts Settings", "Accounts Settings")] = {
        "repost_allowed_types": [{"document_type": "Journal Entry"}]
    }
    # ERPNext's background job has already run by the time the command polls.
    for doctype in ("Journal Entry Account", "GL Entry"):
        site.documents[("Custom Field", f"{doctype}-vendor")] = {
            "dt": doctype,
            "fieldname": "vendor",
            "allow_on_submit": allow_on_submit,
        }
    return site


def _use(site: _Site, monkeypatch: pytest.MonkeyPatch) -> None:
    config = SiteConfig(url="https://x.test", api_key="k", api_secret="s")  # noqa: S106
    monkeypatch.setattr(cli, "admin_config", lambda books_site, target: config)
    monkeypatch.setattr(cli, "Client", lambda cfg: Client(cfg, transport=httpx2.MockTransport(site.handler)))


def test_install_dimension_reports_what_it_created(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(_site_with_fields(allow_on_submit=1), monkeypatch)
    result = runner.invoke(app, ["vendors", "install-dimension", "--target", "test", "--yes"])
    assert result.exit_code == 0, result.output
    assert "created" in result.output
    assert "vendor" in result.output
    assert "cannot be backfilled" not in result.output


def test_install_dimension_warns_when_submitted_entries_cannot_be_backfilled(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(_site_with_fields(allow_on_submit=0), monkeypatch)
    result = runner.invoke(app, ["vendors", "install-dimension", "--target", "test", "--yes"])
    assert result.exit_code == 0, result.output
    assert "cannot be backfilled" in result.output


def test_install_dimension_refuses_when_repost_types_lack_journal_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _Site()
    site.documents[("Accounts Settings", "Accounts Settings")] = {"repost_allowed_types": []}
    _use(site, monkeypatch)
    result = runner.invoke(app, ["vendors", "install-dimension", "--target", "test", "--yes"])
    assert result.exit_code == 1
    assert "repost" in result.output
