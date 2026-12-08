"""The `runningtab vendors` commands."""

from __future__ import annotations

import functools
import itertools
import json
import os
import pathlib
import re
import shutil
from decimal import Decimal

import httpx2
import pytest
from icedcoffee_sync.frappe.client import Client, SiteConfig
from typer.testing import CliRunner

from runningtab import cli
from runningtab.cli import app
from runningtab.dimension import install_vendor_dimension
from runningtab.mercury.entries import half_done
from runningtab.mercury.ingest import read_everything
from tests.conftest import EXAMPLE_BOOKS_DIR, VENDORS_TOML
from tests.test_mercury_backfill import post_line
from tests.test_mercury_entries import FIELD, repost, repost_ready, submit
from tests.test_mercury_ingest import _Bank, _mercury_for
from tests.test_mercury_posting import _Site
from tests.test_mercury_vouchers import rows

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
        VENDORS_TOML + '\n[[vendor]]\nname = "Gadgetry"\ncounterparty = ["cp_gadgetry"]\n', encoding="utf-8"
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


# --- backfill-bank ----------------------------------------------------------


def _backfill_world(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, site: _Site | None = None
) -> tuple[_Site, list[bool]]:
    """Books with the example vendors, both Suppliers on the site, and the Mercury fake behind the command."""
    _books_with_vendors(tmp_path, monkeypatch)
    site = site if site is not None else _Site()
    for name in ("Microsoft", "JetBrains"):
        site.documents[("Supplier", name)] = {"supplier_name": name, "disabled": 0}
    asked = _use_site(site, monkeypatch)
    monkeypatch.setattr(cli, "mercury_config", lambda books_site, env: None)
    monkeypatch.setattr(cli, "MercuryClient", lambda cfg: _mercury_for(_Bank()))
    return site, asked


def _puts(site: _Site) -> list[httpx2.Request]:
    return [r for r in site.requests if r.method == "PUT"]


def _blank_line(site: _Site, transaction_id: str, **fields: object) -> str:
    return post_line(site, transaction_id, party_type=None, party=None, **fields)


