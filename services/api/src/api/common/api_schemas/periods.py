"""Fiscal period, deadline, VAT filing, account, reconciliation, report, pagination, event, pending operation,
audit trail, voucher gap, opening balance and register import schemas of lib/api/schemas.ts."""

import datetime as dt
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, Field, TypeAdapter, model_validator

from api.audit.schemas import AuditTrailQuery as AuditTrailQuerySchema
from api.common.api_schemas._shared import (
  SINGLE_SIDED_LINE_MESSAGE,
  AccountNumber,
  IsoDate,
  NonNegativeAmount,
  SaneIsoDate,
  TimeString,
  Uuid,
  VatRatePercent,
  is_single_sided_line,
  one_of,
)
from api.common.api_schemas.enums import (
  AccountTypeSchema,
  CustomerTypeSchema,
  DeadlinePrioritySchema,
  DeadlineSourceSchema,
  DeadlineTypeSchema,
  NormalBalanceSchema,
  SupplierTypeSchema,
  TaxDeadlineTypeSchema,
)
from api.common.api_schemas.invoices import ArticleTypeSchema
from api.common.api_schemas.journal import InlineRattelseLineSchema
from api.common.api_schemas.parties import _country_code
from api.common.zod import OMIT, RefineCtx, ZBool, ZCoerceInt, ZInt, ZNumber, ZodModel, ZString, gt, gte, lte, max_len, min_len, refine, regex, transform, trim
from api.vat.service import COUNTRY_CONSISTENCY_MESSAGES, AccountVatBox, AccountVatTreatment, check_country_consistency

__all__ = ["AuditTrailQuerySchema"]

_VOUCHER_SERIES = regex(r"^[A-Z]$", "Verifikationsserie måste vara en bokstav A-Z")


def _none() -> None:
  return None


# ── Fiscal periods and deadlines ─────────────────────────────────────────────────────────────────────────────


class CreateFiscalPeriodSchema(ZodModel):
  name: Annotated[ZString, min_len(1, "Period name is required")]
  period_start: IsoDate
  period_end: IsoDate

  @model_validator(mode="after")
  def _refine(self) -> "CreateFiscalPeriodSchema":
    ctx = RefineCtx()
    if not self.period_start < self.period_end:
      ctx.add("Period start must be before period end", ["period_end"])
    ctx.done()
    return self


class CreateDeadlineSchema(ZodModel):
  title: Annotated[ZString, min_len(1, "Title is required")]
  due_date: IsoDate
  due_time: TimeString | None = None
  deadline_type: DeadlineTypeSchema
  priority: DeadlinePrioritySchema | None = None
  customer_id: Uuid | None = None
  notes: ZString | None = None
  tax_deadline_type: TaxDeadlineTypeSchema | None = None
  tax_period: ZString | None = None
  source: DeadlineSourceSchema = OMIT
  linked_report_type: ZString | None = None
  linked_report_period: dict[ZString, Any] | None = None


# ── VAT filing record (issues #2746, #2786) ──────────────────────────────────────────────────────────────────


class _VatFilingPeriod(ZodModel):
  # The momsperiod length; yearly is helårsmoms, one period per räkenskapsår.
  period_type: Literal["monthly", "quarterly", "yearly"]
  # Calendar year of the period; for yearly, the year the räkenskapsår ends.
  year: Annotated[ZCoerceInt, gte(2000), lte(2100)]
  period: Annotated[ZCoerceInt, gte(1), lte(12)]

  @model_validator(mode="after")
  def _refine_period(self) -> Any:
    ctx = RefineCtx()
    if self.period_type == "quarterly" and self.period > 4:
      ctx.add("For quarterly period_type, period must be 1-4.", ["period"])
    if self.period_type == "yearly" and self.period != 1:
      ctx.add("For yearly period_type, period must be 1.", ["period"])
    ctx.done()
    return self


class VatFilingPeriodSchema(_VatFilingPeriod):
  pass


class MarkVatFilingSchema(_VatFilingPeriod):
  # Swedish calendar date the declaration was filed.
  filed_on: SaneIsoDate
  # Skatteverket's reference (kvittensnummer); omit to keep a stored one, null to clear it.
  reference: Annotated[ZString, trim(), max_len(200)] | None = None


# ── Accounts ─────────────────────────────────────────────────────────────────────────────────────────────────

# Per-account default VAT rate as a decimal fraction (the DB CHECK on chart_of_accounts.default_vat_rate).
type _DefaultVatRate = Annotated[float, one_of((0, 0.06, 0.12, 0.25))] | None
type AccountVatTreatmentSchema = AccountVatTreatment
type AccountVatBoxSchema = AccountVatBox


