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


async def import_existing_dimension_codes(session: Any, company_id: Any, log: Any) -> Any:
  """Register the dimension codes already on journal lines as archived values (an OperationOutcome-shaped result:
  ok with data {created}, or a failure code)."""
  raise PortStub("src/lib/dimensions/import-existing.ts:importExistingDimensionCodes")


# ── Stubs for the bookkeeping engine (bookkeeping.api.01: createJournalEntry / reverseEntry) ─────────────────────


def normalize_line_dimensions(line: Any) -> dict[str, str]:
  """src/lib/bookkeeping/dimension-resolver.ts normalizeLineDimensions: a line's dimensions bag in canonical form
  (cost_center/project aliases on keys '1'/'6', numeric keys canonicalised, values trimmed, an empty value clears)."""
  raise PortStub("src/lib/bookkeeping/dimension-resolver.ts:normalizeLineDimensions")


def dimensions_bag_key(dimensions: dict[str, str] | None = None) -> str:
  """src/lib/bookkeeping/dimension-resolver.ts dimensionsBagKey: a stable serialization of a NORMALIZED bag for
  grouping keys (keys sorted as Array.prototype.sort sorts strings; '' for no bag). Stub (PLAN 4.10) for
  bookkeeping.api.02's storno_service.correct_entry (port/ledger has it as api.dimensions.resolver.dimensions_bag_key)."""
  raise PortStub("src/lib/bookkeeping/dimension-resolver.ts:dimensionsBagKey")


def merge_dimension_bags(base: dict[str, str] | None = None, override: dict[str, str] | None = None) -> dict[str, str] | None:
  """src/lib/bookkeeping/dimension-resolver.ts mergeDimensionBags: `override` wins per key over `base`, normalized; None
  when neither is given or the merge is empty. Stub (PLAN 4.10) for bookkeeping.api.02's accruals_from_invoices
  (port/ledger has it as api.dimensions.resolver.merge_dimension_bags)."""
  raise PortStub("src/lib/bookkeeping/dimension-resolver.ts:mergeDimensionBags")


def coerce_dimensions_bag(raw: Any) -> dict[str, str] | None:
  """src/lib/bookkeeping/dimension-resolver.ts coerceDimensionsBag: an untyped bag through DimensionsBagSchema and
  normalizeLineDimensions; None when invalid or empty."""
  raise PortStub("src/lib/bookkeeping/dimension-resolver.ts:coerceDimensionsBag")


async def validate_entry_dimensions(session: Any, company_id: Any, lines: list[Any]) -> None:
  """src/lib/bookkeeping/dimension-resolver.ts validateEntryDimensions: the soft registry validation of an entry's
  line bags; raises DimensionValidationError for a company with dimensions enabled and an unknown/archived value."""
  raise PortStub("src/lib/bookkeeping/dimension-resolver.ts:validateEntryDimensions")


async def fetch_active_dimension_rules(session: Any, company_id: Any) -> list[dict[str, Any]] | None:
  """src/lib/bookkeeping/dimension-rules.ts fetchActiveDimensionRules: the company's active account_dimension_rules,
  or None when the read failed (callers fail open)."""
  raise PortStub("src/lib/bookkeeping/dimension-rules.ts:fetchActiveDimensionRules")


def apply_dimension_rules(lines: list[Any], rules: list[dict[str, Any]]) -> list[Any]:
  """src/lib/bookkeeping/dimension-rules.ts applyDimensionRules: 'default'/'fixed' rule values onto the line bags."""
  raise PortStub("src/lib/bookkeeping/dimension-rules.ts:applyDimensionRules")


def assert_mandatory_dimensions(lines: list[Any], rules: list[dict[str, Any]]) -> None:
  """src/lib/bookkeeping/dimension-rules.ts assertMandatoryDimensions: raises MandatoryDimensionMissingError for a
  line on an account whose 'required' rule it does not satisfy."""
  raise PortStub("src/lib/bookkeeping/dimension-rules.ts:assertMandatoryDimensions")


def is_dimension_rule_exempt_source(source_type: str | None) -> bool:
  """src/lib/bookkeeping/dimension-rules.ts isDimensionRuleExemptSource."""
  raise PortStub("src/lib/bookkeeping/dimension-rules.ts:isDimensionRuleExemptSource")


def is_dimension_validation_exempt_source(source_type: str | None) -> bool:
  """src/lib/bookkeeping/dimension-rules.ts isDimensionValidationExemptSource."""
  raise PortStub("src/lib/bookkeeping/dimension-rules.ts:isDimensionValidationExemptSource")


def carries_object_balances(account_number: str) -> bool:
  """src/lib/bookkeeping/dimension-carry.ts carriesObjectBalances: whether the account's IB is split per object (every
  balance-sheet account except the VAT accounts, 26xx)."""
  raise PortStub("src/lib/bookkeeping/dimension-carry.ts:carriesObjectBalances")


async def fetch_accumulating_dimensions(session: Any, company_id: Any) -> set[str]:
  """src/lib/bookkeeping/dimension-carry.ts fetchAccumulatingDimensions: the company's dimensions with
  resets_annually = false, as SIE dimension numbers ('6'). Raises on a read error."""
  raise PortStub("src/lib/bookkeeping/dimension-carry.ts:fetchAccumulatingDimensions")


def split_balance_lines(target_account: str, total: Any, parts: list[dict[str, Any]] | None, line_description: str) -> list[dict[str, Any]]:
  """src/lib/bookkeeping/dimension-carry.ts splitBalanceLines: one line per object part ({dimensions, amount}) plus an
  untagged remainder, netting to `total`."""
  raise PortStub("src/lib/bookkeeping/dimension-carry.ts:splitBalanceLines")


async def retag_line_dimensions(session: Any, company_id: Any, line_id: str, dimensions: dict[str, str], reason: str, user_id: Any = None) -> Any:
  """The retag_line_dimensions RPC (db_objects: ledger, python_service): change only the dimension bag of a posted
  line, audited in dimension_retag_log; returns `{changed, log_id, old_dimensions?, new_dimensions?}`. A refusal is
  raised with the SQL's message in `.message` and its SQLSTATE in `.sqlstate` (P0001 for a rule, 42501 for the
  tenant guard). Stub (PLAN 4.10) for bookkeeping.api.02's POST /bookkeeping/journal-entry-lines/{id}/retag."""
  raise PortStub("function:retag_line_dimensions")
