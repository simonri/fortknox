"""Journal entry, inline rättelse and dimension registry schemas of lib/api/schemas.ts."""

from typing import Annotated, Any, Literal

from pydantic import model_validator

from api.common.api_schemas._shared import (
  SINGLE_SIDED_LINE_MESSAGE,
  AccountNumber,
  IsoDate,
  NonNegativeAmount,
  Uuid,
  has_any_value,
  is_single_sided_line,
  one_of,
)
from api.common.api_schemas.enums import JournalEntrySourceTypeSchema
from api.common.zod import OMIT, RefineCtx, ZBool, ZCoerceInt, ZInt, ZNumber, ZodModel, ZString, gt, gte, lte, max_len, min_len, regex, trim
from api.dimensions.service import DIMENSION_RULE_POLICY, DimensionRuleType, DimensionsBagSchema, rule_value_problem

_VOUCHER_SERIES = regex(r"^[A-Z]$", "Verifikationsserie måste vara en bokstav A-Z")


class _SingleSidedLine(ZodModel):
  @model_validator(mode="after")
  def _single_side(self) -> Any:
    ctx = RefineCtx()
    if not is_single_sided_line(self):
      ctx.add(SINGLE_SIDED_LINE_MESSAGE)
    ctx.done()
    return self


class CreateJournalEntryLineSchema(_SingleSidedLine):
  account_number: AccountNumber
  debit_amount: NonNegativeAmount = 0
  credit_amount: NonNegativeAmount = 0
  line_description: ZString = OMIT
  currency: ZString = OMIT
  amount_in_currency: ZNumber = OMIT
  exchange_rate: Annotated[ZNumber, gt(0)] = OMIT
  tax_code: ZString = OMIT
  # SIE dimension map {sie_dim_no: object_code}; wins per key over the cost_center/project aliases.
  dimensions: DimensionsBagSchema = OMIT
  # Deprecated aliases for dimensions['1'] / dimensions['6'], with the bag's value rule.
  cost_center: Annotated[
    ZString,
    trim(),
    max_len(40, "Kostnadsställe får vara högst 40 tecken"),
    regex(r'^[^"{}]*$', 'Kostnadsställe får inte innehålla ", { eller }'),
  ] = OMIT
  project: Annotated[ZString, trim(), max_len(40, "Projekt får vara högst 40 tecken"), regex(r'^[^"{}]*$', 'Projekt får inte innehålla ", { eller }')] = OMIT


class BankBookingContextSchema(ZodModel):
  transaction_id: Uuid
  cash_account_id: Uuid | None
  target_cash_account_id: Uuid = OMIT
  settlement_account: AccountNumber
  date: IsoDate
  amount: ZNumber
  currency: Annotated[ZString, regex(r"^[A-Z]{3}$")]


class _JournalEntryFields(ZodModel):
  fiscal_period_id: Uuid
  entry_date: IsoDate
  description: Annotated[ZString, min_len(1, "Description is required")]


class _JournalEntryTail(ZodModel):
  source_id: ZString = OMIT
  bank_booking_context: list[BankBookingContextSchema] = OMIT
  voucher_series: Annotated[ZString, _VOUCHER_SERIES] = OMIT
  notes: Annotated[ZString, max_len(2000)] = OMIT
  lines: Annotated[list[CreateJournalEntryLineSchema], min_len(2, "At least two lines are required for double-entry")]


class CreateJournalEntrySchema(_JournalEntryTail, _JournalEntryFields):
  source_type: JournalEntrySourceTypeSchema = "manual"


# source_type values a caller may put on a voucher it authors through a generic create door: every type the
# dimension-rule policy enforces, plus 'import' (API), and 'manual' / 'vat_settlement' (dashboard).
API_VOUCHER_SOURCE_TYPES: tuple[str, ...] = (
  *(source_type for source_type, policy in DIMENSION_RULE_POLICY.items() if policy == "enforced"),
  "import",
)
DASHBOARD_VOUCHER_SOURCE_TYPES = ("manual", "vat_settlement")

_API_SOURCE_TYPE_MESSAGE = (
  "source_type kan inte vara en motorägd källtyp här: ingående balans, bokslut, storno, rättelser, "
  + "kreditnotor, periodiseringar, avräkningar och systemverifikat sätts av sina egna flöden och undantas "
  + f"från dimensionsreglerna. Tillåtna värden: {', '.join(API_VOUCHER_SOURCE_TYPES)}."
)


class CreateApiJournalEntrySchema(_JournalEntryTail, _JournalEntryFields):
  """POST /v1/companies/{companyId}/journal-entries (+ batch-create items)."""

  source_type: Annotated[str, one_of(API_VOUCHER_SOURCE_TYPES, _API_SOURCE_TYPE_MESSAGE, "invalid_value")] = "manual"


class CreateDashboardJournalEntrySchema(_JournalEntryTail, _JournalEntryFields):
  """POST /bookkeeping/journal-entries: what the dashboard's own forms send."""

  source_type: Annotated[
    str,
    one_of(
      DASHBOARD_VOUCHER_SOURCE_TYPES,
      'source_type kan bara vara "manual" eller "vat_settlement" här. Övriga källtyper sätts av sina egna flöden.',
      "invalid_value",
    ),
  ] = "manual"


class CorrectJournalEntrySchema(ZodModel):
  description: Annotated[ZString, trim(), min_len(1, "Description cannot be empty")] = OMIT
  lines: Annotated[list[CreateJournalEntryLineSchema], min_len(2, "At least two lines are required for double-entry")]
  # Explicit override of the correction-chain depth guard ("Rätta ändå").
  allow_deep_chain: ZBool = OMIT


# ── Inline rättelse of a posted verifikat (BFL 5 kap 5 § / 9 §) ──────────────────────────────────────────────


