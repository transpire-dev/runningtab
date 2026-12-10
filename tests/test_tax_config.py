"""Strict parsing and chart validation for `tax.toml`."""

from __future__ import annotations

import datetime as dt
import pathlib
import shutil
from decimal import Decimal
from fractions import Fraction

import pytest

from runningtab.books import load_books
from runningtab.chart import load_chart
from runningtab.tax import TaxError
from runningtab.tax.config import (
    VALID_FORM1065_TARGETS,
    VALID_REVIEW_TAGS,
    load_tax_config,
    parse_tax_config,
    validate_tax_config,
)
from tests.conftest import EXAMPLE_BOOKS, EXAMPLE_BOOKS_DIR

# Mapping of every postable account in examples/books/chart.coa to valid v1 targets.
_EXAMPLE_ACCOUNT_TARGETS: dict[str, tuple[str, str]] = {
    "1111": ("schedule_l.1", ""),
    "1112": ("schedule_l.1", ""),
    "1121": ("schedule_l.1", ""),
    "1131": ("schedule_l.2a", ""),
    "1141": ("schedule_l.6", ""),
    "1143": ("schedule_l.6", ""),
    "1144": ("schedule_l.6", ""),
    "1210": ("schedule_l.9a", ""),
    "1220": ("schedule_l.9a", ""),
    "1230": ("schedule_l.9b", ""),
    "1310": ("excluded", ""),
    "2111": ("schedule_l.15", ""),
    "2121": ("schedule_l.17", ""),
    "2131": ("schedule_l.17", ""),
    "2132": ("schedule_l.17", ""),
    "2141": ("schedule_l.17", ""),
    "2142": ("schedule_l.17", ""),
    "2151": ("schedule_l.17", ""),
    "2152": ("schedule_l.17", ""),
    "2210": ("schedule_l.20", ""),
    "2220": ("schedule_l.20", 'review_tags = ["member_loan"]'),
    "3110": ("capital.contribution", ""),
    "3120": ("capital.contribution", ""),
    "3130": ("capital.contribution", ""),
    "3210": ("capital.distribution", ""),
    "3220": ("capital.distribution", ""),
    "3230": ("capital.distribution", ""),
    "3310": ("excluded", ""),
    "3320": ("capital.retained_earnings", ""),
    "4110": ("income.1a", ""),
    "4120": ("income.1a", ""),
    "4130": ("income.1a", ""),
    "4140": ("income.1a", ""),
    "4210": ("schedule_k.5", ""),
    "4220": ("income.7", ""),
    "5110": ("deductions.20", 'other_deduction_label = "Production hosting"'),
    "5120": ("deductions.20", 'other_deduction_label = "Subcontractors"\nreview_tags = ["contractors"]'),
    "5130": ("deductions.20", 'other_deduction_label = "Messaging APIs"'),
    "5140": ("income.2", ""),
    "5150": ("deductions.20", 'other_deduction_label = "Dev & staging hosting"\nreview_tags = ["domestic_rd"]'),
    "5201": ("deductions.20", 'other_deduction_label = "Marketing & events"'),
    "5202": ("deductions.20", 'other_deduction_label = "Bank & payment fees"'),
    "5203": ("deductions.16", ""),
    "5204": ("deductions.20", 'other_deduction_label = "Office software"'),
    "5205": ("deductions.20", 'other_deduction_label = "Insurance"'),
    "5206": ("deductions.20", 'other_deduction_label = "Legal & accounting"\nreview_tags = ["org_startup_costs"]'),
    "5207": ("deductions.20", 'other_deduction_label = "Meals (50% deductible)"\ndeductible_pct = 50'),
    "5208": ("deductions.20", 'other_deduction_label = "Small equipment"'),
    "5209": ("deductions.13", ""),
    "5210": ("deductions.9", ""),
    "5211": ("deductions.14", ""),
    "5212": ("deductions.14", 'ca_adjustment = "disallow"'),
    "5215": ("deductions.20", 'other_deduction_label = "Phone & internet"'),
    "5216": ("deductions.20", 'other_deduction_label = "Travel & training"'),
    "5217": ("deductions.20", 'other_deduction_label = "Round off"'),
    "5218": ("deductions.20", 'other_deduction_label = "FX gain/loss"'),
    "5219": (
        "deductions.20",
        'other_deduction_label = "Engineering tools"\nreview_tags = ["domestic_rd"]\nnote = "Verify CA conformity"',
    ),
    "5220": ("deductions.12", ""),
    "5221": ("schedule_k.10", ""),
    "5222": ("deductions.20", 'other_deduction_label = "Vehicle expenses"'),
    "5223": ("deductions.15", ""),
    "5299": ("excluded", ""),
}


