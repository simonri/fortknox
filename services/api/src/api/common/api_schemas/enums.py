"""Enum schemas of lib/api/schemas.ts (matching types/index.ts), with the small objects declared among them."""

from typing import Annotated, Literal

from api.common.api_schemas._shared import IsoDate, SaneIsoDate, Uuid, has_any_value
from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.shared_types import Currency, InvoiceQrMode
from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZMoney, ZodModel, ZString, gt, gte, min_len, regex, zod_refine
from api.companies.service import EntityType

# z.enum(ENTITY_TYPES) (company/entity-type.ts, a tenancy stub until tenancy is ported).
type EntityTypeSchema = EntityType

type AccountingFrameworkSchema = Literal["k2", "k3"]


type _ComponentDate = Annotated[ZString, regex(ISO_DATE_RE)]


class K3ComponentSchema(ZodModel):
  """Single K3 component (BFNAR 2012:1 ch.17.4, komponentavskrivning)."""

  # An existing component (update); omit to register a new one.
  component_id: Uuid = OMIT
  name: Annotated[ZString, min_len(1, "Komponentens namn krävs.")]
  cost: Annotated[ZMoney, gt(0, "Anskaffningsvärdet måste vara större än 0.")]
  # Months; None for a component that is not depreciated (mark, K3 17.13).
  useful_life_months: Annotated[ZInt, gt(0, "Nyttjandeperioden måste vara ett positivt heltal månader.")] | None
  salvage_value: Annotated[ZMoney, gte(0)] = OMIT
  # yyyy-MM-dd; defaults to the asset acquisition date.
  acquisition_date: _ComponentDate | None = None
  # yyyy-MM-dd the component can be used (K3 17.18); defaults to its acquisition date.
  depreciation_start_date: _ComponentDate | None = None
  # Accumulated depreciation before the component entered Fortknox, SEK; never posted.
  opening_accumulated_depreciation: Annotated[ZMoney, gte(0)] = OMIT
  # yyyy-MM-dd the opening amount is stated per.
  opening_depreciation_date: _ComponentDate | None = None


type CustomerTypeSchema = Literal["individual", "swedish_business", "eu_business", "non_eu_business"]
type SupplierTypeSchema = Literal["swedish_business", "eu_business", "non_eu_business"]
type InvoiceDocumentTypeSchema = Literal["invoice", "proforma", "delivery_note", "quote"]
type VatTreatmentSchema = Literal["standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt"]
type AccountingMethodSchema = Literal["accrual", "cash"]
# z.enum(CURRENCIES) (types/index.ts: api.common.shared_types).
type CurrencySchema = Currency

type TransactionCategorySchema = Literal[
  "income_services",
  "income_products",
  "income_other",
  "expense_equipment",
  "expense_software",
  "expense_travel",
  "expense_office",
  "expense_marketing",
  "expense_professional_services",
  "expense_education",
  "expense_representation",
  "expense_consumables",
  "expense_vehicle",
  "expense_telecom",
  "expense_bank_fees",
  "expense_card_fees",
  "expense_currency_exchange",
  "expense_other",
  "private",
  "uncategorized",
]

JOURNAL_ENTRY_SOURCE_TYPES = (
  "manual",
  "bank_transaction",
  "invoice_created",
  "invoice_paid",
  "invoice_cash_payment",
  "credit_note",
  "salary_payment",
  "opening_balance",
  "year_end",
  "storno",
  "correction",
  "import",
  "system",
  "tax_account",
  "inbox_item",
  "supplier_invoice_registered",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "supplier_invoice_privately_paid",
  "supplier_credit_note",
  "currency_revaluation",
  "reminder_fee",
  "accrual",
  "result_appropriation",
  "rot_rut_payout",
  "vat_settlement",
  "stripe_payout",
  "webshop_order",
  "expense_claim",
  "expense_payout",
  "rot_rut_reclaim",
  "pos_daily_sales",
  "collection_settlement",
  "customer_loss",
  "counterparty_setoff",
  "rot_rut_reclassification",
)
type JournalEntrySourceTypeSchema = Literal[
  "manual",
  "bank_transaction",
  "invoice_created",
  "invoice_paid",
  "invoice_cash_payment",
  "credit_note",
  "salary_payment",
  "opening_balance",
  "year_end",
  "storno",
  "correction",
  "import",
  "system",
  "tax_account",
  "inbox_item",
  "supplier_invoice_registered",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "supplier_invoice_privately_paid",
  "supplier_credit_note",
  "currency_revaluation",
  "reminder_fee",
  "accrual",
  "result_appropriation",
  "rot_rut_payout",
  "vat_settlement",
  "stripe_payout",
  "webshop_order",
  "expense_claim",
  "expense_payout",
  "rot_rut_reclaim",
  "pos_daily_sales",
  "collection_settlement",
  "customer_loss",
  "counterparty_setoff",
  "rot_rut_reclassification",
]


