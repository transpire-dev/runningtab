"""The `runningtab vendors` commands."""

from __future__ import annotations

import functools

import httpx2
import pytest
from icedcoffee_sync.frappe.client import Client, SiteConfig
from typer.testing import CliRunner

from runningtab import cli
from runningtab.cli import app
from runningtab.dimension import install_vendor_dimension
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


def test_a_site_refusing_the_insert_is_one_sentence_not_a_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _Site()
    site.documents[("Accounts Settings", "Accounts Settings")] = {
        "repost_allowed_types": [{"document_type": "Journal Entry"}]
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST" and request.url.path.replace("%20", " ").endswith("/Accounting Dimension"):
            error = {"type": "PermissionError", "message": "No permission for Accounting Dimension"}
            return httpx2.Response(403, json={"errors": [error]})
        return site.handler(request)

    config = SiteConfig(url="https://x.test", api_key="k", api_secret="s")  # noqa: S106
    monkeypatch.setattr(cli, "admin_config", lambda books_site, target: config)
    monkeypatch.setattr(cli, "Client", lambda cfg: Client(cfg, transport=httpx2.MockTransport(handler)))
    result = runner.invoke(app, ["vendors", "install-dimension", "--target", "test", "--yes"])
    assert result.exit_code == 1
    assert "refused: the site said no: No permission for Accounting Dimension" in result.output
    assert "Traceback" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_a_wait_that_runs_out_says_the_dimension_was_created_and_to_run_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The seam is the command's timeout and sleep: the real install runs, with no time to wait.
    site = _Site()
    site.documents[("Accounts Settings", "Accounts Settings")] = {
        "repost_allowed_types": [{"document_type": "Journal Entry"}]
    }
    _use(site, monkeypatch)
    impatient = functools.partial(install_vendor_dimension, timeout_s=0.0, sleep=lambda _s: None)
    monkeypatch.setattr(cli, "install_vendor_dimension", impatient)
    result = runner.invoke(app, ["vendors", "install-dimension", "--target", "test", "--yes"])
    assert result.exit_code == 1
    assert "incomplete:" in result.output
    assert "was created" in result.output
    assert "Journal Entry Account, GL Entry" in result.output
    assert "run this command again" in result.output
    assert "refused" not in result.output