def _render_entity_block(entity_overrides: dict[str, str] | None, extra_entity_lines: str) -> str:
    entity_values = {
        "structure": '"partnership"',
        "method": '"accrual"',
        "states": '["CA"]',
        "active_business": "true",
        "business_start_date": '"2026-07-27"',
        "state_of_formation": '"DE"',
    }
    for key, value in (entity_overrides or {}).items():
        if value == "__DELETE__":
            entity_values.pop(key, None)
        else:
            entity_values[key] = value
    entity_lines = "\n".join(f"{key} = {value}" for key, value in entity_values.items())
    return f"{entity_lines}\n{extra_entity_lines}" if extra_entity_lines else entity_lines


def _render_accounts_block(account_overrides: dict[str, str] | None, extra_accounts: str) -> str:
    overrides = account_overrides or {}
    account_blocks: list[str] = []
    for number, (target, extra) in _EXAMPLE_ACCOUNT_TARGETS.items():
        if number in overrides:
            block = overrides[number]
            if block != "__DELETE__":
                account_blocks.append(f'[accounts."{number}"]\n{block}')
            continue
        body = f'form1065 = "{target}"'
        if extra:
            body = f"{body}\n{extra}"
        account_blocks.append(f'[accounts."{number}"]\n{body}')
    if extra_accounts:
        account_blocks.append(extra_accounts)
    return "\n\n".join(account_blocks)


def _valid_toml(
    *,
    entity_overrides: dict[str, str] | None = None,
    extra_entity_lines: str = "",
    members_block: str | None = None,
    account_overrides: dict[str, str] | None = None,
    extra_accounts: str = "",
) -> str:
    entity_lines = _render_entity_block(entity_overrides, extra_entity_lines)
    if members_block is None:
        members_block = """
[[member]]
id = "member-1"
name = "Member 1"
capital_account = "3110"
distribution_account = "3210"
profit_share = "1/3"
loss_share = "1/3"
capital_share = "1/3"
resident_state = "CA"
opening_capital = { "2027" = "100.00" }

[[member]]
id = "member-2"
name = "Member 2"
capital_account = "3120"
distribution_account = "3220"
profit_share = "1/3"
loss_share = "1/3"
capital_share = "1/3"
resident_state = "CA"

[[member]]
id = "member-3"
name = "Member 3"
capital_account = "3130"
distribution_account = "3230"
profit_share = "1/3"
loss_share = "1/3"
capital_share = "1/3"
resident_state = "CA"
"""
    accounts_text = _render_accounts_block(account_overrides, extra_accounts)
    return f"[entity]\n{entity_lines}\n{members_block}\n{accounts_text}\n"


def test_parse_valid_tax_config_thirds() -> None:
    cfg = parse_tax_config(_valid_toml())
    assert cfg.entity.structure == "partnership"
    assert cfg.entity.method == "accrual"
    assert cfg.entity.states == ("CA",)
    assert cfg.entity.active_business is True
    assert cfg.entity.business_start_date == dt.date(2026, 7, 27)
    assert cfg.entity.state_of_formation == "DE"

    assert len(cfg.members) == 3
    assert cfg.members[0].id == "member-1"
    assert cfg.members[0].profit_share == Fraction(1, 3)
    assert cfg.members[0].loss_share == Fraction(1, 3)
    assert cfg.members[0].capital_share == Fraction(1, 3)
    assert cfg.members[0].opening_capital == {2027: Decimal("100.00")}
    assert cfg.members[1].opening_capital == {}
    assert sum(m.profit_share for m in cfg.members) == Fraction(1)

    acct_5207 = cfg.accounts["5207"]
    assert acct_5207.form1065 == "deductions.20"
    assert acct_5207.other_deduction_label == "Meals (50% deductible)"
    assert acct_5207.deductible_pct == 50
    assert acct_5207.ca_adjustment == "none"

    acct_5212 = cfg.accounts["5212"]
    assert acct_5212.ca_adjustment == "disallow"
    assert acct_5212.deductible_pct == 100

    acct_5219 = cfg.accounts["5219"]
    assert acct_5219.review_tags == ("domestic_rd",)
    assert acct_5219.note == "Verify CA conformity"

    assert "deductions.20" in VALID_FORM1065_TARGETS
    assert frozenset({"member_loan", "contractors", "org_startup_costs", "domestic_rd"}) == VALID_REVIEW_TAGS

    # Validate clean config against the full example chart.
    validate_tax_config(cfg, load_chart(EXAMPLE_BOOKS.chart_path))