def test_backfill_bank_plan_lists_each_blank_line_and_sends_no_write(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, asked = _backfill_world(tmp_path, monkeypatch)
    saas = _blank_line(site, "txn_card_saas")
    ai = _blank_line(site, "txn_card_ai")
    result = runner.invoke(app, ["vendors", "backfill-bank", "--target", "test"])
    assert result.exit_code == 0, result.output
    assert f"  set   {saas}  txn_card_saas  Supplier Microsoft" in result.output
    assert f"  set   {ai}  txn_card_ai  Supplier JetBrains" in result.output
    assert "   2  set" in result.output
    assert asked == [True]
    assert _puts(site) == []


def test_backfill_bank_apply_writes_exactly_the_planned_lines(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, asked = _backfill_world(tmp_path, monkeypatch)
    saas = _blank_line(site, "txn_card_saas")
    ai = post_line(site, "txn_card_ai", party_type="Customer", party="Acme")
    result = runner.invoke(app, ["vendors", "backfill-bank", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 0, result.output
    assert [r.url.path.split("/")[-1] for r in _puts(site)] == [saas]
    assert site.documents[("Bank Transaction", saas)]["party"] == "Microsoft"
    assert site.documents[("Bank Transaction", ai)]["party"] == "Acme"
    assert f"  left  {ai}  txn_card_ai  has Customer Acme, file says Supplier JetBrains" in result.output
    assert f"  set   {saas}" in result.output
    assert asked == [False]


def test_backfill_bank_apply_asks_first_and_a_no_writes_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, _ = _backfill_world(tmp_path, monkeypatch)
    _blank_line(site, "txn_card_saas")
    result = runner.invoke(app, ["vendors", "backfill-bank", "--target", "test", "--apply"], input="n\n")
    assert result.exit_code == 1
    assert "set the party on 1 Bank Transactions?" in result.output
    assert "aborted" in result.output
    assert _puts(site) == []


def test_backfill_bank_a_refused_write_prints_the_message_and_exits_1(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, _ = _backfill_world(tmp_path, monkeypatch)
    saas = _blank_line(site, "txn_card_saas")
    ai = _blank_line(site, "txn_card_ai")

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "PUT" and request.url.path.split("/")[-1] == saas:
            site.requests.append(request)
            message = "Not allowed to change <strong>party</strong>"
            return httpx2.Response(417, json={"errors": [{"type": "ValidationError", "message": message}]})
        return site.handler(request)

    monkeypatch.setattr(cli, "Client", lambda cfg: Client(cfg, transport=httpx2.MockTransport(handler)))
    result = runner.invoke(app, ["vendors", "backfill-bank", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 1
    assert f"  refused  {saas}  Not allowed to change party" in result.output
    assert f"  set   {ai}" in result.output
    assert site.documents[("Bank Transaction", ai)]["party"] == "JetBrains"
    assert "Traceback" not in result.output


def test_backfill_bank_a_revoked_credential_stops_the_run_in_a_sentence(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, _ = _backfill_world(tmp_path, monkeypatch)
    _blank_line(site, "txn_card_saas")
    _blank_line(site, "txn_card_ai")

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "PUT":
            site.requests.append(request)
            message = "Not permitted to write <strong>Bank Transaction</strong>"
            return httpx2.Response(403, json={"errors": [{"type": "PermissionError", "message": message}]})
        return site.handler(request)

    monkeypatch.setattr(cli, "Client", lambda cfg: Client(cfg, transport=httpx2.MockTransport(handler)))
    result = runner.invoke(app, ["vendors", "backfill-bank", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 1
    assert "stopped: the site refused the credential: Not permitted to write Bank Transaction" in result.output
    assert "set before it: none" in result.output
    assert "Traceback" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_backfill_bank_lists_a_duplicate_and_a_draft_and_never_writes_them(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, _ = _backfill_world(tmp_path, monkeypatch)
    first = _blank_line(site, "txn_card_saas")
    site.documents[("Bank Transaction", "BT-AAA")] = {**site.documents[("Bank Transaction", first)], "docstatus": 2}
    draft = _blank_line(site, "txn_card_ai", docstatus=0)
    result = runner.invoke(app, ["vendors", "backfill-bank", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 0, result.output
    assert f"  left  BT-AAA, {first}  txn_card_saas  more than one bank line" in result.output
    assert f"  left  {draft}  txn_card_ai  not submitted" in result.output
    assert _puts(site) == []
    assert "nothing to set" in result.output


def test_backfill_bank_with_nothing_to_set_does_not_ask(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, _ = _backfill_world(tmp_path, monkeypatch)
    post_line(site, "txn_card_saas", party_type="Supplier", party="Microsoft")
    result = runner.invoke(app, ["vendors", "backfill-bank", "--target", "test", "--apply"])
    assert result.exit_code == 0, result.output
    assert "nothing to set" in result.output
    assert "?" not in result.output
    assert "already set" in result.output
    assert _puts(site) == []


def test_backfill_bank_prints_a_cancelled_line_and_a_half_set_party_without_inventing_the_rest(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, _ = _backfill_world(tmp_path, monkeypatch)
    cancelled = post_line(site, "txn_card_saas", docstatus=2, party_type=None, party=None)
    half = post_line(site, "txn_card_ai", party_type="Customer", party=None)
    result = runner.invoke(app, ["vendors", "backfill-bank", "--target", "test"])
    assert result.exit_code == 0, result.output
    assert f"  left  {cancelled}  txn_card_saas  cancelled" in result.output
    assert f"  left  {half}  txn_card_ai  has Customer, file says Supplier JetBrains" in result.output


def test_backfill_bank_prints_the_site_problems_above_the_plan(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, _ = _backfill_world(tmp_path, monkeypatch)
    del site.documents[("Supplier", "JetBrains")]
    _blank_line(site, "txn_card_saas")
    result = runner.invoke(app, ["vendors", "backfill-bank", "--target", "test"])
    assert result.exit_code == 0, result.output
    assert result.output.index("JetBrains has no Supplier on the site") < result.output.index("  set   ")


def test_backfill_bank_without_vendors_toml_says_so(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = _Site()
    _use_site(site, monkeypatch)
    result = runner.invoke(app, ["vendors", "backfill-bank", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 1
    assert "no vendors.toml in" in result.output
    assert site.requests == []


# --- backfill-entries --------------------------------------------------------


def _ticking(step: float):
    """A clock that moves `step` seconds every time it is read."""
    return itertools.count(0.0, step).__next__


def _check_repost(monkeypatch: pytest.MonkeyPatch, *, sleep=lambda _s: None, step: float = 10_000.0) -> None:
    """The real `half_done`, with its wait replaced: `sleep` is when ERPNext's repost job would run."""
    monkeypatch.setattr(cli, "half_done", functools.partial(half_done, sleep=sleep, clock=_ticking(step)))


def _entries_world(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, closed_through: str | None = None
) -> tuple[_Site, list[bool], _Bank]:
    """A site an administrator has readied for repost, and the Mercury fake.

    The list records each reader-or-bot credential the command asked for; the
    command runs as the administrator, so it stays empty. No repost job runs
    unless a test's `_check_repost` makes one.
    """
    site, asked = _backfill_world(tmp_path, monkeypatch)
    bank = _Bank()
    monkeypatch.setattr(cli, "MercuryClient", lambda cfg: _mercury_for(bank))
    config = SiteConfig(url="https://x.test", api_key="k", api_secret="s")  # noqa: S106
    monkeypatch.setattr(cli, "admin_config", lambda books_site, target: config)
    repost_ready(site)
    site.documents[("Accounting Dimension", "Vendor")] = {
        "document_type": "Supplier",
        "fieldname": FIELD,
        "disabled": 0,
    }
    site.documents[("Company", "Transpire")] = {
        "accounts_frozen_till_date": closed_through,
        "role_allowed_for_frozen_entries": None,
    }
    _check_repost(monkeypatch)
    return site, asked, bank


def _journal_entry_lists(site: _Site) -> list[httpx2.Request]:
    return [r for r in site.requests if r.method == "GET" and r.url.path.replace("%20", " ").endswith("/Journal Entry")]


def test_backfill_entries_plan_accounts_for_every_submitted_entry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    site, asked, _ = _entries_world(tmp_path, monkeypatch, closed_through="2026-08-11")
    saas = rows()["txn_card_saas"]  # 2026-08-10, inside the closed period
    submit(site, "JE-SAME", saas, "5204", posting_ctx, vendors=("Microsoft", "Microsoft"))
    submit(site, "JE-OTHER", saas, "5204", posting_ctx, vendors=("JetBrains", None))
    submit(
        site,
        "JE-HALF",
        saas,
        "5204",
        posting_ctx,
        vendors=("Microsoft", "Microsoft"),
        ledger_vendors=("Microsoft", None),
    )
    submit(site, "JE-CLOSED", saas, "5204", posting_ctx)
    submit(site, "JE-PURPOSE", rows()["txn_transfer_out"], "1112", posting_ctx)
    submit(site, "JE-PERSON", saas, "5204", posting_ctx, linked=False)
    submit(site, "JE-SET", rows()["txn_card_ai"], "5204", posting_ctx)  # 2026-08-16, open
    submit(site, "JE-DRAFT", rows()["txn_card_ai"], "5204", posting_ctx, docstatus=0)

    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test"])
    assert result.exit_code == 0, result.output
    out = result.output
    assert "  set   JE-SET  2026-08-16  JetBrains  2 lines" in out
    assert "  same  JE-SAME  2026-08-10  Microsoft" in out
    assert "  left  JE-OTHER  2026-08-10  a line names another vendor" in out
    assert (
        "  left  JE-HALF  2026-08-10  lines carry the vendor, ledger rows do not  "
        "https://x.test/app/repost-accounting-ledger"
    ) in out
    assert "  left  JE-CLOSED  2026-08-10  dated on or before Books Closed Through" in out
    assert "  left  JE-PURPOSE  2026-08-12  internalTransfer: not a card charge or reimbursement" in out
    assert "  left  JE-PERSON  2026-08-10  no Mercury transaction reaches it" in out
    assert "JE-DRAFT" not in out

    groups = dict(re.findall(r"^(vendor to set|blank on purpose|needs a person): (\d+)$", out, re.MULTILINE))
    assert groups == {"vendor to set": "5", "blank on purpose": "1", "needs a person": "1"}
    states = re.findall(r"^ +(\d+)  (set|already set|left: .+)$", out, re.MULTILINE)
    assert len(states) == 5
    assert all(count == "1" for count, _ in states)
    assert sum(int(count) for count, _ in states) == int(groups["vendor to set"])
    assert sum(int(count) for count in groups.values()) == 7
    assert "7 submitted entries" in out

    assert asked == []
    assert _puts(site) == []


def test_backfill_entries_reads_every_mercury_transaction(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    site, _, bank = _entries_world(tmp_path, monkeypatch)
    submit(site, "JE-SET", rows()["txn_card_ai"], "5204", posting_ctx)
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test"])
    assert result.exit_code == 0, result.output
    everything = _Bank()
    with _mercury_for(everything) as mercury:
        read_everything(mercury)
    assert [str(r.url) for r in bank.requests] == [str(r.url) for r in everything.requests]


@pytest.mark.parametrize(
    ("setup", "words"),
    [
        ({"immutable": 1}, "Enable Immutable Ledger"),
        ({"allowed": ()}, "repost Allowed DocTypes"),
        ({"allow_on_submit": 0}, "after submit"),
    ],
)
def test_backfill_entries_refuses_a_site_that_cannot_repost_before_planning(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx, setup: dict, words: str
) -> None:
    site, _, bank = _entries_world(tmp_path, monkeypatch)
    repost_ready(site, **setup)
    submit(site, "JE-SET", rows()["txn_card_ai"], "5204", posting_ctx)
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 1
    assert "refused: " in result.output
    assert words in result.output
    assert _journal_entry_lists(site) == []
    assert bank.requests == []
    assert _puts(site) == []


def test_backfill_entries_refuses_a_site_without_the_dimension(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, _, _ = _entries_world(tmp_path, monkeypatch)
    del site.documents[("Accounting Dimension", "Vendor")]
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test"])
    assert result.exit_code == 1
    assert "refused: " in result.output
    assert "runningtab vendors install-dimension" in result.output
    assert _journal_entry_lists(site) == []


def test_backfill_entries_apply_writes_the_set_entries_and_checks_the_repost(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    site, asked, _ = _entries_world(tmp_path, monkeypatch)
    _check_repost(monkeypatch, sleep=lambda _s: repost(site, "JE-SET"), step=1.0)
    submit(site, "JE-SET", rows()["txn_card_ai"], "5204", posting_ctx)
    submit(site, "JE-SAME", rows()["txn_card_saas"], "5204", posting_ctx, vendors=("Microsoft", "Microsoft"))
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 0, result.output
    assert [r.url.path.split("/")[-1] for r in _puts(site)] == ["JE-SET"]
    assert "  written  JE-SET" in result.output
    assert "every written entry's ledger rows carry the vendor" in result.output
    assert all(line[FIELD] == "JetBrains" for line in site.documents[("Journal Entry", "JE-SET")]["accounts"])
    assert asked == []


def test_backfill_entries_names_an_entry_whose_repost_has_not_run_as_queued_and_exits_1(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    site, _, _ = _entries_world(tmp_path, monkeypatch)
    submit(site, "JE-SET", rows()["txn_card_ai"], "5204", posting_ctx)
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 1
    assert "  written  JE-SET" in result.output
    assert "repost still queued: 1" in result.output
    assert "  queued  JE-SET  repost still queued after 300 s; run the plan again" in result.output
    assert "half done" not in result.output
    # A later plan run sees the vendor but cannot re-check amounts, so the
    # rows as read before the write are printed for a person to compare.
    for line in _rows_before(site, "JE-SET"):
        assert line in result.output


def test_backfill_entries_names_an_entry_the_repost_changed_with_the_desk_link_and_exits_1(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    site, _, _ = _entries_world(tmp_path, monkeypatch)
    _check_repost(monkeypatch, sleep=lambda _s: repost(site, "JE-SET", drift=1.0), step=1.0)
    submit(site, "JE-SET", rows()["txn_card_ai"], "5204", posting_ctx)
    before = _rows_before(site, "JE-SET")
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 1
    assert "half done: 1" in result.output
    assert "  half  JE-SET  ledger rows changed  https://x.test/app/repost-accounting-ledger" in result.output
    assert "queued" not in result.output
    for line in before:
        assert line in result.output


def test_backfill_entries_prints_each_entrys_rows_with_its_written_line(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    # On screen as soon as the entry is written, whatever happens next.
    site, _, _ = _entries_world(tmp_path, monkeypatch)
    _check_repost(monkeypatch, sleep=lambda _s: repost(site, "JE-SET"), step=1.0)
    submit(site, "JE-SET", rows()["txn_card_ai"], "5204", posting_ctx)
    before = _rows_before(site, "JE-SET")
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    written_at = lines.index("  written  JE-SET")
    assert sorted(lines[written_at + 1 : written_at + 3]) == sorted(before)


@pytest.mark.parametrize(("extra", "waited"), [((), 300.0), (("--wait", "45"), 45.0)])
def test_backfill_entries_wait_sets_how_long_the_repost_is_waited_for(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx, extra: tuple[str, ...], waited: float
) -> None:
    site, _, _ = _entries_world(tmp_path, monkeypatch)
    waits: list[float] = []

    def recording(*args, timeout_s: float, **kwargs):
        waits.append(timeout_s)
        return half_done(*args, timeout_s=timeout_s, sleep=lambda _s: None, clock=_ticking(10_000.0), **kwargs)

    monkeypatch.setattr(cli, "half_done", recording)
    submit(site, "JE-SET", rows()["txn_card_ai"], "5204", posting_ctx)
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply", "--yes", *extra])
    assert result.exit_code == 1
    assert waits == [waited]
    assert f"repost still queued after {waited:.0f} s; run the plan again" in result.output


@pytest.mark.parametrize("sent", [False, True], ids=["before the write", "while the write is out"])
def test_backfill_entries_ctrl_c_during_the_writes_names_the_entry_in_flight(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx, sent: bool
) -> None:
    site, _, _ = _entries_world(tmp_path, monkeypatch)
    submit(site, "JE-A", rows()["txn_card_ai"], "5204", posting_ctx)
    submit(site, "JE-B", rows()["txn_card_ai"], "5204", posting_ctx)
    before = {entry: _rows_before(site, entry) for entry in ("JE-A", "JE-B")}

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path.replace("%20", " ")
        if sent and request.method == "PUT" and path.endswith("/JE-B"):
            raise KeyboardInterrupt
        if not sent and request.method == "GET" and path.endswith("/Journal Entry/JE-B"):
            raise KeyboardInterrupt
        return site.handler(request)

    monkeypatch.setattr(cli, "Client", lambda cfg: Client(cfg, transport=httpx2.MockTransport(handler)))
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply", "--yes"])
    # Typer ends an interrupted command with exit code 130.
    assert result.exit_code == 130
    assert "  written  JE-A" in result.output
    for line in before["JE-A"]:
        assert line in result.output
    if sent:
        assert "interrupted: outcome unknown for JE-B; its ledger rows as read before the write:" in result.output
        for line in before["JE-B"]:
            assert line in result.output
    else:
        assert "interrupted: JE-B was not written; nothing had been sent for it" in result.output
    assert "written before it, not checked: JE-A; run the plan again" in result.output


def _rows_before(site: _Site, entry: str) -> list[str]:
    """How the command prints an entry's GL rows as read before its write; the fake has not reposted them."""
    docs = [doc for (doctype, _), doc in site.documents.items() if doctype == "GL Entry" and doc["voucher_no"] == entry]
    assert len(docs) == 2
    return [
        f"      before  {doc['account']}  debit {Decimal(str(doc['debit'] or 0))}  "
        f"credit {Decimal(str(doc['credit'] or 0))}"
        for doc in docs
    ]


def test_backfill_entries_apply_asks_first_and_a_no_writes_nothing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    site, _, _ = _entries_world(tmp_path, monkeypatch)
    submit(site, "JE-SET", rows()["txn_card_ai"], "5204", posting_ctx)
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply"], input="n\n")
    assert result.exit_code == 1
    assert "write the vendor on 1 submitted entries on https://x.test?" in result.output
    assert "aborted" in result.output
    assert _puts(site) == []


def test_backfill_entries_a_refused_entry_is_its_result_and_the_rest_carry_on(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    site, _, _ = _entries_world(tmp_path, monkeypatch)
    _check_repost(monkeypatch, sleep=lambda _s: repost(site, "JE-B"), step=1.0)
    submit(site, "JE-A", rows()["txn_card_ai"], "5204", posting_ctx)
    submit(site, "JE-B", rows()["txn_card_ai"], "5204", posting_ctx)

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "PUT" and request.url.path.split("/")[-1] == "JE-A":
            site.requests.append(request)
            message = "Not allowed to change <strong>Vendor</strong> after submission"
            return httpx2.Response(417, json={"errors": [{"type": "ValidationError", "message": message}]})
        return site.handler(request)

    monkeypatch.setattr(cli, "Client", lambda cfg: Client(cfg, transport=httpx2.MockTransport(handler)))
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 1
    assert "  refused  JE-A  Not allowed to change Vendor after submission" in result.output
    assert "  written  JE-B" in result.output
    assert "every written entry's ledger rows carry the vendor" in result.output
    assert "Traceback" not in result.output


def test_backfill_entries_a_revoked_credential_stops_the_run_in_a_sentence(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    site, _, _ = _entries_world(tmp_path, monkeypatch)
    submit(site, "JE-A", rows()["txn_card_ai"], "5204", posting_ctx)
    submit(site, "JE-B", rows()["txn_card_ai"], "5204", posting_ctx)

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "PUT" and request.url.path.split("/")[-1] == "JE-B":
            site.requests.append(request)
            message = "Not permitted to write <strong>Journal Entry</strong>"
            return httpx2.Response(403, json={"errors": [{"type": "PermissionError", "message": message}]})
        return site.handler(request)

    monkeypatch.setattr(cli, "Client", lambda cfg: Client(cfg, transport=httpx2.MockTransport(handler)))
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 1
    assert "stopped: the site refused the credential: Not permitted to write Journal Entry" in result.output
    assert "written before it: JE-A" in result.output
    # Reads still work, so the entry already written is still checked.
    assert "repost still queued: 1" in result.output
    assert "  queued  JE-A  repost still queued after 300 s; run the plan again" in result.output
    for line in _rows_before(site, "JE-A"):
        assert line in result.output
    assert "Traceback" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_backfill_entries_a_lost_write_that_cannot_be_read_back_stops_and_prints_what_to_compare(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    site, _, _ = _entries_world(tmp_path, monkeypatch)
    submit(site, "JE-A", rows()["txn_card_ai"], "5204", posting_ctx)
    submit(site, "JE-B", rows()["txn_card_ai"], "5204", posting_ctx)
    before = {entry: _rows_before(site, entry) for entry in ("JE-A", "JE-B")}
    broken = False

    def handler(request: httpx2.Request) -> httpx2.Response:
        # The connection drops on JE-B's write and stays down.
        nonlocal broken
        broken = broken or (request.method == "PUT" and request.url.path.endswith("/JE-B"))
        if broken:
            site.requests.append(request)
            raise httpx2.ConnectError("connection reset", request=request)
        return site.handler(request)

    monkeypatch.setattr(
        cli, "Client", lambda cfg: Client(cfg, transport=httpx2.MockTransport(handler), retry_delays=())
    )
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 1
    assert "  written  JE-A" in result.output
    assert "stopped: the write of JE-B was sent but its answer was lost" in result.output
    assert "written before it: JE-A" in result.output
    assert "could not check the written entries: connection reset" in result.output
    assert "outcome unknown: JE-B" in result.output
    for entry in ("JE-A", "JE-B"):
        for line in before[entry]:
            assert line in result.output
    assert "Traceback" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_backfill_entries_with_nothing_to_set_does_not_ask(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    site, _, _ = _entries_world(tmp_path, monkeypatch)
    submit(site, "JE-SAME", rows()["txn_card_saas"], "5204", posting_ctx, vendors=("Microsoft", "Microsoft"))
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply"])
    assert result.exit_code == 0, result.output
    assert "nothing to set" in result.output
    assert _puts(site) == []


def test_backfill_entries_a_write_not_seen_when_read_back_is_printed_checked_and_fails_the_run(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    site, _, _ = _entries_world(tmp_path, monkeypatch)
    submit(site, "JE-SET", rows()["txn_card_ai"], "5204", posting_ctx)
    before = _rows_before(site, "JE-SET")

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.method == "PUT":
            site.requests.append(request)
            return httpx2.Response(504, text="<html>504 Gateway Time-out</html>")
        return site.handler(request)

    monkeypatch.setattr(
        cli, "Client", lambda cfg: Client(cfg, transport=httpx2.MockTransport(handler), retry_delays=())
    )
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply", "--yes"])
    assert result.exit_code == 1
    out = result.output
    assert "  not written when read back  JE-SET  HTTP 504: 504 Gateway Time-out; it may still land" in out
    # Printed at once, and the check still watches for it landing.
    assert out.index(before[0]) < out.index("not landed: 1")
    assert "  not landed  JE-SET  the write did not land: lines carry no vendor" in out
    assert "half done" not in out
    assert "Traceback" not in out


def test_backfill_entries_ctrl_c_during_the_wait_prints_what_was_not_confirmed(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, posting_ctx
) -> None:
    site, _, _ = _entries_world(tmp_path, monkeypatch)

    def interrupt(_seconds: float) -> None:
        raise KeyboardInterrupt

    _check_repost(monkeypatch, sleep=interrupt, step=1.0)
    submit(site, "JE-A", rows()["txn_card_ai"], "5204", posting_ctx)
    submit(site, "JE-B", rows()["txn_card_ai"], "5204", posting_ctx)
    before = {entry: _rows_before(site, entry) for entry in ("JE-A", "JE-B")}
    result = runner.invoke(app, ["vendors", "backfill-entries", "--target", "test", "--apply", "--yes"])
    assert result.exit_code != 0
    assert "check interrupted; not confirmed: JE-A, JE-B" in result.output
    for entry in ("JE-A", "JE-B"):
        for line in before[entry]:
            assert line in result.output
    assert "Traceback" not in result.output
