"""Fiscal period, deadline, VAT filing, account, reconciliation, report, pagination, event, pending operation,
audit trail, voucher gap, opening balance and register import schemas of lib/api/schemas.ts."""

import datetime as dt
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, ConfigDict, Field, TypeAdapter, model_validator

from api.agent.pending_operation_limits import BULK_IDS_MAX, SHARED_ACKNOWLEDGMENT_GROUPS, PersonRejectionCategory, SharedAcknowledgmentGroup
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
  empty_as_undefined,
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
from api.common.api_schemas.parties import INDIVIDUAL_ORG_NUMBER_MESSAGE, _country_code
from api.common.zod import (
  OMIT,
  RefineCtx,
  ZBool,
  ZCoerceInt,
  ZCoerceNumber,
  ZInt,
  ZMoney,
  ZNumber,
  ZodModel,
  ZString,
  gt,
  gte,
  js_trim,
  lte,
  max_len,
  min_len,
  refine,
  regex,
  transform,
  trim,
  zod_refine,
)
from api.customers.personal_number_shape import is_org_number_refused_on_individual
from api.customers.service import normalize_rerouted_personal_number, org_number_holds_personal_number
from api.reconciliation.limits import MAX_BANK_ROW_SPLIT
from api.reports.behandlingshistorik_types import BehandlingshistorikCategory
from api.reports.vat_declaration_checks import VatDeclarationCheckCode
from api.sie.article_import_types import ARTICLE_MATCH_MAX_ROWS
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

  @zod_refine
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
  period_type: Literal["monthly", "quarterly", "yearly"] = Field(description="The momsperiod length; yearly is helårsmoms, one period per räkenskapsår.")
  year: Annotated[ZCoerceInt, gte(2000), lte(2100)] = Field(description="Calendar year of the period; for yearly, the year the räkenskapsår ends.")
  period: Annotated[ZCoerceInt, gte(1), lte(12)] = Field(description="1-12 monthly, 1-4 quarterly, 1 yearly.")

  @zod_refine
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


class VatSettlementPeriodSchema(_VatFilingPeriod):
  """The period of a reviewed momsredovisning on the dashboard voucher door (CreateDashboardJournalEntrySchema)."""

  fiscal_period_id: Uuid = OMIT


class MarkVatFilingSchema(_VatFilingPeriod):
  filed_on: SaneIsoDate = Field(description="Swedish calendar date the declaration was filed (YYYY-MM-DD): after the period ended, not in the future.")
  reference: Annotated[ZString, trim(), max_len(200)] | None = Field(
    None, description="Skatteverket's reference (kvittensnummer). Omit to keep a stored one, null to clear it."
  )


class VatCheckReviewTargetSchema(_VatFilingPeriod):
  """One momsdeklaration finding of one VAT period, the key of a review (lib/vat/check-reviews.ts, crm#1171)."""

  # Yearly only, optional: the räkenskapsår the period is, instead of the year it ends in.
  fiscal_period_id: Uuid = OMIT
  # The finding's code, as declaration_checks (gnubok_vat_close_check) reports it.
  check_code: VatDeclarationCheckCode


class MarkVatCheckReviewedSchema(VatCheckReviewTargetSchema):
  # What was checked (max 1000 characters).
  note: Annotated[ZString, trim(), max_len(1000)] = OMIT
  # The finding as seen (a dry run answers it); refused as VAT_CHECK_CHANGED when the figures moved since.
  expected_fingerprint: Annotated[ZString, regex(r"^v[0-9]+:[0-9a-f]{16}$")] = OMIT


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


class _OssAccountCountry(ZodModel):
  account_number: Annotated[ZString, min_len(1), max_len(10)]
  # ISO 3166-1 alpha-2 of another EU country; "EU" on a VAT account shared by every country; null clears.
  country: ZString | None
  # Percent, e.g. 19 or 25.5. Sales accounts only.
  vat_rate: ZNumber | None = None


class SetOssAccountCountriesSchema(ZodModel):
  """Which EU country each OSS account is for (unionsordningen): lib/vat/oss-account-countries.ts decides."""

  accounts: Annotated[list[_OssAccountCountry], min_len(1), max_len(200)]


class PruneAccountsSchema(ZodModel):
  """A looser account-number shape on purpose: imported sub-accounts ('19301') are what the prune flow removes."""

  dry_run: ZBool
  account_numbers: Annotated[list[Annotated[ZString, min_len(1), max_len(10)]], max_len(2000)] = OMIT

  @zod_refine
  def _refine(self) -> "PruneAccountsSchema":
    ctx = RefineCtx()
    if not (self.dry_run or len(self.account_numbers or []) > 0):
      ctx.add("account_numbers is required when dry_run is false", ["account_numbers"])
    ctx.done()
    return self


# ── Bank reconciliation ──────────────────────────────────────────────────────────────────────────────────────


class _BankLinkAllocation(ZodModel):
  journal_entry_id: Uuid
  amount: ZMoney


