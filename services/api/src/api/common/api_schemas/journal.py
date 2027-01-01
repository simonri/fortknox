"""Journal entry, inline rättelse and dimension registry schemas of lib/api/schemas.ts."""

from typing import Annotated, Any

from pydantic import ConfigDict, Field

from api.bookkeeping.voucher_line_vat_code import VOUCHER_LINE_VAT_RATES, VoucherLineVatKind
from api.bookkeeping.voucher_plausibility import VOUCHER_WARNING_CODES, VoucherWarningCode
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
from api.common.invariants.uuid import is_uuid
from api.common.zod import (
  OMIT,
  UNDEFINED,
  RefineCtx,
  TypeMessage,
  ZBool,
  ZCoerceInt,
  ZInt,
  ZMoney,
  ZodModel,
  ZString,
  gt,
  gte,
  lte,
  max_len,
  min_len,
  refine,
  regex,
  trim,
  zod_refine,
)
from api.dimensions.service import DIMENSION_RULE_POLICY, DimensionRuleType, DimensionsBagSchema, rule_value_problem

_VOUCHER_SERIES = regex(r"^[A-Z]$", "Verifikationsserie måste vara en bokstav A-Z")


class _SingleSidedLine(ZodModel):
  @zod_refine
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
  amount_in_currency: ZMoney = OMIT
  exchange_rate: Annotated[ZMoney, gt(0)] = OMIT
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
  amount: ZMoney
  currency: Annotated[ZString, regex(r"^[A-Z]{3}$")]


class _JournalEntryFields(ZodModel):
  fiscal_period_id: Uuid
  entry_date: IsoDate
  description: Annotated[ZString, min_len(1, "Description is required")]
  # Pydantic keeps a base field's position when a subclass redeclares it, as .extend() keeps the key's.
  source_type: JournalEntrySourceTypeSchema = "manual"


SOURCE_ID_NOT_UUID_MESSAGE = (
  "source_id måste vara ett UUID: id:t på posten i Fortknox som verifikatet bokförs från. "
  + "En referens från ett annat system hör hemma i description eller notes."
)


class _JournalEntryTail(ZodModel):
  # journal_entries.source_id is a uuid column: any hex layout passes (lib/invariants/uuid.ts); '' is stored as null.
  source_id: Annotated[ZString, TypeMessage(SOURCE_ID_NOT_UUID_MESSAGE), refine(lambda v: v == "" or is_uuid(v), SOURCE_ID_NOT_UUID_MESSAGE)] = OMIT
  bank_booking_context: list[BankBookingContextSchema] = OMIT
  voucher_series: Annotated[ZString, _VOUCHER_SERIES] = OMIT
  notes: Annotated[ZString, max_len(2000)] = OMIT
  lines: Annotated[list[CreateJournalEntryLineSchema], min_len(2, "At least two lines are required for double-entry")]


class CreateJournalEntrySchema(_JournalEntryTail, _JournalEntryFields):
  pass


# source_type values a caller may put on a voucher it authors through a generic create door: every type the
# dimension-rule policy enforces (API; 'import' needs the batch identity only the SIE import writes), and 'manual' /
# 'vat_settlement' (dashboard).
API_VOUCHER_SOURCE_TYPES: tuple[str, ...] = tuple(source_type for source_type, policy in DIMENSION_RULE_POLICY.items() if policy == "enforced")
DASHBOARD_VOUCHER_SOURCE_TYPES = ("manual", "vat_settlement")

# The v1 voucher doors' answer to source_type 'import': what to use instead.
API_IMPORT_SOURCE_TYPE_MESSAGE = (
  'source_type "import" kan inte sättas här: importerade verifikat kräver en importbatch, och den skapar bara '
  + "SIE-importen. Importera historik från ett annat system som en SIE4-fil med POST "
  + '/api/v1/companies/{companyId}/imports/sie, eller bokför verifikaten med source_type "manual" (standard).'
)

_API_SOURCE_TYPE_MESSAGE = (
  "source_type kan inte vara en motorägd källtyp här: ingående balans, bokslut, storno, rättelser, "
  + "kreditnotor, periodiseringar, avräkningar och systemverifikat sätts av sina egna flöden och undantas "
  + f"från dimensionsreglerna. Tillåtna värden: {', '.join(API_VOUCHER_SOURCE_TYPES)}."
)


def _vat_code_rate_message(value: Any) -> str:
  if value is UNDEFINED:
    return "rate krävs: 0.25, 0.12 eller 0.06"
  return "rate måste vara ett decimaltal, inte procent: 0.25, 0.12 eller 0.06"


class VoucherLineVatCodeSchema(ZodModel):
  """A konteringsrad's momskod on the voucher API and the MCP tool create_voucher (crm#1096): a reverse-charge
  purchase the server expands into its lines. The rate is a fraction, like every self-assessed rate in the API."""

  kind: VoucherLineVatKind
  rate: Annotated[float, one_of(VOUCHER_LINE_VAT_RATES, _vat_code_rate_message)]


class _ApiJournalEntryLineSchema(CreateJournalEntryLineSchema):
  # Momskod for a reverse-charge purchase on this BAS class 4-6 cost line; omit or null for none.
  vat_code: VoucherLineVatCodeSchema | None = None


