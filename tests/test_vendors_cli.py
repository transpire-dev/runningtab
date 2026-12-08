"""The `runningtab vendors` commands."""

from __future__ import annotations

import functools
import json
import os
import pathlib
import shutil

import httpx2
import pytest
from icedcoffee_sync.frappe.client import Client, SiteConfig
from typer.testing import CliRunner

from runningtab import cli
from runningtab.cli import app
from runningtab.dimension import install_vendor_dimension
from tests.conftest import EXAMPLE_BOOKS_DIR, VENDORS_TOML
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


# --- plan and apply ---------------------------------------------------------


def _books_with_vendors(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    books = tmp_path / "books"
    shutil.copytree(EXAMPLE_BOOKS_DIR, books)
    (books / "vendors.toml").write_text(VENDORS_TOML, encoding="utf-8")
    monkeypatch.setenv("RUNNINGTAB_BOOKS", str(books))


def _use_site(site: _Site, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Serve the commands from the fake; the list records whether each credential asked for was the reader's."""
    config = SiteConfig(url="https://x.test", api_key="k", api_secret="s")  # noqa: S106
    asked: list[bool] = []

    def site_config(books_site, target, *, readonly=False):
        asked.append(readonly)
        return config

    monkeypatch.setattr(cli, "site_config", site_config)
    monkeypatch.setattr(cli, "Client", lambda cfg: Client(cfg, transport=httpx2.MockTransport(site.handler)))
    return asked


def _supplier_site() -> _Site:
    site = _Site()
    site.documents[("Supplier", "Microsoft")] = {"supplier_name": "Microsoft", "disabled": 0}
    return site


def _posts(site: _Site) -> list[dict]:
    return [json.loads(r.content) for r in site.requests if r.method == "POST"]


def test_plan_shows_what_apply_would_create_and_writes_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _books_with_vendors(tmp_path, monkeypatch)
    site = _supplier_site()
    asked = _use_site(site, monkeypatch)
    result = runner.invoke(app, ["vendors", "plan", "--target", "test"])
    assert result.exit_code == 0, result.output
    assert "create 1" in result.output
    assert "+ JetBrains" in result.output
    assert asked == [True]
    assert [r for r in site.requests if r.method != "GET"] == []


def test_plan_require_empty_fails_while_a_supplier_is_missing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _books_with_vendors(tmp_path, monkeypatch)
    _use_site(_supplier_site(), monkeypatch)
    result = runner.invoke(app, ["vendors", "plan", "--target", "test", "--require-empty"])
    assert result.exit_code == 1
    assert "not every vendor has a Supplier" in result.output


def test_plan_require_empty_passes_when_every_supplier_exists(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _books_with_vendors(tmp_path, monkeypatch)
    site = _supplier_site()
    site.documents[("Supplier", "JetBrains")] = {"supplier_name": "JetBrains", "disabled": 0}
    _use_site(site, monkeypatch)
    result = runner.invoke(app, ["vendors", "plan", "--target", "test", "--require-empty"])
    assert result.exit_code == 0, result.output
    assert "every vendor has a Supplier" in result.output


def test_apply_creates_the_missing_supplier_as_the_bot(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _books_with_vendors(tmp_path, monkeypatch)
    site = _supplier_site()
    asked = _use_site(site, monkeypatch)
    result = runner.invoke(app, ["vendors", "apply", "--target", "test", "--yes"])
    assert result.exit_code == 0, result.output
    assert "created JetBrains" in result.output
    assert set(asked) == {False}
    assert _posts(site) == [{"supplier_name": "JetBrains", "supplier_type": "Company"}]


def test_apply_asks_before_writing(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _books_with_vendors(tmp_path, monkeypatch)
    site = _supplier_site()
    _use_site(site, monkeypatch)
    result = runner.invoke(app, ["vendors", "apply", "--target", "test"], input="n\n")
    assert result.exit_code == 1
    assert "aborted" in result.output
    assert _posts(site) == []


def test_apply_refuses_a_disabled_supplier_and_writes_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _books_with_vendors(tmp_path, monkeypatch)
    site = _Site()
    site.documents[("Supplier", "Microsoft")] = {"supplier_name": "Microsoft", "disabled": 1}
    _use_site(site, monkeypatch)
    result = runner.invoke(app, ["vendors", "apply", "--target", "test", "--yes"])
    assert result.exit_code == 1
    assert "Microsoft" in result.output
    assert "refusing to apply" in result.output
    assert _posts(site) == []


def test_plan_lists_a_supplier_the_file_does_not_name(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _books_with_vendors(tmp_path, monkeypatch)
    site = _supplier_site()
    site.documents[("Supplier", "Acme")] = {"supplier_name": "Acme", "disabled": 0}
    _use_site(site, monkeypatch)
    result = runner.invoke(app, ["vendors", "plan", "--target", "test"])
    assert "Acme" in result.output
    assert "left alone" in result.output


def test_apply_stops_when_a_supplier_appears_while_the_prompt_is_open(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _books_with_vendors(tmp_path, monkeypatch)
    site = _supplier_site()
    _use_site(site, monkeypatch)
    real_confirm = cli._confirm

    def person_adds_it_then_confirms(yes: bool, prompt: str) -> None:
        site.documents[("Supplier", "JetBrains")] = {"supplier_name": "JetBrains", "disabled": 0}
        real_confirm(yes, prompt)

    monkeypatch.setattr(cli, "_confirm", person_adds_it_then_confirms)
    result = runner.invoke(app, ["vendors", "apply", "--target", "test", "--yes"])
    assert result.exit_code == 1
    assert "changed since planning" in result.output
    assert _posts(site) == []


def test_a_site_refusing_the_supplier_insert_is_one_sentence_not_a_traceback(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _books_with_vendors(tmp_path, monkeypatch)
    site = _supplier_site()
    _use_site(site, monkeypatch)

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "POST":
            error = {"type": "PermissionError", "message": "No permission for Supplier"}
            return httpx2.Response(403, json={"errors": [error]})
        return site.handler(request)

    monkeypatch.setattr(cli, "Client", lambda cfg: Client(cfg, transport=httpx2.MockTransport(handler)))
    result = runner.invoke(app, ["vendors", "apply", "--target", "test", "--yes"])
    assert result.exit_code == 1
    assert "refused: the site said no to Supplier JetBrains: No permission for Supplier" in result.output
    assert "Traceback" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


@pytest.mark.parametrize("command", [["plan"], ["apply", "--yes"]])
def test_a_books_directory_without_vendors_toml_says_so(command: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    site = _supplier_site()
    _use_site(site, monkeypatch)
    result = runner.invoke(app, ["vendors", *command, "--target", "test"])
    assert result.exit_code == 1
    assert "no vendors.toml in" in result.output
    assert site.requests == []


def _three_vendors(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _books_with_vendors(tmp_path, monkeypatch)
    books = pathlib.Path(os.environ["RUNNINGTAB_BOOKS"])
    (books / "vendors.toml").write_text(
        VENDORS_TOML + '\n[vendors.Gadgetry]\ncard = ["cp_gadgetry"]\n', encoding="utf-8"
    )


def test_a_refusal_part_way_names_what_was_made_what_was_refused_and_what_was_not_tried(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _three_vendors(tmp_path, monkeypatch)
    site = _Site()
    _use_site(site, monkeypatch)
    posts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal posts
        if request.method == "POST":
            posts += 1
            if posts == 2:
                error = {"type": "DuplicateEntryError", "message": "Supplier JetBrains already exists"}
                return httpx2.Response(409, json={"errors": [error]})
        return site.handler(request)

    monkeypatch.setattr(cli, "Client", lambda cfg: Client(cfg, transport=httpx2.MockTransport(handler)))
    result = runner.invoke(app, ["vendors", "apply", "--target", "test", "--yes"])
    assert result.exit_code == 1
    assert "created Microsoft" in result.output
    assert "refused: the site said no to Supplier JetBrains: Supplier JetBrains already exists" in result.output
    assert "not attempted: Gadgetry" in result.output
    assert "created before the refusal: Microsoft" in result.output
    assert "Traceback" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def _two_suppliers_named(site: _Site) -> None:
    site.documents[("Supplier", "SUP-1")] = {"supplier_name": "JetBrains", "disabled": 0}
    site.documents[("Supplier", "SUP-2")] = {"supplier_name": " jetbrains", "disabled": 0}


def test_a_doubled_supplier_is_refused_by_plan_and_apply_naming_both(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _books_with_vendors(tmp_path, monkeypatch)
    site = _supplier_site()
    _two_suppliers_named(site)
    _use_site(site, monkeypatch)
    for command in (["plan"], ["apply", "--yes"]):
        result = runner.invoke(app, ["vendors", *command, "--target", "test"])
        assert result.exit_code == 1
        assert "SUP-1" in result.output
        assert "SUP-2" in result.output
    assert _posts(site) == []
