"""`tax.toml`: strict entity, member, and chart-to-Form-1065 mapping config.

`tax.toml` is optional at the `Books` level so commands outside `tax` do not
require it, while `runningtab tax` commands refuse any unknown, missing, or
inconsistent field by dotted name so nothing is silently dropped or misclassified.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import pathlib
import re
import tomllib
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from icedcoffee_sync.apply.model import DesiredAccount

from runningtab.tax import TaxError

_PL_ONLY_TARGETS: frozenset[str] = frozenset({
    "income.1a",
    "income.1b",
    "income.2",
    "income.7",
    "deductions.9",
    "deductions.11",
    "deductions.12",
    "deductions.13",
    "deductions.14",
    "deductions.15",
    "deductions.16",
    "deductions.18",
    "deductions.19",
    "deductions.20",
    "schedule_k.5",
    "schedule_k.10",
    "schedule_k.11",
    "schedule_k.13",
})
_BS_ONLY_TARGETS: frozenset[str] = frozenset({
    "schedule_l.1",
    "schedule_l.2a",
    "schedule_l.6",
    "schedule_l.9a",
    "schedule_l.9b",
    "schedule_l.13",
    "schedule_l.15",
    "schedule_l.17",
    "schedule_l.20",
    "capital.contribution",
    "capital.distribution",
    "capital.retained_earnings",
})
VALID_FORM1065_TARGETS: frozenset[str] = _PL_ONLY_TARGETS | _BS_ONLY_TARGETS | frozenset({"excluded"})
_PL_TARGETS: frozenset[str] = _PL_ONLY_TARGETS | frozenset({"excluded"})
_BS_TARGETS: frozenset[str] = _BS_ONLY_TARGETS | frozenset({"excluded"})
DEDUCTIBLE_TARGETS: frozenset[str] = frozenset({
    "income.2",
    "deductions.9",
    "deductions.11",
    "deductions.12",
    "deductions.13",
    "deductions.14",
    "deductions.15",
    "deductions.16",
    "deductions.18",
    "deductions.19",
    "deductions.20",
    "schedule_k.13",
})

VALID_REVIEW_TAGS: frozenset[str] = frozenset({
    "member_loan",
    "contractors",
    "org_startup_costs",
    "domestic_rd",
})
VALID_CA_ADJUSTMENTS: frozenset[str] = frozenset({"none", "disallow"})
SUPPORTED_STRUCTURES: frozenset[str] = frozenset({"partnership"})
SUPPORTED_METHODS: frozenset[str] = frozenset({"accrual"})
SUPPORTED_STATES: frozenset[str] = frozenset({"CA"})

_TOP_LEVEL_KEYS: frozenset[str] = frozenset({"entity", "member", "accounts"})
_ENTITY_REQUIRED_KEYS: tuple[str, ...] = (
    "structure",
    "method",
    "states",
    "active_business",
    "business_start_date",
    "state_of_formation",
)
_ENTITY_OPTIONAL_STR_KEYS: tuple[str, ...] = (
    "legal_name",
    "ein",
    "ca_sos_file_number",
    "address",
    "business_activity",
    "business_activity_code",
)
_ENTITY_ALL_KEYS: frozenset[str] = frozenset((*_ENTITY_REQUIRED_KEYS, *_ENTITY_OPTIONAL_STR_KEYS))
_MEMBER_REQUIRED_KEYS: tuple[str, ...] = (
    "id",
    "name",
    "capital_account",
    "distribution_account",
    "profit_share",
    "loss_share",
    "capital_share",
    "resident_state",
)
_MEMBER_ALL_KEYS: frozenset[str] = frozenset((*_MEMBER_REQUIRED_KEYS, "opening_capital"))
_ACCOUNT_KEYS: frozenset[str] = frozenset({
    "form1065",
    "other_deduction_label",
    "deductible_pct",
    "ca_adjustment",
    "review_tags",
    "note",
})

_CENT = Decimal("0.01")
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_YEAR_KEY_RE = re.compile(r"^\d{4}$")


@dataclasses.dataclass(frozen=True)
class EntityConfig:
    """Entity-level tax settings from `[entity]`."""

    structure: str
    method: str
    states: tuple[str, ...]
    active_business: bool
    business_start_date: dt.date
    state_of_formation: str
    legal_name: str | None = None
    ein: str | None = None
    ca_sos_file_number: str | None = None
    address: str | None = None
    business_activity: str | None = None
    business_activity_code: str | None = None


@dataclasses.dataclass(frozen=True)
class MemberConfig:
    """One partner from `[[member]]`."""

    id: str
    name: str
    capital_account: str
    distribution_account: str
    profit_share: Fraction
    loss_share: Fraction
    capital_share: Fraction
    resident_state: str
    opening_capital: dict[int, Decimal] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class AccountTaxMap:
    """Tax mapping for one postable chart account under `[accounts."<number>"]`."""

    number: str
    form1065: str
    other_deduction_label: str | None = None
    deductible_pct: int = 100
    ca_adjustment: str = "none"
    review_tags: tuple[str, ...] = ()
    note: str | None = None


@dataclasses.dataclass(frozen=True)
class TaxConfig:
    """Parsed `tax.toml`."""

    entity: EntityConfig
    members: tuple[MemberConfig, ...]
    accounts: dict[str, AccountTaxMap]


def _non_empty_str(value: Any, where: str, problems: list[str]) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    problems.append(f"{where}: must be a non-empty string, got {value!r}")
    return None


def _parse_date(value: Any, where: str, problems: list[str]) -> dt.date | None:
    if isinstance(value, str) and _ISO_DATE_RE.match(value):
        try:
            return dt.date.fromisoformat(value)
        except ValueError:
            pass
    problems.append(f"{where}: must be an ISO date string (YYYY-MM-DD), got {value!r}")
    return None


def _parse_states(value: Any, where: str, problems: list[str]) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        problems.append(
            f"{where}: must be a list of state codes (supported: {sorted(SUPPORTED_STATES)}), got {value!r}"
        )
        return ()
    seen: set[str] = set()
    states: list[str] = []
    for item in value:
        if item not in SUPPORTED_STATES:
            problems.append(f"{where}: unsupported state {item!r} (supported: {sorted(SUPPORTED_STATES)})")
        elif item in seen:
            problems.append(f"{where}: duplicate state {item!r}")
        else:
            seen.add(item)
            states.append(item)
    return tuple(states)


def _parse_share(value: Any, where: str, problems: list[str]) -> Fraction | None:
    if not isinstance(value, str) or not value.strip():
        problems.append(f"{where}: must be a rational string (e.g. '1/3' or '0.5'), got {value!r}")
        return None
    try:
        share = Fraction(value.strip())
    except ValueError, ZeroDivisionError:
        problems.append(f"{where}: invalid rational share {value!r}")
        return None
    if share <= 0:
        problems.append(f"{where}: share must be positive, got {value!r}")
        return None
    return share


def _parse_opening_capital(value: Any, where: str, problems: list[str]) -> dict[int, Decimal]:
    if not isinstance(value, dict):
        problems.append(f"{where}: must be a table mapping 4-digit year to cent-exact string, got {value!r}")
        return {}
    result: dict[int, Decimal] = {}
    for year_key, raw_amount in value.items():
        item_where = f"{where}.{year_key}"
        if not isinstance(year_key, str) or not _YEAR_KEY_RE.match(year_key) or int(year_key) <= 0:
            problems.append(f"{item_where}: year key must be a positive 4-digit string, got {year_key!r}")
            continue
        if not isinstance(raw_amount, str) or not raw_amount.strip():
            problems.append(f"{item_where}: amount must be a decimal string, got {raw_amount!r}")
            continue
        try:
            dec = Decimal(raw_amount.strip())
        except InvalidOperation:
            problems.append(f"{item_where}: invalid decimal {raw_amount!r}")
            continue
        if not dec.is_finite() or dec.quantize(_CENT) != dec:
            problems.append(f"{item_where}: amount must be cent-exact, got {raw_amount!r}")
            continue
        result[int(year_key)] = dec.quantize(_CENT)
    return result


def _parse_optional_entity_fields(raw: Mapping[str, Any], problems: list[str]) -> dict[str, str | None]:
    return {
        key: _non_empty_str(raw[key], f"entity.{key}", problems) if key in raw else None
        for key in _ENTITY_OPTIONAL_STR_KEYS
    }


def _parse_entity(data: Mapping[str, Any], problems: list[str]) -> EntityConfig | None:
    raw = data.get("entity")
    if raw is None:
        problems.append("entity: missing")
        return None
    if not isinstance(raw, dict):
        problems.append("entity: must be a table")
        return None

    for key in sorted(raw.keys() - _ENTITY_ALL_KEYS):
        problems.append(f"entity.{key}: unknown key")
    for key in _ENTITY_REQUIRED_KEYS:
        if key not in raw:
            problems.append(f"entity.{key}: missing")

    structure = _non_empty_str(raw["structure"], "entity.structure", problems) if "structure" in raw else None
    if structure is not None and structure not in SUPPORTED_STRUCTURES:
        problems.append(
            f"entity.structure: unsupported value {structure!r}; only {sorted(SUPPORTED_STRUCTURES)} supported"
        )

    method = _non_empty_str(raw["method"], "entity.method", problems) if "method" in raw else None
    if method is not None and method not in SUPPORTED_METHODS:
        problems.append(f"entity.method: unsupported value {method!r}; only {sorted(SUPPORTED_METHODS)} supported")

    states = _parse_states(raw["states"], "entity.states", problems) if "states" in raw else ()

    active_raw = raw.get("active_business")
    active_business: bool | None = active_raw if isinstance(active_raw, bool) else None
    if "active_business" in raw and active_business is None:
        problems.append(f"entity.active_business: must be a boolean, got {active_raw!r}")

    start_date = (
        _parse_date(raw["business_start_date"], "entity.business_start_date", problems)
        if "business_start_date" in raw
        else None
    )
    state_of_formation = (
        _non_empty_str(raw["state_of_formation"], "entity.state_of_formation", problems)
        if "state_of_formation" in raw
        else None
    )

    optional_entity = _parse_optional_entity_fields(raw, problems)

    if (
        structure is None
        or method is None
        or active_business is None
        or start_date is None
        or state_of_formation is None
    ):
        return None
    return EntityConfig(
        structure=structure,
        method=method,
        states=states,
        active_business=active_business,
        business_start_date=start_date,
        state_of_formation=state_of_formation,
        legal_name=optional_entity["legal_name"],
        ein=optional_entity["ein"],
        ca_sos_file_number=optional_entity["ca_sos_file_number"],
        address=optional_entity["address"],
        business_activity=optional_entity["business_activity"],
        business_activity_code=optional_entity["business_activity_code"],
    )


def _parse_one_member(idx: int, raw: Any, problems: list[str]) -> MemberConfig | None:
    prefix = f"member[{idx}]"
    if not isinstance(raw, dict):
        problems.append(f"{prefix}: must be a table")
        return None

    for key in sorted(raw.keys() - _MEMBER_ALL_KEYS):
        problems.append(f"{prefix}.{key}: unknown key")
    for key in _MEMBER_REQUIRED_KEYS:
        if key not in raw:
            problems.append(f"{prefix}.{key}: missing")

    member_id = _non_empty_str(raw["id"], f"{prefix}.id", problems) if "id" in raw else None
    if member_id is not None and not _SLUG_RE.match(member_id):
        problems.append(f"{prefix}.id: {member_id!r} must be letters, digits, '-' and '_' only")

    name = _non_empty_str(raw["name"], f"{prefix}.name", problems) if "name" in raw else None
    capital_account = (
        _non_empty_str(raw["capital_account"], f"{prefix}.capital_account", problems)
        if "capital_account" in raw
        else None
    )
    distribution_account = (
        _non_empty_str(raw["distribution_account"], f"{prefix}.distribution_account", problems)
        if "distribution_account" in raw
        else None
    )
    profit_share = (
        _parse_share(raw["profit_share"], f"{prefix}.profit_share", problems) if "profit_share" in raw else None
    )
    loss_share = _parse_share(raw["loss_share"], f"{prefix}.loss_share", problems) if "loss_share" in raw else None
    capital_share = (
        _parse_share(raw["capital_share"], f"{prefix}.capital_share", problems) if "capital_share" in raw else None
    )
    resident_state = (
        _non_empty_str(raw["resident_state"], f"{prefix}.resident_state", problems) if "resident_state" in raw else None
    )
    opening_capital = (
        _parse_opening_capital(raw["opening_capital"], f"{prefix}.opening_capital", problems)
        if "opening_capital" in raw
        else {}
    )

    if (
        member_id is None
        or name is None
        or capital_account is None
        or distribution_account is None
        or profit_share is None
        or loss_share is None
        or capital_share is None
        or resident_state is None
    ):
        return None
    return MemberConfig(
        id=member_id,
        name=name,
        capital_account=capital_account,
        distribution_account=distribution_account,
        profit_share=profit_share,
        loss_share=loss_share,
        capital_share=capital_share,
        resident_state=resident_state,
        opening_capital=opening_capital,
    )


def _check_member_aggregates(members: list[MemberConfig], problems: list[str]) -> None:
    seen_ids: set[str] = set()
    seen_cap: set[str] = set()
    seen_dist: set[str] = set()
    for idx, member in enumerate(members):
        if member.id in seen_ids:
            problems.append(f"member[{idx}].id: duplicate member id {member.id!r}")
        seen_ids.add(member.id)
        if member.capital_account in seen_cap:
            problems.append(f"member[{idx}].capital_account: duplicate capital_account {member.capital_account!r}")
        seen_cap.add(member.capital_account)
        if member.distribution_account in seen_dist:
            problems.append(
                f"member[{idx}].distribution_account: duplicate distribution_account {member.distribution_account!r}"
            )
        seen_dist.add(member.distribution_account)

    for field_name in ("profit_share", "loss_share", "capital_share"):
        total = sum((getattr(m, field_name) for m in members), Fraction(0))
        if total != Fraction(1):
            problems.append(f"member.{field_name}: shares must sum to 1 (got {total})")


def _parse_members(data: Mapping[str, Any], problems: list[str]) -> tuple[MemberConfig, ...]:
    raw = data.get("member")
    if raw is None:
        problems.append("member: missing")
        return ()
    if not isinstance(raw, list):
        problems.append("member: must be an array of `[[member]]` tables")
        return ()
    if len(raw) < 2:
        problems.append(f"member: at least 2 members are required for a partnership (got {len(raw)})")

    parsed = [m for idx, entry in enumerate(raw) if (m := _parse_one_member(idx, entry, problems)) is not None]
    if len(parsed) == len(raw) and parsed:
        _check_member_aggregates(parsed, problems)
    return tuple(parsed)


def _parse_account_review_tags(raw: Mapping[str, Any], prefix: str, problems: list[str]) -> tuple[str, ...]:
    if "review_tags" not in raw:
        return ()
    value = raw["review_tags"]
    if not isinstance(value, list) or not all(isinstance(tag, str) for tag in value):
        problems.append(f"{prefix}.review_tags: must be a list of strings, got {value!r}")
        return ()
    seen: set[str] = set()
    tags: list[str] = []
    for tag in value:
        if tag not in VALID_REVIEW_TAGS:
            problems.append(f"{prefix}.review_tags: unknown tag {tag!r} (valid: {sorted(VALID_REVIEW_TAGS)})")
        elif tag in seen:
            problems.append(f"{prefix}.review_tags: duplicate tag {tag!r}")
        else:
            seen.add(tag)
            tags.append(tag)
    return tuple(tags)


def _parse_other_deduction_label(
    raw: Mapping[str, Any], form1065: str | None, prefix: str, problems: list[str]
) -> str | None:
    has_label = "other_deduction_label" in raw
    if form1065 == "deductions.20":
        if not has_label:
            problems.append(f"{prefix}.other_deduction_label: required when form1065 is 'deductions.20'")
            return None
        return _non_empty_str(raw["other_deduction_label"], f"{prefix}.other_deduction_label", problems)
    if has_label:
        problems.append(f"{prefix}.other_deduction_label: only allowed when form1065 is 'deductions.20'")
    return None


def _parse_deductible_pct(raw: Mapping[str, Any], prefix: str, problems: list[str]) -> int:
    if "deductible_pct" not in raw:
        return 100
    pct_raw = raw["deductible_pct"]
    if isinstance(pct_raw, int) and not isinstance(pct_raw, bool) and 0 <= pct_raw <= 100:
        return pct_raw
    problems.append(f"{prefix}.deductible_pct: must be an integer in 0..100, got {pct_raw!r}")
    return 100


def _parse_ca_adjustment(raw: Mapping[str, Any], prefix: str, problems: list[str]) -> str:
    if "ca_adjustment" not in raw:
        return "none"
    ca_raw = raw["ca_adjustment"]
    if isinstance(ca_raw, str) and ca_raw in VALID_CA_ADJUSTMENTS:
        return ca_raw
    problems.append(f"{prefix}.ca_adjustment: must be one of {sorted(VALID_CA_ADJUSTMENTS)}, got {ca_raw!r}")
    return "none"


def _parse_one_account(number: str, raw: Any, problems: list[str]) -> AccountTaxMap | None:
    prefix = f"accounts.{number}"
    if not number.strip():
        problems.append(f"{prefix}: account number must not be empty")
    if not isinstance(raw, dict):
        problems.append(f"{prefix}: must be a table")
        return None

    for key in sorted(raw.keys() - _ACCOUNT_KEYS):
        problems.append(f"{prefix}.{key}: unknown key")

    form1065: str | None = None
    if "form1065" not in raw:
        problems.append(f"{prefix}.form1065: missing")
    else:
        form1065 = _non_empty_str(raw["form1065"], f"{prefix}.form1065", problems)
        if form1065 is not None and form1065 not in VALID_FORM1065_TARGETS:
            problems.append(f"{prefix}.form1065: unknown target {form1065!r}")

    label = _parse_other_deduction_label(raw, form1065, prefix, problems)
    deductible_pct = _parse_deductible_pct(raw, prefix, problems)
    ca_adjustment = _parse_ca_adjustment(raw, prefix, problems)
    if form1065 in VALID_FORM1065_TARGETS and form1065 not in DEDUCTIBLE_TARGETS:
        if deductible_pct != 100:
            problems.append(f"{prefix}.deductible_pct: only allowed on deduction/COGS targets, not {form1065!r}")
        if ca_adjustment != "none":
            problems.append(f"{prefix}.ca_adjustment: only allowed on deduction/COGS targets, not {form1065!r}")
    review_tags = _parse_account_review_tags(raw, prefix, problems)
    note = _non_empty_str(raw["note"], f"{prefix}.note", problems) if "note" in raw else None

    if form1065 is None:
        return None
    return AccountTaxMap(
        number=number,
        form1065=form1065,
        other_deduction_label=label,
        deductible_pct=deductible_pct,
        ca_adjustment=ca_adjustment,
        review_tags=review_tags,
        note=note,
    )


def _parse_accounts(data: Mapping[str, Any], problems: list[str]) -> dict[str, AccountTaxMap]:
    raw = data.get("accounts")
    if raw is None:
        problems.append("accounts: missing")
        return {}
    if not isinstance(raw, dict):
        problems.append("accounts: must be a table")
        return {}
    accounts: dict[str, AccountTaxMap] = {}
    for key, entry in raw.items():
        number = str(key)
        parsed = _parse_one_account(number, entry, problems)
        if parsed is not None:
            accounts[number] = parsed
    return accounts


def parse_tax_config(text: str) -> TaxConfig:
    """Parse `tax.toml` text, or raise `TaxError` naming every malformed/unknown/missing key."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise TaxError(f"tax.toml is not valid TOML: {exc}") from exc

    problems: list[str] = [f"{key}: unknown key" for key in sorted(data.keys() - _TOP_LEVEL_KEYS)]
    entity = _parse_entity(data, problems)
    members = _parse_members(data, problems)
    accounts = _parse_accounts(data, problems)

    if problems or entity is None:
        raise TaxError("tax.toml is malformed:\n  " + "\n  ".join(problems))
    return TaxConfig(entity=entity, members=members, accounts=accounts)