def test_parse_refuses_unknown_and_missing_keys() -> None:
    with pytest.raises(TaxError) as excinfo:
        parse_tax_config(
            _valid_toml(
                extra_entity_lines='bogus_entity_key = "x"',
                entity_overrides={"state_of_formation": "__DELETE__"},
            )
        )
    message = str(excinfo.value)
    assert "entity.bogus_entity_key" in message
    assert "entity.state_of_formation" in message

    bad_member = """
[[member]]
id = "member-1"
name = "Member 1"
capital_account = "3110"
distribution_account = "3210"
profit_share = "0.5"
loss_share = "0.5"
capital_share = "0.5"
resident_state = "CA"
bogus_member_key = true

[[member]]
id = "member-2"
name = "Member 2"
capital_account = "3120"
distribution_account = "3220"
profit_share = "0.5"
loss_share = "0.5"
capital_share = "0.5"
"""
    with pytest.raises(TaxError) as member_exc:
        parse_tax_config(_valid_toml(members_block=bad_member))
    assert "member[0].bogus_member_key" in str(member_exc.value)
    assert "member[1].resident_state" in str(member_exc.value)

    with pytest.raises(TaxError) as acct_exc:
        parse_tax_config(
            _valid_toml(
                account_overrides={
                    "5207": 'form1065 = "deductions.20"\nother_deduction_label = "Meals"\nbogus_acct_key = 1'
                }
            )
        )
    assert "accounts.5207.bogus_acct_key" in str(acct_exc.value)

    with pytest.raises(TaxError, match=r"entity\.method"):
        parse_tax_config(_valid_toml(entity_overrides={"method": '"cash"'}))

    with pytest.raises(TaxError, match=r"entity\.structure"):
        parse_tax_config(_valid_toml(entity_overrides={"structure": '"s_corp"'}))


def test_parse_refuses_bad_shares_and_invalid_targets() -> None:
    # Shares not summing to Fraction(1)
    bad_sum_members = """
[[member]]
id = "member-1"
name = "Member 1"
capital_account = "3110"
distribution_account = "3210"
profit_share = "1/3"
loss_share = "1/2"
capital_share = "1/2"
resident_state = "CA"

[[member]]
id = "member-2"
name = "Member 2"
capital_account = "3120"
distribution_account = "3220"
profit_share = "1/3"
loss_share = "1/2"
capital_share = "1/2"
resident_state = "CA"
"""
    with pytest.raises(TaxError, match="profit_share"):
        parse_tax_config(_valid_toml(members_block=bad_sum_members))

    # Fewer than 2 members
    one_member = """
[[member]]
id = "member-1"
name = "Member 1"
capital_account = "3110"
distribution_account = "3210"
profit_share = "1"
loss_share = "1"
capital_share = "1"
resident_state = "CA"
"""
    with pytest.raises(TaxError, match="2 members"):
        parse_tax_config(_valid_toml(members_block=one_member))

    # Float, boolean, zero, negative shares rejected
    for bad_share in ("0.5", "true", '"0"', '"-1/2"', '"abc"'):
        members = f"""
[[member]]
id = "member-1"
name = "Member 1"
capital_account = "3110"
distribution_account = "3210"
profit_share = {bad_share}
loss_share = "0.5"
capital_share = "0.5"
resident_state = "CA"

[[member]]
id = "member-2"
name = "Member 2"
capital_account = "3120"
distribution_account = "3220"
profit_share = "0.5"
loss_share = "0.5"
capital_share = "0.5"
resident_state = "CA"
"""
        with pytest.raises(TaxError, match="profit_share"):
            parse_tax_config(_valid_toml(members_block=members))

    # Invalid form1065 target
    with pytest.raises(TaxError, match=r"accounts\.5207\.form1065"):
        parse_tax_config(_valid_toml(account_overrides={"5207": 'form1065 = "deductions.99"'}))

    # Missing other_deduction_label on deductions.20
    with pytest.raises(TaxError, match=r"accounts\.5207\.other_deduction_label"):
        parse_tax_config(_valid_toml(account_overrides={"5207": 'form1065 = "deductions.20"'}))

    # other_deduction_label set on non-deductions.20
    with pytest.raises(TaxError, match=r"accounts\.5212\.other_deduction_label"):
        parse_tax_config(
            _valid_toml(account_overrides={"5212": 'form1065 = "deductions.14"\nother_deduction_label = "Nope"'})
        )

    # deductible_pct outside 0..100 or bool
    for bad_pct in ("-1", "101", "true", "50.5"):
        with pytest.raises(TaxError, match=r"accounts\.5207\.deductible_pct"):
            parse_tax_config(
                _valid_toml(
                    account_overrides={
                        "5207": f'form1065 = "deductions.20"\nother_deduction_label = "Meals"\ndeductible_pct = {bad_pct}'
                    }
                )
            )

    # Unknown review_tags
    with pytest.raises(TaxError, match=r"accounts\.5207\.review_tags"):
        parse_tax_config(
            _valid_toml(
                account_overrides={
                    "5207": 'form1065 = "deductions.20"\nother_deduction_label = "Meals"\nreview_tags = ["unknown_tag"]'
                }
            )
        )


