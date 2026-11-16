"""Dimension services. Stubs for the parts other modules need before ledger is ported (PLAN 4.10).

The constants and DimensionsBagSchema are stubs too: copied verbatim from the TS so that request schemas built on
them (lib/api/schemas.ts) import; the ledger executor replaces them with the real port and closes the stub rows.
"""

from typing import Annotated, Any, ClassVar, Literal, get_args

from api.common.port_stub import PortStub
from api.common.zod import ZString, max_len, min_len, regex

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

# src/lib/dimensions/rule-value.ts:DIMENSION_RULE_TYPES (stub: value copied verbatim)
type DimensionRuleType = Literal["required", "default", "fixed"]
DIMENSION_RULE_TYPES: tuple[DimensionRuleType, ...] = get_args(DimensionRuleType.__value__)

# src/lib/bookkeeping/dimension-resolver.ts:DimensionsBagSchema (stub: schema copied verbatim). z.record(key, value):
# keys are canonical SIE dimension numbers, values must not break SIE field framing.
type DimensionKey = Annotated[ZString, regex(r"^[1-9]\d*$", "Dimensionsnyckel måste vara ett SIE-dimensionsnummer")]
type DimensionCode = Annotated[ZString, min_len(1), max_len(40), regex(r'^[^"{}]+$', 'Dimensionskod får inte innehålla ", { eller }')]
type DimensionsBagSchema = dict[DimensionKey, DimensionCode]


def rule_value_problem(rule_type: DimensionRuleType, has_value: bool) -> str | None:
  raise PortStub("src/lib/dimensions/rule-value.ts:ruleValueProblem")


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


def coerce_dimensions_bag(value: Any) -> dict[str, str] | None:
  """src/lib/bookkeeping/dimension-resolver.ts coerceDimensionsBag: a request's dimensions bag normalized through the
  gate the MCP door uses, None when there is none. Stub (PLAN 4.10), needed by documents.api.01 (inbox convert)."""
  raise PortStub("src/lib/bookkeeping/dimension-resolver.ts:coerceDimensionsBag")


async def import_existing_dimension_codes(session: Any, company_id: Any, log: Any) -> Any:
  """Register the dimension codes already on journal lines as archived values (an OperationOutcome-shaped result:
  ok with data {created}, or a failure code)."""
  raise PortStub("src/lib/dimensions/import-existing.ts:importExistingDimensionCodes")