class BankLinkSchema(ZodModel):
  transaction_id: Uuid
  # One verifikat, or several settled by this one transaction (1:N, #1553).
  journal_entry_id: Uuid = OMIT
  allocations: Annotated[list[_BankLinkAllocation], min_len(2), max_len(MAX_BANK_ROW_SPLIT)] = OMIT
  account_number: AccountNumber = OMIT

  @zod_refine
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
  return _ACCOUNT_LIST.validate_python([part for part in (js_trim(a) for a in value.split(",")) if part])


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
  return [part for part in (js_trim(t) for t in value.split(",")) if part]


class EventsQuerySchema(ZodModel):
  after: Annotated[ZCoerceInt, gte(0)] = OMIT
  types: Annotated[ZString, transform(_split_types)] = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(100)] = 50


class PendingOperationsQuerySchema(ZodModel):
  status: Literal["pending", "committed", "rejected", "failed_partial", "unknown"] = "pending"
  limit: Annotated[ZCoerceInt, gte(1), lte(100)] = 50
  offset: Annotated[ZCoerceInt, gte(0)] = 0
  order: Literal["asc", "desc"] = "desc"


class PendingOperationsBulkSchema(ZodModel):
  ids: Annotated[list[Uuid], min_len(1), max_len(BULK_IDS_MAX)]
  # The routine high-risk groups the person acknowledged in the bulk dialog (lib/pending-operations/shared-acknowledgment.ts).
  acknowledged_groups: Annotated[list[SharedAcknowledgmentGroup], max_len(len(SHARED_ACKNOWLEDGMENT_GROUPS))] = OMIT


class PendingOperationsBulkRejectSchema(ZodModel):
  """The same id list plus the person's category (required) and an optional reason, applied to every row."""

  ids: Annotated[list[Uuid], min_len(1), max_len(BULK_IDS_MAX)]
  rejection_category: PersonRejectionCategory
  rejection_reason: Annotated[ZString, max_len(2000)] = OMIT


# ── Reports with a period ────────────────────────────────────────────────────────────────────────────────────


class BehandlingshistorikQuerySchema(ZodModel):
  """GET /reports/behandlingshistorik (BFL 5 kap. 11 §)."""

  period_id: Annotated[ZString, min_len(1)]
  from_date: IsoDate = OMIT
  to_date: IsoDate = OMIT
  # The report's own list, so a new category (beslut) cannot drift out of the filter the way arkiv did.
  category: BehandlingshistorikCategory = OMIT
  format: Literal["json", "csv", "xlsx", "pdf"] = "json"


def _pfond_fonder(value: str) -> list[dict[str, float]]:
  from api.common.js_json import js_to_number

  fonder = []
  for pair in value.split(","):
    year, balance = pair.split(":")
    fonder.append({"cohort_year": js_to_number(year), "balance": js_to_number(balance)})
  return fonder


# Earlier years' EF periodiseringsfonder as "år:belopp" pairs separated by commas ("2019:50000,2021:30000").
type _EfPfondFonderParam = Annotated[
  ZString,
  regex(r"^\d{4}:\d+(\.\d{1,2})?(,\d{4}:\d+(\.\d{1,2})?)*$", "Ange periodiseringsfonderna som år:belopp, till exempel 2019:50000,2021:30000"),
  transform(_pfond_fonder),
  refine(lambda fonder: len(fonder) <= 10, "Högst 10 periodiseringsfonder"),
  refine(lambda fonder: len({fond["cohort_year"] for fond in fonder}) == len(fonder), "Varje avsättningsår får bara finnas en gång"),
]
# An absent or empty field means "not entered" (coercing '' would read it as 0).
type _EfAmount = Annotated[ZCoerceNumber, empty_as_undefined()]
type _EfNonNegativeAmount = Annotated[Annotated[ZCoerceNumber, gte(0)], empty_as_undefined()]


class EfDeclarationPreviewQuerySchema(ZodModel):
  """GET /bookkeeping/fiscal-periods/{id}/ef-declaration: the year-end wizard's NE-bilaga inputs."""

  category: Literal["full", "pensioner", "passive"] = OMIT
  kapitalunderlag: _EfAmount = OMIT
  sparatFordelningsbelopp: _EfNonNegativeAmount = OMIT
  expansionsfondKapitalunderlag: _EfAmount = OMIT
  priorYearSchablonavdrag: _EfNonNegativeAmount = OMIT
  priorYearActualCharged: _EfNonNegativeAmount = OMIT
  pfondDesiredAmount: _EfNonNegativeAmount = OMIT
  pfondExistingFonder: Annotated[_EfPfondFonderParam, empty_as_undefined()] = OMIT
  expansionsfondExistingBalance: _EfNonNegativeAmount = OMIT
  expansionsfondDesiredChange: _EfAmount = OMIT