@pytest.mark.parametrize(
    ("account", "target"),
    [
        ("4110", "income.1a"),
        ("1111", "schedule_l.1"),
        ("1310", "excluded"),
    ],
)
def test_parse_refuses_deductible_pct_and_ca_adjustment_on_non_deductible_targets(account: str, target: str) -> None:
    with pytest.raises(TaxError, match=rf"accounts\.{account}\.deductible_pct"):
        parse_tax_config(_valid_toml(account_overrides={account: f'form1065 = "{target}"\ndeductible_pct = 50'}))

    with pytest.raises(TaxError, match=rf"accounts\.{account}\.ca_adjustment"):
        parse_tax_config(_valid_toml(account_overrides={account: f'form1065 = "{target}"\nca_adjustment = "disallow"'}))


def test_validate_against_chart_completeness_and_root_types() -> None:
    chart = load_chart(EXAMPLE_BOOKS.chart_path)

    # Missing postable chart account
    cfg_missing = parse_tax_config(_valid_toml(account_overrides={"5207": "__DELETE__"}))
    with pytest.raises(TaxError, match="5207"):
        validate_tax_config(cfg_missing, chart)

    # Mapping a group account
    cfg_group = parse_tax_config(_valid_toml(extra_accounts='[accounts."5200"]\nform1065 = "deductions.14"'))
    with pytest.raises(TaxError, match="5200"):
        validate_tax_config(cfg_group, chart)

    # Mapping an unknown account not in chart.coa
    cfg_unknown = parse_tax_config(_valid_toml(extra_accounts='[accounts."9999"]\nform1065 = "deductions.14"'))
    with pytest.raises(TaxError, match="9999"):
        validate_tax_config(cfg_unknown, chart)

    # Mapping an Asset account to deductions.20
    cfg_asset_pl = parse_tax_config(
        _valid_toml(account_overrides={"1111": 'form1065 = "deductions.20"\nother_deduction_label = "Bad"'})
    )
    with pytest.raises(TaxError, match="1111"):
        validate_tax_config(cfg_asset_pl, chart)

    # Mapping an Expense account to schedule_l.6
    cfg_expense_bs = parse_tax_config(_valid_toml(account_overrides={"5207": 'form1065 = "schedule_l.6"'}))
    with pytest.raises(TaxError, match="5207"):
        validate_tax_config(cfg_expense_bs, chart)

    # Member capital_account not mapped to capital.contribution
    cfg_bad_cap = parse_tax_config(_valid_toml(account_overrides={"3110": 'form1065 = "capital.retained_earnings"'}))
    with pytest.raises(TaxError, match="3110"):
        validate_tax_config(cfg_bad_cap, chart)

    # Member distribution_account not mapped to capital.distribution
    cfg_bad_dist = parse_tax_config(_valid_toml(account_overrides={"3210": 'form1065 = "capital.contribution"'}))
    with pytest.raises(TaxError, match="3210"):
        validate_tax_config(cfg_bad_dist, chart)

    # Member capital_account pointing to a non-Equity account
    members_bad_equity = """
[[member]]
id = "member-1"
name = "Member 1"
capital_account = "1111"
distribution_account = "3210"
profit_share = "0.5"
loss_share = "0.5"
capital_share = "0.5"
resident_state = "CA"

[[member]]
id = "member-2"
name = "Member 2"
capital_account = "3120"
distribution_account = "3220"
profit_share = "0.5"
loss_share = "0.5"
capital_share = "0.5"
resident_state = "CA"
"""
    cfg_non_equity = parse_tax_config(_valid_toml(members_block=members_bad_equity))
    with pytest.raises(TaxError, match="Equity"):
        validate_tax_config(cfg_non_equity, chart)