def load_tax_config(path: pathlib.Path) -> TaxConfig:
    """Read and parse `tax.toml` at `path`, raising `TaxError` if unreadable or malformed."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise TaxError(f"{path}: cannot read tax config: {exc}") from exc
    return parse_tax_config(text)


def _check_account_chart_match(config: TaxConfig, by_number: Mapping[str, DesiredAccount], problems: list[str]) -> None:
    postable = {a.number for a in by_number.values() if not a.is_group}
    for number in sorted(postable - config.accounts.keys()):
        problems.append(f"accounts.{number}: missing mapping for postable chart account {by_number[number].name!r}")
    for number in sorted(config.accounts.keys() - by_number.keys()):
        problems.append(f"accounts.{number}: unknown account (not in chart.coa)")
    for number in sorted((config.accounts.keys() & by_number.keys()) - postable):
        problems.append(f"accounts.{number}: cannot map group account {by_number[number].name!r}")

    for number, mapping in sorted(config.accounts.items()):
        account = by_number.get(number)
        if account is None or account.is_group:
            continue
        if account.root_type in ("Income", "Expense"):
            if mapping.form1065 not in _PL_TARGETS:
                problems.append(
                    f"accounts.{number}: {account.root_type} account cannot map to P&L-incompatible target {mapping.form1065!r}"
                )
        elif account.root_type in ("Asset", "Liability", "Equity"):
            if mapping.form1065 not in _BS_TARGETS:
                problems.append(
                    f"accounts.{number}: {account.root_type} account cannot map to balance-sheet-incompatible target {mapping.form1065!r}"
                )
        else:
            problems.append(f"accounts.{number}: unsupported root_type {account.root_type!r}")


def _check_member_chart_accounts(
    config: TaxConfig, by_number: Mapping[str, DesiredAccount], problems: list[str]
) -> None:
    for idx, member in enumerate(config.members):
        for field_name, expected_target in (
            ("capital_account", "capital.contribution"),
            ("distribution_account", "capital.distribution"),
        ):
            number = getattr(member, field_name)
            where = f"member[{idx}].{field_name}"
            account = by_number.get(number)
            if account is None:
                problems.append(f"{where}: account {number!r} is not in chart.coa")
                continue
            if account.is_group:
                problems.append(f"{where}: account {number!r} is a group account")
            if account.root_type != "Equity":
                problems.append(f"{where}: account {number!r} has root_type {account.root_type!r}, expected 'Equity'")
            mapped = config.accounts.get(number)
            if mapped is not None and mapped.form1065 != expected_target:
                problems.append(
                    f"{where}: account {number!r} must map to {expected_target!r} (got {mapped.form1065!r})"
                )


def validate_tax_config(config: TaxConfig, chart: Sequence[DesiredAccount]) -> None:
    """Validate `config` against `chart`, raising `TaxError` listing every inconsistency."""
    by_number = {a.number: a for a in chart}
    problems: list[str] = []
    _check_account_chart_match(config, by_number, problems)
    _check_member_chart_accounts(config, by_number, problems)
    if problems:
        raise TaxError("tax.toml failed chart validation:\n  " + "\n  ".join(problems))
