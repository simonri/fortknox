"""Dimension services. Stubs for the parts other modules need before ledger is ported (PLAN 4.10).

The constants and DimensionsBagSchema are stubs too: copied verbatim from the TS so that request schemas built on
them (lib/api/schemas.ts) import; the ledger executor replaces them with the real port and closes the stub rows.
"""

from typing import Annotated, Literal, get_args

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
