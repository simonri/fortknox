"""Dimension services: the entry points other modules import (PLAN 4.10).

DIMENSION_RULE_TYPES, rule_value_problem (api.dimensions.rule_value) and import_existing_dimension_codes
(api.dimensions.import_existing) are ported (ledger.api.01). DIMENSION_RULE_POLICY, DimensionsBagSchema and the
dimension error classes are still stubs, owned by ledger.api.08 (dimension-rule-policy.ts, dimension-resolver.ts,
dimension-errors.ts): copied verbatim from the TS so that request schemas built on them (lib/api/schemas.ts) import.
"""

from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal
from uuid import UUID

from api.common.port_stub import PortStub
from api.common.zod import ZString, max_len, min_len, regex
from api.dimensions.rule_value import DIMENSION_RULE_TYPES, DimensionRuleType, rule_value_problem

if TYPE_CHECKING:
  from api.accounts.ops import OperationOutcome

__all__ = ["DIMENSION_RULE_TYPES", "DimensionRuleType", "rule_value_problem"]

type DimensionRulePolicy = Literal["enforced", "exempt"]

# src/lib/bookkeeping/dimension-rule-policy.ts:DIMENSION_RULE_POLICY (stub: value copied verbatim, key order kept)
DIMENSION_RULE_POLICY: dict[str, DimensionRulePolicy] = {
  "manual": "enforced",
  "bank_transaction": "enforced",
  "inbox_item": "enforced",
  "invoice_created": "enforced",
  "invoice_paid": "enforced",
  "invoice_cash_payment": "enforced",
  "supplier_invoice_registered": "enforced",
  "supplier_invoice_paid": "enforced",
  "supplier_invoice_cash_payment": "enforced",
  "supplier_invoice_privately_paid": "enforced",
  "salary_payment": "enforced",
  "webshop_order": "enforced",
  "expense_claim": "enforced",
  "reminder_fee": "enforced",
  "opening_balance": "exempt",
  "import": "exempt",
  "year_end": "exempt",
  "result_appropriation": "exempt",
  "currency_revaluation": "exempt",
  "storno": "exempt",
  "correction": "exempt",
  "credit_note": "exempt",
  "supplier_credit_note": "exempt",
  "system": "exempt",
  "accrual": "exempt",
  "vat_settlement": "exempt",
  "rot_rut_payout": "exempt",
  "rot_rut_reclaim": "exempt",
  "expense_payout": "exempt",
  "stripe_payout": "exempt",
}

# src/lib/bookkeeping/dimension-resolver.ts:DimensionsBagSchema (stub: schema copied verbatim). z.record(key, value):
# keys are canonical SIE dimension numbers, values must not break SIE field framing.
type DimensionKey = Annotated[ZString, regex(r"^[1-9]\d*$", "Dimensionsnyckel måste vara ett SIE-dimensionsnummer")]
type DimensionCode = Annotated[ZString, min_len(1), max_len(40), regex(r'^[^"{}]+$', 'Dimensionskod får inte innehålla ", { eller }')]
type DimensionsBagSchema = dict[DimensionKey, DimensionCode]


# Typed dimension errors (lib/bookkeeping/dimension-errors.ts). Stub classes with the original constructor: the
# error dispatch (api.common.errors, api.common.error_messages) checks isinstance against them and reads the public
# fields as instance attributes named as in the TS (`issues`, `violations`), with `code` per class. Constructing one
# raises PortStub until ledger ports them.


class DimensionValidationError(Exception):
  """DIMENSION_VALIDATION_FAILED: a dimension value missing from the registry or archived (`issues`)."""

  code = "DIMENSION_VALIDATION_FAILED"
  FIELDS: ClassVar[tuple[str, ...]] = ("issues",)

  def __init__(self, issues: list[Any]) -> None:
    raise PortStub("src/lib/bookkeeping/dimension-errors.ts:DimensionValidationError")


class MandatoryDimensionMissingError(Exception):
  """MANDATORY_DIMENSION_MISSING: an active 'required' account_dimension_rules rule unsatisfied at commit
  (`violations`: [{account_number, sie_dim_no, dimension_name}])."""

  code = "MANDATORY_DIMENSION_MISSING"
  FIELDS: ClassVar[tuple[str, ...]] = ("violations",)

  def __init__(self, violations: list[Any]) -> None:
    raise PortStub("src/lib/bookkeeping/dimension-errors.ts:MandatoryDimensionMissingError")


def format_dimension_validation_issues(raw: Any) -> str | None:
  """The Swedish sentences for a DIMENSION_VALIDATION_FAILED issue list (any shape), or None when it has none."""
  raise PortStub("src/lib/bookkeeping/dimension-errors.ts:formatDimensionValidationIssues")


async def import_existing_dimension_codes(session: Any, company_id: UUID, log: Any) -> "OperationOutcome":
  """Register the dimension codes already on journal lines as archived values (ok with data {created}, or a
  failure code). The scan is api.dimensions.import_existing, imported here: the request schemas import this module
  before the error machinery it needs has loaded."""
  from api.accounts.ops import LedgerOperationContext
  from api.dimensions import import_existing

  return await import_existing.import_existing_dimension_codes(LedgerOperationContext(session=session, company_id=company_id, log=log))
