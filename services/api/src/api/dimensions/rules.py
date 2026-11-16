"""Account dimension rules: the policy layer over the dimensions substrate (port of
src/lib/bookkeeping/dimension-rules.ts). Rules live in account_dimension_rules, one per (account, dimension):

  'required'  the account cannot be POSTED without a value: assert_mandatory_dimensions at commit_entry and, for the
              bulk-book path that bypasses the engine, in every bulk-book door. Drafts may be incomplete by design;
              storno/correction never pass through commit, so history always reverses regardless of policy.
  'default'   pre-applied to the line bag at draft creation when the key is absent (user-overridable).
  'fixed'     ALWAYS applied at draft creation (overwrites the caller's key): the account is pinned to one value.

Zero rules (every company by default) short-circuits everything. Rule fetches FAIL OPEN like the soft registry
validation: a transient DB error must not block bookkeeping.

The rule-management service (CRUD over the table) is api.dimensions.rules_service.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.dimensions.errors import MandatoryDimensionMissingError, MandatoryDimensionViolation
from api.dimensions.resolver import normalize_line_dimensions
from api.dimensions.rule_policy import DIMENSION_RULE_POLICY, DimensionRulePolicy

__all__ = [
  "DIMENSION_RULE_EXEMPT_SOURCE_TYPES",
  "DIMENSION_RULE_POLICY",
  "DIMENSION_VALIDATION_EXEMPT_SOURCE_TYPES",
  "AccountDimensionRule",
  "DimensionRulePolicy",
  "apply_dimension_rules",
  "assert_mandatory_dimensions",
  "fetch_active_dimension_rules",
  "is_dimension_rule_exempt_source",
  "is_dimension_validation_exempt_source",
]


class AccountDimensionRule(TypedDict):
  account_number: str
  rule_type: Literal["required", "default", "fixed"]
  sie_dim_no: str
  """Canonical SIE dimension number as a string key, e.g. '6'."""
  dimension_name: str
  value_code: str | None
  """Value code for default/fixed rules; None for required."""


async def fetch_active_dimension_rules(session: AsyncSession, company_id: UUID) -> list[AccountDimensionRule] | None:
  """All ACTIVE rules for the company, or None on any failure (callers fail open, as validate_entry_dimensions
  does). The table is tiny and indexed on (company_id, account_number): one fetch per booking is the whole cost for
  rule-less companies. Fail-open covers thrown exceptions too: policy lookups never take bookkeeping down."""
  try:
    async with session.begin_nested():
      result = await session.execute(
        text("""
          SELECT r.account_number, r.rule_type, d.sie_dim_no, d.name AS dimension_name, v.code AS value_code
          FROM account_dimension_rules r
          JOIN dimensions d ON d.id = r.dimension_id AND d.company_id = r.company_id
          LEFT JOIN dimension_values v ON v.id = r.value_id
          WHERE r.company_id = :c AND r.is_active = true
        """),
        {"c": company_id},
      )
      rows = [dict(row) for row in result.mappings()]
  except Exception:
    return None
  return [
    {
      "account_number": row["account_number"],
      "rule_type": row["rule_type"],
      "sie_dim_no": str(row["sie_dim_no"]),
      "dimension_name": row["dimension_name"],
      "value_code": row["value_code"],
    }
    for row in rows
  ]


def _by_account(rules: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
  by_account: dict[str, list[Mapping[str, Any]]] = {}
  for rule in rules:
    by_account.setdefault(rule["account_number"], []).append(rule)
  return by_account


def apply_dimension_rules[T: Mapping[str, Any]](lines: list[T], rules: Sequence[Mapping[str, Any]]) -> list[T]:
  """Apply default/fixed rules onto entry lines before validation + insert. Returns the SAME list when nothing
  applies (zero allocation on the common path); otherwise a copy where affected lines are new dicts carrying the
  augmented bag (aliases folded in first and then cleared, so the returned lines are bag-authoritative). Lines the
  rules leave alone are the same objects."""
  applicable = [r for r in rules if r["rule_type"] in ("default", "fixed") and r.get("value_code")]
  if not applicable:
    return lines

  by_account = _by_account(applicable)
  any_changed = False
  result: list[T] = []
  for line in lines:
    for_account = by_account.get(line["account_number"])
    if not for_account:
      result.append(line)
      continue
    bag = normalize_line_dimensions(line)
    changed = False
    for rule in for_account:
      if rule["rule_type"] == "fixed":
        if bag.get(rule["sie_dim_no"]) != rule["value_code"]:
          bag[rule["sie_dim_no"]] = rule["value_code"]
          changed = True
      elif rule["sie_dim_no"] not in bag:
        bag[rule["sie_dim_no"]] = rule["value_code"]
        changed = True
    if not changed:
      result.append(line)
      continue
    any_changed = True
    # The bag now carries everything (aliases folded by normalize): clear the deprecated aliases so downstream
    # normalization cannot resurrect a value a fixed rule just overwrote.
    result.append({**line, "dimensions": bag, "cost_center": None, "project": None})  # type: ignore[arg-type]

  return result if any_changed else lines


def assert_mandatory_dimensions(lines: Sequence[Mapping[str, Any]], rules: Sequence[Mapping[str, Any]]) -> None:
  """Raise MandatoryDimensionMissingError when any ACTIVE 'required' rule is unsatisfied. One violation per
  (account, dimension) however many lines miss it, so the Swedish message stays readable for multi-line entries."""
  required = [r for r in rules if r["rule_type"] == "required"]
  if not required:
    return

  by_account = _by_account(required)
  violations: dict[str, MandatoryDimensionViolation] = {}
  for line in lines:
    for_account = by_account.get(line["account_number"])
    if not for_account:
      continue
    bag = normalize_line_dimensions(line)
    for rule in for_account:
      if not bag.get(rule["sie_dim_no"]):
        # Map.set on an existing key keeps its first position and takes the new value.
        violations[f"{line['account_number']} {rule['sie_dim_no']}"] = {
          "account_number": line["account_number"],
          "sie_dim_no": rule["sie_dim_no"],
          "dimension_name": rule["dimension_name"],
        }

  if violations:
    raise MandatoryDimensionMissingError(list(violations.values()))


DIMENSION_RULE_EXEMPT_SOURCE_TYPES: frozenset[str] = frozenset(s for s, policy in DIMENSION_RULE_POLICY.items() if policy == "exempt")
"""The exempt bucket of DIMENSION_RULE_POLICY."""


def is_dimension_rule_exempt_source(source_type: str | None) -> bool:
  return source_type is not None and source_type in DIMENSION_RULE_EXEMPT_SOURCE_TYPES


DIMENSION_VALIDATION_EXEMPT_SOURCE_TYPES: frozenset[str] = frozenset({"accrual"})
"""Source types exempt from the SOFT REGISTRY VALIDATION (validate_entry_dimensions). Deliberately a second and much
narrower set than DIMENSION_RULE_EXEMPT_SOURCE_TYPES: that one governs policy (required/default/fixed rules), this one
whether a tagged bag has to resolve against the registry at all.

Only 'accrual' qualifies: a periodisering dissolution replays the ORIGIN entry's bag verbatim, so the storno argument
applies (the value may have been archived since; rejecting the copy would strand every remaining installment while
the interim account stays overstated). The tag itself is kept, never stripped. import/opening_balance carry
user-supplied codes on a FIRST posting, so they are validated."""


def is_dimension_validation_exempt_source(source_type: str | None) -> bool:
  return source_type is not None and source_type in DIMENSION_VALIDATION_EXEMPT_SOURCE_TYPES