def test_books_tax_path(tmp_path: pathlib.Path) -> None:
    books_dir = tmp_path / "books"
    shutil.copytree(EXAMPLE_BOOKS_DIR, books_dir)
    (books_dir / "tax.toml").unlink(missing_ok=True)
    assert not (books_dir / "tax.toml").exists()
    books = load_books(books_dir)
    assert books.tax_path == books_dir.resolve() / "tax.toml"


def test_parse_states_dates_opening_capital_and_load_file(tmp_path: pathlib.Path) -> None:
    # Empty states list is supported; active_business = false is allowed at parse time
    cfg = parse_tax_config(_valid_toml(entity_overrides={"states": "[]", "active_business": "false"}))
    assert cfg.entity.states == ()
    assert cfg.entity.active_business is False

    # Unsupported or duplicate states rejected
    with pytest.raises(TaxError, match=r"entity\.states"):
        parse_tax_config(_valid_toml(entity_overrides={"states": '["NY"]'}))
    with pytest.raises(TaxError, match=r"entity\.states"):
        parse_tax_config(_valid_toml(entity_overrides={"states": '["CA", "CA"]'}))

    # Bad business_start_date rejected
    with pytest.raises(TaxError, match=r"entity\.business_start_date"):
        parse_tax_config(_valid_toml(entity_overrides={"business_start_date": '"2026-02-30"'}))
    with pytest.raises(TaxError, match=r"entity\.business_start_date"):
        parse_tax_config(_valid_toml(entity_overrides={"business_start_date": "2026-07-27"}))

    # Bad opening_capital year or amount rejected
    bad_oc_members = """
[[member]]
id = "member-1"
name = "Member 1"
capital_account = "3110"
distribution_account = "3210"
profit_share = "0.5"
loss_share = "0.5"
capital_share = "0.5"
resident_state = "CA"
opening_capital = { "27" = "100.00", "2027" = "12.345", "2028" = 50.0 }

[[member]]
id = "member-2"
name = "Member 2"
capital_account = "3120"
distribution_account = "3220"
profit_share = "0.5"
loss_share = "0.5"
capital_share = "0.5"
resident_state = "CA"
"""
    with pytest.raises(TaxError) as oc_exc:
        parse_tax_config(_valid_toml(members_block=bad_oc_members))
    oc_msg = str(oc_exc.value)
    assert "opening_capital.27" in oc_msg
    assert "opening_capital.2027" in oc_msg
    assert "opening_capital.2028" in oc_msg

    # Duplicate member id / capital_account / distribution_account rejected
    dup_members = """
[[member]]
id = "dup"
name = "Member 1"
capital_account = "3110"
distribution_account = "3210"
profit_share = "0.5"
loss_share = "0.5"
capital_share = "0.5"
resident_state = "CA"

[[member]]
id = "dup"
name = "Member 2"
capital_account = "3110"
distribution_account = "3210"
profit_share = "0.5"
loss_share = "0.5"
capital_share = "0.5"
resident_state = "CA"
"""
    with pytest.raises(TaxError) as dup_exc:
        parse_tax_config(_valid_toml(members_block=dup_members))
    dup_msg = str(dup_exc.value)
    assert "member[1].id" in dup_msg
    assert "member[1].capital_account" in dup_msg
    assert "member[1].distribution_account" in dup_msg

    # load_tax_config round-trips valid file and raises TaxError on missing file
    tax_file = tmp_path / "tax.toml"
    tax_file.write_text(_valid_toml(), encoding="utf-8")
    loaded = load_tax_config(tax_file)
    assert loaded.entity.business_start_date == dt.date(2026, 7, 27)

    with pytest.raises(TaxError):
        load_tax_config(tmp_path / "missing.toml")