class VacationLiabilityQuerySchema(ZodModel):
  """Semesterskuld: as of a fiscal period's end (period_id) or Dec 31 of `year`."""

  period_id: Uuid = OMIT
  year: Annotated[ZCoerceInt, gte(2000), lte(2100)] = OMIT
  # A date of its own (a month end) instead of the period's end or Dec 31.
  as_of: IsoDate = OMIT
  format: Literal["json", "xlsx", "pdf"] = "json"


type _PreviewToken = Annotated[ZString, regex(r"^pv1\.[A-Za-z0-9_-]{43}$", "Ogiltig förhandsgranskning")]


class VacationLiabilityReconcileSchema(ZodModel):
  """POST /salary/vacation-liability/reconcile: stäm av semesterlöneskuld per datum."""

  model_config = ConfigDict(extra="forbid")

  as_of: SaneIsoDate
  dry_run: ZBool = OMIT
  preview_token: _PreviewToken = OMIT


class VacationLiabilityMethodSchema(ZodModel):
  """POST /salary/vacation-liability/method: how the semesterlöneskuld is booked."""

  model_config = ConfigDict(extra="forbid")

  method: Literal["accrual", "remeasure"]
  dry_run: ZBool = OMIT
  preview_token: _PreviewToken = OMIT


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

  @zod_refine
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


# Imported here, not at the top: journal imports this module for VatSettlementPeriodSchema (z.lazy), which is defined
# above, so either module can be imported first.
from api.common.api_schemas.journal import InlineRattelseLineSchema


class OpeningBalanceCorrectInlineSchema(ZodModel):
  """Inline (no-storno) IB correction, BFL 5 kap 5 § track 2."""

  fiscal_period_id: Uuid
  strike_line_ids: Annotated[list[Uuid], max_len(200)] = []
  new_lines: Annotated[list[InlineRattelseLineSchema], max_len(100)] = []
  cascade: ZBool = OMIT

  @zod_refine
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
# What a register row states of the type (TypeStated in lib/import/shared/stated-fields.ts).
type _StatedType = Literal["type", "business"] | None


def _false() -> bool:
  return False


class ImportedCustomerRowSchema(ZodModel):
  row_index: ZInt
  name: Annotated[ZString, min_len(1)]
  customer_type: CustomerTypeSchema
  # What the file (or the review step) states of the type and the country: an update writes only that.
  customer_type_stated: _StatedType = Field(default_factory=_none)
  country_stated: ZBool = Field(default_factory=_false)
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
  default_payment_terms: _PaymentTerms | None
  notes: ZString | None
  confirmed_duplicate_of: Uuid | None = Field(default_factory=_none)

  @zod_refine
  def _refine(self) -> "ImportedCustomerRowSchema":
    # Repeated from the preview so a hand-built request cannot import an EU business with country SE (#2025), or an
    # individual with an org number that is not a personnummer.
    ctx = RefineCtx()
    issue = check_country_consistency(party_type=self.customer_type, country=self.country, vat_number=self.vat_number)
    if issue:
      ctx.add(COUNTRY_CONSISTENCY_MESSAGES[issue]["en"], ["country"])
    if is_org_number_refused_on_individual(self.customer_type, self.org_number):
      ctx.add(INDIVIDUAL_ORG_NUMBER_MESSAGE, ["org_number"])
    ctx.done()
    return self

  @model_validator(mode="after")
  def _transform(self) -> "ImportedCustomerRowSchema":
    # An individual's personnummer arrives in the org number column: it moves to personal_number (the route
    # encrypts it) and org_number is left empty. The new key follows the row's own, as {...row, personal_number}.
    personal_number = None
    if org_number_holds_personal_number(self.customer_type, self.org_number):
      personal_number = normalize_rerouted_personal_number(self.org_number)  # type: ignore[arg-type]
      object.__setattr__(self, "org_number", None)
    object.__setattr__(self, "__pydantic_extra__", {"personal_number": personal_number})
    return self


class CustomerImportExecuteSchema(ZodModel):
  rows: Annotated[list[ImportedCustomerRowSchema], min_len(1, "At least one row is required")]
  update_duplicates: ZBool


class ImportedSupplierRowSchema(ZodModel):
  row_index: ZInt
  name: Annotated[ZString, min_len(1)]
  supplier_type: SupplierTypeSchema
  # What the file (or the review step) states of the type, the country and the currency: an update writes only that.
  supplier_type_stated: _StatedType = Field(default_factory=_none)
  country_stated: ZBool = Field(default_factory=_false)
  default_currency_stated: ZBool = Field(default_factory=_false)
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
  default_payment_terms: _PaymentTerms | None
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


class _ArticleMatchRow(ZodModel):
  article_number: ZString | None
  name: ZString


class ArticleImportMatchSchema(ZodModel):
  """POST /import/articles/match: the keys a browser-parsed article file is matched on, in batches."""

  rows: Annotated[list[_ArticleMatchRow], min_len(1, "At least one row is required"), max_len(ARTICLE_MATCH_MAX_ROWS)]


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