class CorrectEntryMetadataSchema(ZodModel):
  """POST /bookkeeping/journal-entries/{id}/correct-metadata."""

  description: Annotated[ZString, trim(), min_len(1, "Beskrivningen kan inte vara tom"), max_len(500)] = OMIT
  entry_date: IsoDate = OMIT

  @model_validator(mode="after")
  def _refine(self) -> "CorrectEntryMetadataSchema":
    ctx = RefineCtx()
    if self.description is None and self.entry_date is None:
      ctx.add("Minst ett fält måste anges")
    ctx.done()
    return self


class InlineRattelseLineSchema(_SingleSidedLine):
  """Replacement line for an inline strike: SEK only, no tax_code or currency conversion."""

  account_number: AccountNumber
  debit_amount: NonNegativeAmount = 0
  credit_amount: NonNegativeAmount = 0
  line_description: Annotated[ZString, max_len(500)] = OMIT
  dimensions: DimensionsBagSchema = OMIT


class StrikeLinesSchema(ZodModel):
  """POST /bookkeeping/journal-entries/{id}/strike-lines."""

  strike_line_ids: Annotated[list[Uuid], max_len(200)] = []
  lines: Annotated[list[InlineRattelseLineSchema], max_len(100)] = []

  @model_validator(mode="after")
  def _refine(self) -> "StrikeLinesSchema":
    ctx = RefineCtx()
    if not self.strike_line_ids and not self.lines:
      ctx.add("Rättelsen måste stryka eller lägga till minst en rad")
    ctx.done()
    return self


# ── Dimension registry (kostnadsställe/projekt) ──────────────────────────────────────────────────────────────

# Object code for user-created dimension values: strict Fortnox format.
type _DimensionValueCode = Annotated[
  ZString, regex(r"^[A-Za-z0-9ÅÄÖåäö_+\-]{1,20}$", "Koden får bara innehålla bokstäver (A-Ö), siffror, _, + och - (max 20 tecken)")
]
_AT_LEAST_ONE_FIELD = "Minst ett fält måste anges"


class UpdateDimensionSchema(ZodModel):
  """PATCH /dimensions/{id}: name is rejected route-side for is_system dims."""

  name: Annotated[ZString, min_len(1), max_len(80)] = OMIT
  is_active: ZBool = OMIT
  sort_order: Annotated[ZInt, gte(0)] = OMIT

  @model_validator(mode="after")
  def _refine(self) -> "UpdateDimensionSchema":
    ctx = RefineCtx()
    if not has_any_value(self):
      ctx.add(_AT_LEAST_ONE_FIELD)
    ctx.done()
    return self


class CreateDimensionValueSchema(ZodModel):
  """POST /dimensions/{id}/values: code is immutable after creation."""

  code: _DimensionValueCode
  name: Annotated[ZString, min_len(1), max_len(120)]
  is_active: ZBool = OMIT
  start_date: IsoDate | None = None
  end_date: IsoDate | None = None

  @model_validator(mode="after")
  def _refine(self) -> "CreateDimensionValueSchema":
    ctx = RefineCtx()
    if self.start_date and self.end_date and self.end_date < self.start_date:
      ctx.add("Slutdatum får inte vara före startdatum", ["end_date"])
    ctx.done()
    return self


class CreateDimensionSchema(ZodModel):
  """POST /dimensions: a custom dimension (sie_dim_no omitted -> the next free number >= 20)."""

  name: Annotated[ZString, trim(), min_len(1), max_len(60)]
  sie_dim_no: Annotated[ZCoerceInt, gte(1), lte(9999)] = OMIT
  resets_annually: ZBool = OMIT
  parent_sie_dim_no: Annotated[ZCoerceInt, gte(1), lte(9999)] | None = None


type AccountDimensionRuleTypeSchema = Literal["required", "default", "fixed"]


class ListDimensionRulesQuerySchema(ZodModel):
  account_number: AccountNumber = OMIT


class CreateAccountDimensionRuleSchema(ZodModel):
  account_number: AccountNumber
  dimension_id: Uuid
  rule_type: AccountDimensionRuleTypeSchema
  value_id: Uuid = OMIT
  is_active: ZBool = OMIT

  @model_validator(mode="after")
  def _refine(self) -> "CreateAccountDimensionRuleSchema":
    ctx = RefineCtx()
    rule_type: DimensionRuleType = self.rule_type
    problem = rule_value_problem(rule_type, bool(self.value_id))
    if problem:
      ctx.add(problem, ["value_id"])
    ctx.done()
    return self


class UpdateAccountDimensionRuleSchema(ZodModel):
  rule_type: AccountDimensionRuleTypeSchema = OMIT
  value_id: Uuid | None = None
  is_active: ZBool = OMIT


class RetagLineDimensionsSchema(ZodModel):
  # {} passes (no entries to validate) = untag.
  dimensions: DimensionsBagSchema
  reason: Annotated[ZString, min_len(3), max_len(500)]


class UpdateDimensionValueSchema(ZodModel):
  """PATCH /dimensions/{id}/values/{valueId}: no `code` field by design."""

  name: Annotated[ZString, min_len(1), max_len(120)] = OMIT
  is_active: ZBool = OMIT
  start_date: IsoDate | None = None
  end_date: IsoDate | None = None

  @model_validator(mode="after")
  def _refine(self) -> "UpdateDimensionValueSchema":
    ctx = RefineCtx()
    if not has_any_value(self):
      ctx.add(_AT_LEAST_ONE_FIELD)
    ctx.done()
    return self


class RecordateJournalEntrySchema(ZodModel):
  """Move a posted verifikation to a different date without changing its lines."""

  new_entry_date: IsoDate
  allow_deep_chain: ZBool = OMIT
