"""Account dimension rules (account_dimension_rules, dimensions PR10): per account and dimension, 'required' (the
account cannot be posted without a value), 'default' (pre-filled on a line that has none) or 'fixed' (always
applied). Port of src/lib/dimensions/rules-service.ts, ported early by ledger.api.01: the one implementation behind
the dashboard routes (/dimensions/rules), the v1 operations and their MCP tools.

- the dimension must be the company's;
- a default/fixed value must be an ACTIVE value of that same dimension: a rule on a foreign or archived value would
  make every booking on the account fail registry validation;
- the account must be an active account in the chart: a rule on a missing account never fires and only confuses;
- required carries no value, default and fixed carry one (rule_value_problem): the request schema checks a create,
  this service checks an update against the rule's effective type;
- one rule per account and dimension: the DB UNIQUE is the arbiter.

Any member who may write may write rules (the dashboard's requireWrite), so there is no owner/admin gate. A dry run
runs every check and writes nothing.
"""

from collections.abc import Mapping
from typing import Any

from api.accounts.ops import LedgerOperationContext, OperationOutcome, attempt, failure, sqlstate
from api.dimensions.rule_value import rule_value_problem

# RULE_SELECT: the rule with its dimension (the composite FK account_dimension_rules_dimension_id_company_id_fkey)
# and its value (account_dimension_rules_value_id_fkey), both to-one.
_RULE_SELECT = """
  SELECT r.id, r.account_number, r.rule_type, r.value_id, r.is_active,
         d.id AS dimension_id, d.sie_dim_no, d.name AS dimension_name,
         v.code AS value_code, v.name AS value_name
  FROM account_dimension_rules r
  JOIN dimensions d ON d.id = r.dimension_id AND d.company_id = r.company_id
  LEFT JOIN dimension_values v ON v.id = r.value_id
"""


def to_rule_dto(row: Mapping[str, Any]) -> dict[str, Any]:
  """The public shape of a rule: the dashboard's DTO, qualified ids throughout."""
  return {
    "account_dimension_rule_id": row["id"],
    "account_number": row["account_number"],
    "dimension_id": row["dimension_id"],
    "sie_dim_no": row["sie_dim_no"],
    "dimension_name": row["dimension_name"],
    "rule_type": row["rule_type"],
    "value_id": row["value_id"],
    "value_code": row["value_code"],
    "value_name": row["value_name"],
    "is_active": row["is_active"],
  }


def _rule_not_found() -> OperationOutcome:
  return failure("DIMENSION_RULE_NOT_FOUND")


def _failed(error: BaseException) -> OperationOutcome:
  return failure("UNKNOWN_ERROR", error=error)


async def _read_rule(ctx: LedgerOperationContext, rule_id: Any) -> Any:
  return await attempt(ctx.session, f"{_RULE_SELECT} WHERE r.id = :id AND r.company_id = :c", {"id": rule_id, "c": ctx.company_id})


async def list_account_dimension_rules(ctx: LedgerOperationContext, account_number: str | None = None) -> OperationOutcome:
  """Every rule of the company (or of one account), by account number."""
  where = "WHERE r.company_id = :c" + (" AND r.account_number = :n" if account_number else "")
  result = await attempt(ctx.session, f"{_RULE_SELECT} {where} ORDER BY r.account_number ASC, r.id ASC", {"c": ctx.company_id, "n": account_number})
  if result.error is not None:
    ctx.log.error("dimension rule list failed", error=str(result.error))
    return _failed(result.error)
  return OperationOutcome(ok=True, data={"rules": [to_rule_dto(row) for row in result.rows]})