class VoucherSequenceNextQuerySchema(ZodModel):
  """Query params for GET /bookkeeping/voucher-sequences/next."""

  period_id: Uuid = OMIT
  series: Annotated[ZString, regex(r"^[A-Z]$", "Verifikationsserie måste vara en bokstav A-Z")] = OMIT
  source_type: JournalEntrySourceTypeSchema = OMIT
  cash_account_id: Uuid = OMIT
  date: IsoDate = OMIT


# Mirrors chart_of_accounts_account_type_check (untaxed_reserves is the 21xx group, #2514).
type AccountTypeSchema = Literal["asset", "equity", "liability", "untaxed_reserves", "revenue", "expense"]
type NormalBalanceSchema = Literal["debit", "credit"]
type MappingRuleTypeSchema = Literal["mcc_code", "merchant_name", "description_pattern", "amount_threshold", "combined"]
type RiskLevelSchema = Literal["NONE", "LOW", "MEDIUM", "HIGH", "VERY_HIGH"]
type DeadlineTypeSchema = Literal["delivery", "invoicing", "report", "tax", "other"]
type DeadlinePrioritySchema = Literal["critical", "important", "normal"]
type TaxDeadlineTypeSchema = Literal[
  "moms_monthly",
  "moms_quarterly",
  "moms_yearly",
  "f_skatt",
  "arbetsgivardeklaration",
  "skatteinbetalning",
  "inkomstdeklaration_ef",
  "inkomstdeklaration_ab",
  "inkomstdeklaration_ekonomisk_forening",
  "inkomstdeklaration_ideell_forening",
  "arsredovisning",
  "arsredovisning_ekonomisk_forening",
  "arsstamma",
  "foreningsstamma",
  "forenklat_arsbokslut",
  "periodisk_sammanstallning",
  "kvarskatt",
]
type TaxAssessmentDecisionTypeSchema = Literal["final", "reassessment"]

_DUE_BEFORE_DECISION = "Förfallodagen får inte vara tidigare än beslutsdagen"
_AT_LEAST_ONE_FIELD = "Minst ett fält måste anges"


class CreateTaxAssessmentNoticeSchema(ZodModel):
  fiscal_period_id: Uuid
  decision_type: TaxAssessmentDecisionTypeSchema
  decision_date: SaneIsoDate
  payment_due_date: SaneIsoDate

  @zod_refine
  def _refine(self) -> "CreateTaxAssessmentNoticeSchema":
    ctx = RefineCtx()
    if not self.payment_due_date >= self.decision_date:
      ctx.add(_DUE_BEFORE_DECISION, ["payment_due_date"])
    ctx.done()
    return self


class UpdateTaxAssessmentNoticeSchema(ZodModel):
  fiscal_period_id: Uuid = OMIT
  decision_type: TaxAssessmentDecisionTypeSchema = OMIT
  decision_date: SaneIsoDate = OMIT
  payment_due_date: SaneIsoDate = OMIT
  archived: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "UpdateTaxAssessmentNoticeSchema":
    ctx = RefineCtx()
    if not has_any_value(self):
      ctx.add(_AT_LEAST_ONE_FIELD)
    if self.decision_date and self.payment_due_date and self.payment_due_date < self.decision_date:
      ctx.add(_DUE_BEFORE_DECISION, ["payment_due_date"])
    ctx.done()
    return self


class UpdateInitialSetupStateSchema(ZodModel):
  path: Literal["migration", "bank", "fresh"] | None = None
  completed: ZBool = OMIT
  dismissed: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "UpdateInitialSetupStateSchema":
    ctx = RefineCtx()
    if not has_any_value(self):
      ctx.add(_AT_LEAST_ONE_FIELD)
    ctx.done()
    return self


type DeadlineSourceSchema = Literal["system", "user"]
type MomsPeriodSchema = Literal["monthly", "quarterly", "yearly"]
type PsPeriodTypeSchema = Literal["monthly", "quarterly"]
type TaxFilingMethodSchema = Literal["electronic", "paper"]
type DocumentUploadSourceSchema = Literal["camera", "file_upload", "email", "e_invoice", "scan", "api", "system"]
# z.enum(INVOICE_QR_MODES) (types/index.ts: api.common.shared_types).
type InvoiceQrModeSchema = InvoiceQrMode
type QuoteStatusSchema = Literal["open", "accepted", "declined"]