class CreateAccountSchema(ZodModel):
  account_number: AccountNumber
  account_name: Annotated[ZString, min_len(1, "Account name is required")]
  account_type: AccountTypeSchema
  normal_balance: NormalBalanceSchema
  plan_type: Literal["k1", "full_bas"] = OMIT
  description: ZString | None = None
  default_vat_code: ZString | None = None
  default_vat_rate: _DefaultVatRate = None
  default_vat_treatment: AccountVatTreatmentSchema | None = None
  vat_box: AccountVatBoxSchema | None = None
  sru_code: ZString | None = None


class UpdateAccountSchema(ZodModel):
  account_name: Annotated[ZString, min_len(1)] = OMIT
  is_active: ZBool = OMIT
  description: ZString | None = None
  default_vat_code: ZString | None = None
  default_vat_rate: _DefaultVatRate = None
  default_vat_treatment: AccountVatTreatmentSchema | None = None
  vat_box: AccountVatBoxSchema | None = None
  sru_code: ZString | None = None


class PruneAccountsSchema(ZodModel):
  """A looser account-number shape on purpose: imported sub-accounts ('19301') are what the prune flow removes."""

  dry_run: ZBool
  account_numbers: Annotated[list[Annotated[ZString, min_len(1), max_len(10)]], max_len(2000)] = OMIT

  @model_validator(mode="after")
  def _refine(self) -> "PruneAccountsSchema":
    ctx = RefineCtx()
    if not (self.dry_run or len(self.account_numbers or []) > 0):
      ctx.add("account_numbers is required when dry_run is false", ["account_numbers"])
    ctx.done()
    return self


# ── Bank reconciliation ──────────────────────────────────────────────────────────────────────────────────────


class _BankLinkAllocation(ZodModel):
  journal_entry_id: Uuid
  amount: ZNumber


class BankLinkSchema(ZodModel):
  transaction_id: Uuid
  # One verifikat, or several settled by this one transaction (1:N, #1553).
  journal_entry_id: Uuid = OMIT
  allocations: Annotated[list[_BankLinkAllocation], min_len(2), max_len(50)] = OMIT
  account_number: AccountNumber = OMIT

  @model_validator(mode="after")
  def _refine(self) -> "BankLinkSchema":
    ctx = RefineCtx()
    ok = (self.allocations is None) if self.journal_entry_id else (self.allocations is not None)
    if not ok:
      ctx.add("Ange journal_entry_id eller allocations, inte båda.", ["journal_entry_id"])
    ctx.done()
    return self


class MarkOpeningBalanceSchema(ZodModel):
  journal_entry_id: Uuid


class _SelectedMatch(ZodModel):
  transaction_id: Uuid
  journal_entry_id: Uuid


class RunReconciliationSchema(ZodModel):
  date_from: IsoDate = OMIT
  date_to: IsoDate = OMIT
  all_accounts: ZBool = OMIT
  account_number: AccountNumber = OMIT
  dry_run: ZBool = OMIT
  selected_matches: Annotated[list[_SelectedMatch], max_len(500)] = OMIT
  confidence_threshold: Annotated[ZNumber, gte(0), lte(1)] = OMIT


class ConfirmJeSuggestionsSchema(ZodModel):
  transaction_ids: Annotated[list[Uuid], min_len(1), max_len(500)]
  action: Literal["confirm", "reject"]


# ── Report queries ───────────────────────────────────────────────────────────────────────────────────────────


class VatDeclarationQuerySchema(ZodModel):
  periodType: Literal["monthly", "quarterly", "yearly"]
  year: Annotated[ZCoerceInt, gte(2000), lte(2100)]
  period: Annotated[ZCoerceInt, gte(1), lte(12)]


_ACCOUNT_LIST = TypeAdapter(Annotated[list[AccountNumber], min_len(1), max_len(50)])


def _account_list(value: str) -> list[str]:
  from api.common.zod import _JS_WS

  return _ACCOUNT_LIST.validate_python([part for part in (a.strip(_JS_WS) for a in value.split(",")) if part])


def _not_future(day: str) -> bool:
  # Compared in Europe/Stockholm, as the TS's toLocaleDateString('sv-SE', { timeZone }).
  return day <= dt.datetime.now(ZoneInfo("Europe/Stockholm")).date().isoformat()


class AccountBalancesQuerySchema(ZodModel):
  accounts: Annotated[ZString, AfterValidator(_account_list)]
  # A saldo "as of tomorrow" would mislead about the pre-entry state of the ledger.
  as_of: Annotated[IsoDate, refine(_not_future, "as_of cannot be in the future")]