async def _check_rule_value(ctx: LedgerOperationContext, dimension_id: Any, value_id: Any, not_found_sv: str) -> OperationOutcome | None:
  """The value a default/fixed rule points at must be an active value of the rule's own dimension in this company."""
  read = await attempt(
    ctx.session,
    "SELECT id, is_active FROM dimension_values WHERE id = :id AND company_id = :c AND dimension_id = :d",
    {"id": value_id, "c": ctx.company_id, "d": dimension_id},
  )
  if read.error is not None:
    return _failed(read.error)
  if not read.first:
    return failure("DIMENSION_VALUE_NOT_FOUND", message_sv=not_found_sv, details={"value_id": value_id})
  if not read.first["is_active"]:
    return failure("DIMENSION_VALUE_ARCHIVED", details={"value_id": value_id})
  return None


def _rule_exists(account_number: str, rule_id: Any = None) -> OperationOutcome:
  return failure(
    "DIMENSION_RULE_EXISTS",
    message_sv=f"Konto {account_number} har redan en regel för den dimensionen.",
    details={"account_number": account_number, **({"account_dimension_rule_id": rule_id} if rule_id else {})},
  )


async def create_account_dimension_rule(ctx: LedgerOperationContext, body: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Create a rule (`body`: account_number, dimension_id, rule_type, and optionally value_id, is_active)."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log

  # The dimension must belong to this company (the composite FK backstops it; this answers a clean refusal instead
  # of an FK error).
  dim = await attempt(session, "SELECT id, is_active FROM dimensions WHERE id = :id AND company_id = :c", {"id": body["dimension_id"], "c": company_id})
  if dim.error is not None:
    return _failed(dim.error)
  if not dim.first:
    return failure("DIMENSION_NOT_FOUND", message_sv="Dimensionen finns inte i registret.", details={"dimension_id": body["dimension_id"]})

  value_id = body.get("value_id")
  if value_id:
    refused = await _check_rule_value(ctx, body["dimension_id"], value_id, "Värdet finns inte under den valda dimensionen.")
    if refused:
      return refused

  account = await attempt(
    session,
    "SELECT account_number FROM chart_of_accounts WHERE company_id = :c AND account_number = :n AND is_active = true",
    {"c": company_id, "n": body["account_number"]},
  )
  if account.error is not None:
    return _failed(account.error)
  if not account.first:
    return failure(
      "ACCOUNT_NOT_FOUND",
      message_sv=f"Konto {body['account_number']} finns inte som aktivt konto i kontoplanen.",
      details={"account_number": body["account_number"]},
    )

  row = {
    "account_number": body["account_number"],
    "dimension_id": body["dimension_id"],
    "rule_type": body["rule_type"],
    "value_id": value_id,
    "is_active": body["is_active"] if body.get("is_active") is not None else True,
  }

  if dry_run:
    # The UNIQUE decides at insert; the preview looks it up so a stage is refused up front instead of at approval.
    existing = await attempt(
      session,
      "SELECT id FROM account_dimension_rules WHERE company_id = :c AND account_number = :n AND dimension_id = :d",
      {"c": company_id, "n": body["account_number"], "d": body["dimension_id"]},
    )
    if existing.error is not None:
      return _failed(existing.error)
    if existing.first:
      return _rule_exists(body["account_number"], existing.first["id"])
    return OperationOutcome(ok=True, dry_run=True, preview={"account_dimension_rule_id": None, **row})

  inserted = await attempt(
    session,
    """
      INSERT INTO account_dimension_rules (company_id, account_number, dimension_id, rule_type, value_id, is_active)
      VALUES (:c, :account_number, :dimension_id, :rule_type, :value_id, :is_active)
      RETURNING id
    """,
    {"c": company_id, **row},
  )
  if inserted.error is not None:
    if sqlstate(inserted.error) == "23505":
      return _rule_exists(body["account_number"])
    log.error("dimension rule create failed", error=str(inserted.error))
    return _failed(inserted.error)
  rule = await _read_rule(ctx, inserted.first["id"] if inserted.first else None)
  if rule.error is not None or not rule.first:
    return _failed(rule.error or Exception("rule read failed"))
  return OperationOutcome(ok=True, data={"rule": to_rule_dto(rule.first)}, created=True)


async def update_account_dimension_rule(ctx: LedgerOperationContext, rule_id: str, body: Mapping[str, Any], *, dry_run: bool = False) -> OperationOutcome:
  """Change a rule's type, value or active flag (`body`: the keys the caller sent)."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log

  read = await attempt(
    session, "SELECT id, rule_type, value_id, dimension_id FROM account_dimension_rules WHERE id = :id AND company_id = :c", {"id": rule_id, "c": company_id}
  )
  if read.error is not None:
    return _failed(read.error)
  existing = read.first
  if not existing:
    return _rule_not_found()

  # The value rule holds for the rule as it will be, not for the request: switching a default rule to required must
  # also clear its value.
  effective_type = body.get("rule_type") or existing["rule_type"]
  effective_value_id = body["value_id"] if "value_id" in body else existing["value_id"]
  problem = rule_value_problem(effective_type, bool(effective_value_id))
  if problem:
    return failure("VALIDATION_ERROR", message_sv=problem, details={"field": "value_id", "rule_type": effective_type})

  if body.get("value_id"):
    refused = await _check_rule_value(ctx, existing["dimension_id"], body["value_id"], "Värdet finns inte under regelns dimension.")
    if refused:
      return refused

  changes = {key: body[key] for key in ("rule_type", "value_id", "is_active") if key in body and (key == "value_id" or body[key] is not None)}
  if not changes:
    return failure("VALIDATION_ERROR", message_sv="Ingen ändring angiven.")

  if dry_run:
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={"account_dimension_rule_id": rule_id, "changes": changes, "rule_type": effective_type, "value_id": effective_value_id},
    )

  assignments = ", ".join(f"{key} = :{key}" for key in changes)
  updated = await attempt(
    session, f"UPDATE account_dimension_rules SET {assignments} WHERE id = :id AND company_id = :c RETURNING id", {**changes, "id": rule_id, "c": company_id}
  )
  if updated.error is not None or not updated.first:
    error = updated.error if updated.error is not None else Exception("Cannot coerce the result to a single JSON object")
    log.error("dimension rule update failed", error=str(error))
    return _failed(error)
  rule = await _read_rule(ctx, rule_id)
  if rule.error is not None or not rule.first:
    return _failed(rule.error or Exception("rule read failed"))
  return OperationOutcome(ok=True, data={"rule": to_rule_dto(rule.first)})


async def delete_account_dimension_rule(ctx: LedgerOperationContext, rule_id: str, *, dry_run: bool = False) -> OperationOutcome:
  """Remove a rule; enforcement stops at once. Pausing it without losing the configuration is an update with
  is_active false."""
  session, company_id, log = ctx.session, ctx.company_id, ctx.log

  if dry_run:
    read = await attempt(
      session,
      "SELECT id, account_number, rule_type, dimension_id FROM account_dimension_rules WHERE id = :id AND company_id = :c",
      {"id": rule_id, "c": company_id},
    )
    if read.error is not None:
      return _failed(read.error)
    if not read.first:
      return _rule_not_found()
    existing = read.first
    return OperationOutcome(
      ok=True,
      dry_run=True,
      preview={
        "account_dimension_rule_id": rule_id,
        "account_number": existing["account_number"],
        "dimension_id": existing["dimension_id"],
        "rule_type": existing["rule_type"],
      },
    )

  deleted = await attempt(session, "DELETE FROM account_dimension_rules WHERE id = :id AND company_id = :c RETURNING id", {"id": rule_id, "c": company_id})
  if deleted.error is not None:
    log.error("dimension rule delete failed", error=str(deleted.error))
    return _failed(deleted.error)
  if not deleted.rows:
    return _rule_not_found()
  return OperationOutcome(ok=True, data={"deleted": True, "account_dimension_rule_id": rule_id})