def _api_source_type_message(value: Any) -> str:
  return API_IMPORT_SOURCE_TYPE_MESSAGE if value == "import" else _API_SOURCE_TYPE_MESSAGE


class CreateApiJournalEntrySchema(_JournalEntryTail, _JournalEntryFields):
  """POST /v1/companies/{companyId}/journal-entries (+ batch-create items)."""

  lines: Annotated[list[_ApiJournalEntryLineSchema], min_len(2, "At least two lines are required for double-entry")]
  source_type: Annotated[str, one_of(API_VOUCHER_SOURCE_TYPES, _api_source_type_message, "invalid_value")] = "manual"


# The warning codes a person confirmed after a VOUCHER_NEEDS_CONFIRMATION answer; the checks run again on every
# send, so this names what was seen, never a blanket override.
type AcknowledgedWarningsSchema = Annotated[list[VoucherWarningCode], max_len(len(VOUCHER_WARNING_CODES))]


class _NoDocumentRequired(ZodModel):
  model_config = ConfigDict(extra="forbid")

  reason: Annotated[ZString, trim(), max_len(200)] | None = None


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
  acknowledged_warnings: AcknowledgedWarningsSchema = OMIT
  # The VAT period a reviewed momsredovisning settles (accounted#58): declared in periods (z.lazy).
  vat_settlement_period: "VatSettlementPeriodSchema" = OMIT
  # "Inget underlag krävs" chosen in the form: the posted verifikat is marked through setNoDocumentRequired.
  no_document_required: _NoDocumentRequired = OMIT


class CommitJournalEntryDraftSchema(ZodModel):
  """Body of the dashboard's draft commit: only the confirmed warnings."""

  acknowledged_warnings: AcknowledgedWarningsSchema = OMIT


class CorrectJournalEntrySchema(ZodModel):
  description: Annotated[ZString, trim(), min_len(1, "Description cannot be empty")] = OMIT
  lines: Annotated[list[CreateJournalEntryLineSchema], min_len(2, "At least two lines are required for double-entry")]
  # Explicit override of the correction-chain depth guard ("Rätta ändå").
  allow_deep_chain: ZBool = OMIT
  # The original was booked with debit and credit swapped and these lines book it the right way round (crm#1397).
  sides_swapped: ZBool = OMIT


class CorrectJournalEntryAppSchema(CorrectJournalEntrySchema):
  """POST /bookkeeping/journal-entries/{id}/correct: the v1 body plus the corrected entry's date (crm#1368)."""

  entry_date: IsoDate = OMIT
  acknowledged_warnings: AcknowledgedWarningsSchema = OMIT


# ── Inline rättelse of a posted verifikat (BFL 5 kap 5 § / 9 §) ──────────────────────────────────────────────


class CorrectEntryMetadataSchema(ZodModel):
  """POST /bookkeeping/journal-entries/{id}/correct-metadata."""

  description: Annotated[ZString, trim(), min_len(1, "Beskrivningen kan inte vara tom"), max_len(500)] = OMIT
  entry_date: IsoDate = OMIT

  @zod_refine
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

  @zod_refine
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

  @zod_refine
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

  @zod_refine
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


# z.enum(DIMENSION_RULE_TYPES)
type AccountDimensionRuleTypeSchema = DimensionRuleType
_RULE_TYPE = "required: no posting on the account without a value; default: pre-filled when a line has none; fixed: always applied."


class ListDimensionRulesQuerySchema(ZodModel):
  account_number: Annotated[AccountNumber, Field(description="Only the rules of this account.")] = OMIT


class CreateAccountDimensionRuleSchema(ZodModel):
  account_number: AccountNumber
  dimension_id: Annotated[Uuid, Field(description="The dimension row id (dimension_id from the dimension list), not its sie_dim_no.")]
  rule_type: Annotated[AccountDimensionRuleTypeSchema, Field(description=_RULE_TYPE)]
  value_id: Annotated[Uuid, Field(description="default/fixed: the dimension value to apply (dimension_value_id). Omit for required.")] = OMIT
  is_active: Annotated[ZBool, Field(description="false saves the rule paused. Default true.")] = OMIT

  @zod_refine
  def _refine(self) -> "CreateAccountDimensionRuleSchema":
    ctx = RefineCtx()
    rule_type: DimensionRuleType = self.rule_type
    problem = rule_value_problem(rule_type, bool(self.value_id))
    if problem:
      ctx.add(problem, ["value_id"])
    ctx.done()
    return self


class UpdateAccountDimensionRuleSchema(ZodModel):
  rule_type: Annotated[AccountDimensionRuleTypeSchema, Field(description=_RULE_TYPE)] = OMIT
  value_id: Annotated[Uuid | None, Field(description="The value to apply; null clears it (required rules carry none).")] = None
  is_active: Annotated[ZBool, Field(description="false pauses the rule without losing it.")] = OMIT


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

  @zod_refine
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


# z.lazy(() => VatSettlementPeriodSchema): the period shape is declared in periods, which imports this module.
from api.common.api_schemas.periods import VatSettlementPeriodSchema

CreateDashboardJournalEntrySchema.model_rebuild(_types_namespace={"VatSettlementPeriodSchema": VatSettlementPeriodSchema})