class ValidateVatNumberSchema(ZodModel):
  vat_number: Annotated[ZString, min_len(4, "VAT number must be at least 4 characters")]
  customer_id: Uuid = OMIT


# ── Pagination, events, pending operations ───────────────────────────────────────────────────────────────────


class PaginationQuerySchema(ZodModel):
  limit: Annotated[ZCoerceInt, gte(1), lte(100)] = 50
  offset: Annotated[ZCoerceInt, gte(0)] = 0


def _split_types(value: str) -> list[str]:
  from api.common.zod import _JS_WS

  return [part for part in (t.strip(_JS_WS) for t in value.split(",")) if part]


class EventsQuerySchema(ZodModel):
  after: Annotated[ZCoerceInt, gte(0)] = OMIT
  types: Annotated[ZString, transform(_split_types)] = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(100)] = 50


class PendingOperationsQuerySchema(ZodModel):
  status: Literal["pending", "committed", "rejected", "failed_partial"] = "pending"
  limit: Annotated[ZCoerceInt, gte(1), lte(100)] = 50
  offset: Annotated[ZCoerceInt, gte(0)] = 0
  order: Literal["asc", "desc"] = "desc"


class PendingOperationsBulkSchema(ZodModel):
  ids: Annotated[list[Uuid], min_len(1), max_len(100)]


class PendingOperationsBulkRejectSchema(ZodModel):
  ids: Annotated[list[Uuid], min_len(1), max_len(100)]
  rejection_category: Literal["wrong_category", "wrong_amount", "duplicate", "wrong_period", "other"] = OMIT
  rejection_reason: Annotated[ZString, max_len(2000)] = OMIT


# ── Reports with a period ────────────────────────────────────────────────────────────────────────────────────


class BehandlingshistorikQuerySchema(ZodModel):
  """GET /reports/behandlingshistorik (BFL 5 kap. 11 §)."""

  period_id: Annotated[ZString, min_len(1)]
  from_date: IsoDate = OMIT
  to_date: IsoDate = OMIT
  category: Literal["verifikation", "kontoplan", "installningar", "period", "import", "atkomst", "ovrigt"] = OMIT
  format: Literal["json", "csv", "xlsx", "pdf"] = "json"


class VacationLiabilityQuerySchema(ZodModel):
  """Semesterskuld: as of a fiscal period's end (period_id) or Dec 31 of `year`."""

  period_id: Uuid = OMIT
  year: Annotated[ZCoerceInt, gte(2000), lte(2100)] = OMIT
  format: Literal["json", "xlsx", "pdf"] = "json"


# ── Voucher gaps ─────────────────────────────────────────────────────────────────────────────────────────────


class VoucherGapQuerySchema(ZodModel):
  fiscal_period_id: Uuid
  voucher_series: Annotated[ZString, _VOUCHER_SERIES] = OMIT


class SaveGapExplanationSchema(ZodModel):
  fiscal_period_id: Uuid
  voucher_series: ZString = "A"
  gap_start: Annotated[ZInt, gt(0)]
  gap_end: Annotated[ZInt, gt(0)]
  explanation: Annotated[ZString, min_len(1), max_len(500)]


# ── Opening balance import ───────────────────────────────────────────────────────────────────────────────────


class _OpeningBalanceLine(ZodModel):
  account_number: AccountNumber
  debit_amount: NonNegativeAmount
  credit_amount: NonNegativeAmount

  @model_validator(mode="after")
  def _single_side(self) -> "_OpeningBalanceLine":
    ctx = RefineCtx()
    if not is_single_sided_line(self):
      ctx.add(SINGLE_SIDED_LINE_MESSAGE)
    ctx.done()
    return self


class OpeningBalanceExecuteSchema(ZodModel):
  fiscal_period_id: Uuid
  lines: Annotated[list[_OpeningBalanceLine], min_len(2, "At least two lines are required for double-entry")]


class OpeningBalanceCorrectSchema(OpeningBalanceExecuteSchema):
  # Also apply the per-account delta to subsequent years' linked IB verifikat.
  cascade: ZBool = OMIT


class OpeningBalanceCorrectInlineSchema(ZodModel):
  """Inline (no-storno) IB correction, BFL 5 kap 5 § track 2."""

  fiscal_period_id: Uuid
  strike_line_ids: Annotated[list[Uuid], max_len(200)] = []
  new_lines: Annotated[list[InlineRattelseLineSchema], max_len(100)] = []
  cascade: ZBool = OMIT

  @model_validator(mode="after")
  def _refine(self) -> "OpeningBalanceCorrectInlineSchema":
    ctx = RefineCtx()
    if not self.strike_line_ids and not self.new_lines:
      ctx.add("Rättelsen måste stryka eller lägga till minst en rad")
    ctx.done()
    return self


class OpeningBalanceSplitQuerySchema(ZodModel):
  fiscal_period_id: Uuid


class OpeningBalanceSplitApplySchema(ZodModel):
  fiscal_period_id: Uuid
  expected_fingerprint: Annotated[ZString, min_len(1), max_len(64)] = OMIT


# ── Register imports (customers, suppliers, articles) ────────────────────────────────────────────────────────

type _CountryCode = Annotated[ZString, AfterValidator(_country_code)]
type _PaymentTerms = Annotated[ZInt, gte(0), lte(365)]


class ImportedCustomerRowSchema(ZodModel):
  row_index: ZInt
  name: Annotated[ZString, min_len(1)]
  customer_type: CustomerTypeSchema
  customer_number: Annotated[ZString, trim(), max_len(32)] | None = Field(default_factory=_none)
  org_number: ZString | None
  email: ZString | None
  phone: ZString | None
  address_line1: ZString | None
  address_line2: ZString | None
  postal_code: ZString | None
  city: ZString | None
  country: _CountryCode
  vat_number: ZString | None
  default_payment_terms: _PaymentTerms
  notes: ZString | None
  confirmed_duplicate_of: Uuid | None = Field(default_factory=_none)

  @model_validator(mode="after")
  def _refine(self) -> "ImportedCustomerRowSchema":
    # Repeated from the preview so a hand-built request cannot import an EU business with country SE (#2025).
    ctx = RefineCtx()
    issue = check_country_consistency(party_type=self.customer_type, country=self.country, vat_number=self.vat_number)
    if issue:
      ctx.add(COUNTRY_CONSISTENCY_MESSAGES[issue]["en"], ["country"])
    ctx.done()
    return self


class CustomerImportExecuteSchema(ZodModel):
  rows: Annotated[list[ImportedCustomerRowSchema], min_len(1, "At least one row is required")]
  update_duplicates: ZBool


class ImportedSupplierRowSchema(ZodModel):
  row_index: ZInt
  name: Annotated[ZString, min_len(1)]
  supplier_type: SupplierTypeSchema
  org_number: ZString | None
  email: ZString | None
  phone: ZString | None
  address_line1: ZString | None
  address_line2: ZString | None
  postal_code: ZString | None
  city: ZString | None
  country: _CountryCode
  vat_number: ZString | None
  bankgiro: ZString | None
  plusgiro: ZString | None
  bank_account: ZString | None
  iban: ZString | None
  bic: ZString | None
  default_payment_terms: _PaymentTerms
  default_currency: ZString
  notes: ZString | None
  confirmed_duplicate_of: Uuid | None = Field(default_factory=_none)


class SupplierImportExecuteSchema(ZodModel):
  rows: Annotated[list[ImportedSupplierRowSchema], min_len(1, "At least one row is required")]
  update_duplicates: ZBool


class ImportedArticleRowSchema(ZodModel):
  row_index: ZInt
  name: Annotated[ZString, min_len(1)]
  name_en: ZString | None
  article_number: ZString | None
  type: ArticleTypeSchema
  unit: ZString
  price_excl_vat: NonNegativeAmount
  # ISO 4217 shape only; the execute route validates against the currencies table.
  currency: Annotated[ZString, regex(r"^[A-Z]{3}$")] | None = None
  vat_rate: VatRatePercent
  revenue_account: ZString | None
  cost_price: NonNegativeAmount | None
  ean: ZString | None
  housework_type: ZString | None
  notes: ZString | None


class ArticleImportExecuteSchema(ZodModel):
  rows: Annotated[list[ImportedArticleRowSchema], min_len(1, "At least one row is required")]
  update_duplicates: ZBool


type _ColumnIndex = Annotated[ZInt, gte(0)] | None


class ArticleColumnOverridesSchema(ZodModel):
  """The optional column-mapping override posted to the parse route (mirrors DetectedArticleColumns)."""

  name_col: Annotated[ZInt, gte(0)]
  article_number_col: _ColumnIndex
  name_en_col: _ColumnIndex
  type_col: _ColumnIndex
  unit_col: _ColumnIndex
  price_col: _ColumnIndex
  currency_col: _ColumnIndex = Field(default_factory=_none)
  vat_rate_col: _ColumnIndex
  revenue_account_col: _ColumnIndex
  cost_price_col: _ColumnIndex
  ean_col: _ColumnIndex
  housework_type_col: _ColumnIndex
  notes_col: _ColumnIndex
  confidence: ZNumber
