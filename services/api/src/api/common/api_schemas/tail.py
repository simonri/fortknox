"""The schemas appended at the end of lib/api/schemas.ts: dimension tagging, byrå brand, expense claims, körjournal,
bank and skattekonto file import, migration reset, notices, brand signup, sales orders and parties."""

import re
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field

from api.cash_accounts.card_ledger import CASH_OR_CARD_LEDGER_PATTERN
from api.common.api_schemas._shared import (
  SINGLE_SIDED_LINE_MESSAGE,
  AccountNumber,
  InvoicePostingAccount,
  IsoDate,
  SaneIsoDate,
  Uuid,
  is_single_sided_line,
  one_of,
)
from api.common.api_schemas.enums import CurrencySchema
from api.common.zod import (
  OMIT,
  RefineCtx,
  ZBool,
  ZCoerceInt,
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
  trim,
  zod_refine,
)
from api.common.zod import email as email_format
from api.dimensions.service import DimensionsBagSchema
from api.expenses.expense_claim_vat import ExpenseClaimReverseChargeKind
from api.expenses.mileage_counter_accounts import MileageCounterAccount

# ── Dimensions PR6: bulk retro-tagging workbench ─────────────────────────────────────────────────────────────


class DimensionTaggingLinesQuerySchema(ZodModel):
  """GET /dimensions/tagging/lines (the BulkTagWorkbench line browser)."""

  period_id: Uuid = OMIT
  date_from: SaneIsoDate = OMIT
  date_to: SaneIsoDate = OMIT
  account_from: AccountNumber = OMIT
  account_to: AccountNumber = OMIT
  # Free-text ilike filter on journal_entries.description.
  text: Annotated[ZString, trim(), max_len(200)] = OMIT
  only_untagged: Literal["0", "1"] = OMIT
  # '1' includes reversal pairs (annulled entries + their stornos).
  include_annulled: Literal["0", "1"] = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(300)] = 150


class DimensionTaggingApplySchema(ZodModel):
  """POST /dimensions/tagging/apply: one bag applied to every listed line (an empty bag clears)."""

  line_ids: Annotated[list[Uuid], min_len(1), max_len(500)]
  dimensions: DimensionsBagSchema
  reason: Annotated[ZString, trim(), min_len(3), max_len(500)]


class ByraBrandUpdateSchema(ZodModel):
  """PATCH /byra/brand: the byrå-editable app name (WL-17)."""

  appName: Annotated[ZString, trim(), min_len(1), max_len(60)]


# ── Expense claims (utlägg) ──────────────────────────────────────────────────────────────────────────────────


class _ExpenseClaimLine(ZodModel):
  account_number: AccountNumber
  debit_amount: Annotated[ZMoney, gte(0)] = 0
  credit_amount: Annotated[ZMoney, gte(0)] = 0
  line_description: Annotated[ZString, trim(), max_len(300)] | None = None
  dimensions: DimensionsBagSchema = OMIT

  @zod_refine
  def _single_side(self) -> "_ExpenseClaimLine":
    ctx = RefineCtx()
    if not is_single_sided_line(self):
      ctx.add(SINGLE_SIDED_LINE_MESSAGE)
    ctx.done()
    return self


_RESULT_ACCOUNT = re.compile(r"^[4-8]")


class CreateExpenseClaimSchema(ZodModel):
  description: Annotated[ZString, trim(), min_len(1), max_len(300)]
  expense_date: SaneIsoDate
  # Gross incl VAT, in `currency`.
  amount: Annotated[ZMoney, gt(0)]
  # Deductible VAT part of `amount`, in `currency`.
  vat_amount: Annotated[ZMoney, gte(0)] = 0
  currency: CurrencySchema = "SEK"
  exchange_rate: Annotated[ZMoney, gt(0)] = OMIT
  expense_account: Annotated[AccountNumber, refine(lambda a: _RESULT_ACCOUNT.match(a) is not None, "Kostnadskontot måste vara ett resultatkonto (klass 4-8)")]
  employee_id: Uuid | None = None
  claimant_name: Annotated[ZString, trim(), max_len(200)] = OMIT
  document_id: Uuid | None = None
  inbox_item_id: Uuid | None = None
  # Kostnadsställe/projekt for the cost line(s); per-line bags win per key.
  dimensions: DimensionsBagSchema = Field(
    default=OMIT,
    description='Dimensions bag {sie_dim_no: code}, e.g. {"6":"P001"}, for the cost line(s). With lines, it is the default for every class 3-8 line; per-line dimensions win per key.',  # noqa: E501
  )
  # Omvänd skattskyldighet on the generated lines (crm#1028): a service from a seller abroad that charged no VAT.
  reverse_charge: ExpenseClaimReverseChargeKind = Field(
    default=OMIT,
    description="Omvänd skattskyldighet for a service under huvudregeln (SaaS, licences, ads, consulting) from a seller abroad that charged no VAT: eu_services (seller in another EU country, ruta 21) or non_eu_services (outside the EU, ruta 22). Never for hotel, restaurant, taxi, travel or event tickets abroad (taxed where performed) or a VAT-exempt service: those are booked gross without it. Adds the fiktiv moms 2645 D / 2614 K and the basis pair 4535|4531 D / 4598 K on the SEK amount (no pair when expense_account reports that ruta itself; an expense_account that reports another box, or carries a reverse-charge momskod without a 25/12/6 % rate, is refused). Needs vat_amount 0 and no lines.",  # noqa: E501
  )
  # Advanced booking: full verifikat lines in claim currency (balance is checked in the service).
  lines: Annotated[list[_ExpenseClaimLine], min_len(2), max_len(20)] = OMIT

  @zod_refine
  def _refine(self) -> "CreateExpenseClaimSchema":
    ctx = RefineCtx()
    if self.lines is None and self.vat_amount >= self.amount:
      ctx.add("Momsen måste vara mindre än totalbeloppet.", ["vat_amount"])
    if self.reverse_charge and self.vat_amount > 0:
      ctx.add("Vid omvänd skattskyldighet har kvittot ingen moms: ange momsen 0.", ["vat_amount"])
    if self.reverse_charge and self.lines is not None:
      ctx.add("Omvänd skattskyldighet bokförs på de genererade raderna: skicka antingen reverse_charge eller lines.", ["reverse_charge"])
    if not self.employee_id and not js_trim(self.claimant_name or ""):
      ctx.add("Ange vem utlägget avser: välj anställd eller skriv ett namn.", ["claimant_name"])
    ctx.done()
    return self


class CreateExpensePayoutSchema(ZodModel):
  claim_ids: Annotated[list[Uuid], min_len(1), max_len(200)]
  payout_date: SaneIsoDate
  cash_account: Annotated[ZString, regex(r"^19\d{2}$", "Ange ett likvidkonto i 19xx-serien")]
  notes: Annotated[ZString, trim(), max_len(1000)] = OMIT


# ── Körjournal (mileage trips) ───────────────────────────────────────────────────────────────────────────────

type _MileageVehicleType = Literal["own_car", "company_car_fossil", "company_car_electric"]
type _Odometer = Annotated[ZInt, gte(0)] | None
type _Distance = Annotated[ZNumber, gt(0), lte(100000)]
type _Place = Annotated[ZString, trim(), min_len(1), max_len(200)]


class CreateMileageTripSchema(ZodModel):
  trip_date: SaneIsoDate
  vehicle_type: _MileageVehicleType = "own_car"
  vehicle_registration: Annotated[ZString, trim(), max_len(20)] | None = None
  odometer_start: _Odometer = None
  odometer_end: _Odometer = None
  distance_km: _Distance
  from_location: _Place
  to_location: _Place
  purpose: Annotated[ZString, trim(), min_len(1), max_len(500)]
  visited: Annotated[ZString, trim(), max_len(200)] | None = None
  is_round_trip: ZBool = False
  employee_id: Uuid | None = None
  notes: Annotated[ZString, trim(), max_len(1000)] | None = None

  @zod_refine
  def _refine(self) -> "CreateMileageTripSchema":
    ctx = RefineCtx()
    if self.odometer_start is not None and self.odometer_end is not None and not self.odometer_end > self.odometer_start:
      ctx.add("Mätarställning vid ankomst måste vara högre än vid start")
    if not (self.vehicle_type == "own_car" or js_trim(self.vehicle_registration or "")):
      ctx.add("Ange registreringsnummer för förmånsbilen")
    ctx.done()
    return self


class UpdateMileageTripSchema(ZodModel):
  trip_date: SaneIsoDate = OMIT
  vehicle_type: _MileageVehicleType = OMIT
  vehicle_registration: Annotated[ZString, trim(), max_len(20)] | None = None
  odometer_start: _Odometer = None
  odometer_end: _Odometer = None
  distance_km: _Distance = OMIT
  from_location: _Place = OMIT
  to_location: _Place = OMIT
  purpose: Annotated[ZString, trim(), min_len(1), max_len(500)] = OMIT
  visited: Annotated[ZString, trim(), max_len(200)] | None = None
  is_round_trip: ZBool = OMIT
  employee_id: Uuid | None = None
  notes: Annotated[ZString, trim(), max_len(1000)] | None = None

  @zod_refine
  def _refine(self) -> "UpdateMileageTripSchema":
    ctx = RefineCtx()
    if not self.model_fields_set:
      ctx.add("Inga fält att uppdatera")
    ctx.done()
    return self


_PER_CALENDAR_YEAR = "Milersättning bokförs per kalenderår: dela upp perioden per år"


class _MileagePeriod(ZodModel):
  from_: SaneIsoDate = Field(alias="from")
  to: SaneIsoDate

  @zod_refine
  def _refine(self) -> Any:
    ctx = RefineCtx()
    if not self.from_ <= self.to:
      ctx.add("Ogiltigt datumintervall")
    # Schablon rates are per calendar year: a cross-year period would book every trip at one year's rate.
    if self.from_[:4] != self.to[:4]:
      ctx.add(_PER_CALENDAR_YEAR)
    ctx.done()
    return self


class BookMileagePeriodSchema(_MileagePeriod):
  entry_date: SaneIsoDate
  # Omitted: the legal form's default for the trips (mileageCounterAccounts).
  counter_account: MileageCounterAccount = OMIT
  employee_id: Uuid = OMIT


class _MileageSalaryPushTarget(ZodModel):
  run_id: Uuid
  employee_id: Uuid


class _MileageSalaryPushTail(ZodModel):
  include_unassigned: ZBool = True


class MileageSalaryPushSchema(_MileageSalaryPushTail, _MileagePeriod, _MileageSalaryPushTarget):
  pass


class MileageDistanceQuerySchema(ZodModel):
  from_: Annotated[ZString, trim(), min_len(2), max_len(200)] = Field(alias="from")
  to: Annotated[ZString, trim(), min_len(2), max_len(200)]


# ── Bank file import ─────────────────────────────────────────────────────────────────────────────────────────

# Known bank-file format ids, mirrored from BankFileFormatId (lib/import/bank-file/types.ts).
BANK_FILE_FORMAT_IDS = (
  "nordea",
  "nordea_business",
  "seb",
  "swedbank",
  "handelsbanken",
  "lansforsakringar",
  "ica_banken",
  "skandia",
  "lunar",
  "northmill",
  "wise",
  "wise_statement",
  "mynt",
  "generic_csv",
  "camt053",
)
type _BankFileFormatId = Literal[
  "nordea",
  "nordea_business",
  "seb",
  "swedbank",
  "handelsbanken",
  "lansforsakringar",
  "ica_banken",
  "skandia",
  "lunar",
  "northmill",
  "wise",
  "wise_statement",
  "mynt",
  "generic_csv",
  "camt053",
]


class _BankFileRow(ZodModel):
  date: IsoDate
  description: Annotated[ZString, max_len(1000)]
  amount: ZMoney
  currency: Annotated[ZString, max_len(8)] | None = None
  # Passed through untouched: camt.053/Wise external_ids are derived from it.
  raw_line: Annotated[ZString, max_len(4000)] | None = None


class BankFileCheckDuplicatesSchema(ZodModel):
  """POST /import/bank-file/check-duplicates (rows hard-capped at the parse route's 10 MB ceiling)."""

  transactions: Annotated[list[_BankFileRow], min_len(1), max_len(20000)]
  format: _BankFileFormatId
  # The ledger the rows will settle on, when the wizard knows it (crm#1204): a 19xx bank ledger or a card ledger.
  settlement_account: Annotated[ZString, regex(CASH_OR_CARD_LEDGER_PATTERN)] = OMIT


class BankFileAccountIdentitySchema(ZodModel):
  """The statement's own bank account as the parse route read it from the file, sent back with execute."""

  iban: Annotated[ZString, max_len(64)] | None
  clearing: Annotated[ZString, max_len(32)] | None
  account_number: Annotated[ZString, max_len(64)] | None


class _SkattekontoRow(ZodModel):
  transaktionsdatum: IsoDate
  transaktionstext: Annotated[ZString, min_len(1), max_len(500)]
  belopp: ZMoney


class SkattekontoFileExecuteSchema(ZodModel):
  """POST /import/skattekonto-file/execute: the payload picks which parsed rows to import, never their dedup."""

  rows: Annotated[list[_SkattekontoRow], min_len(1), max_len(20000)]
  filename: Annotated[ZString, min_len(1), max_len(255)]
  file_hash: Annotated[ZString, regex(r"^[0-9a-f]{64}$")]
  variant: Literal["csv", "skv"]
  closing_saldo: ZMoney | None = None


# ── Company migration reset, fiscal year reset, notices ──────────────────────────────────────────────────────


class CompanyMigrationResetSchema(ZodModel):
  """POST /company/{id}/migration-reset: every confirmation is required independently."""

  confirm_name: Annotated[ZString, trim(), min_len(1, "Ange företagsnamnet exakt som det visas"), max_len(200, "Företagsnamnet får vara högst 200 tecken")]
  reason: Annotated[
    ZString,
    trim(),
    min_len(20, "Beskriv varför migreringen behöver göras om med minst 20 tecken"),
    max_len(1000, "Beskrivningen får vara högst 1 000 tecken"),
  ]
  # The attestation covers filings made on the basis of this company's bookkeeping here, through any channel.
  confirm_no_filed_declarations: Annotated[
    bool, one_of((True,), "Bekräfta att inga deklarationer eller årsredovisningar har lämnats in med den här bokföringen som underlag", "invalid_value")
  ]
  confirm_retained_archive: Annotated[bool, one_of((True,), "Bekräfta att den tidigare företagskopian sparas som arkiv", "invalid_value")]


class FiscalYearResetSchema(ZodModel):
  """POST /bookkeeping/fiscal-periods/{id}/reset: the year's label restated exactly."""

  confirm_name: Annotated[
    ZString,
    trim(),
    min_len(1, "Ange räkenskapsårets namn exakt som det visas"),
    max_len(200, "Räkenskapsårets namn får vara högst 200 tecken"),
  ]


class FiscalYearReopenSchema(ZodModel):
  """Owner reopen of a year closed with a bokslut (crm#1290): the year's name restated, and the statement that the
  årsredovisning was not signed, adopted or filed. A false statement is passed on: the database refuses it."""

  confirm_name: Annotated[
    ZString,
    trim(),
    min_len(1, "Ange räkenskapsårets namn exakt som det visas"),
    max_len(200, "Räkenskapsårets namn får vara högst 200 tecken"),
  ]
  confirm_annual_report_not_adopted: ZBool


class NoticeDismissSchema(ZodModel):
  notice_id: Annotated[ZString, min_len(1), max_len(200)]


class BrandSignupModeSchema(ZodModel):
  signup_mode: Literal["open", "invite_only"]


_email_check = email_format().func


class BrandAllowlistAddSchema(ZodModel):
  # Lowercased to match the CHECK-enforced lowercase storage in brand_signup_allowlist.
  email: Annotated[ZString, trim(), AfterValidator(lambda v: v.lower()), max_len(320), AfterValidator(_email_check)]
  note: Annotated[ZString, trim(), max_len(200)] = OMIT


class BrandAllowlistRemoveSchema(ZodModel):
  id: Uuid


# ── Kundorder (sales orders) ─────────────────────────────────────────────────────────────────────────────────


class SalesOrderItemSchema(ZodModel):
  """Order lines mirror the invoice line shape minus the invoice-only fields (ROT/RUT, periodisering)."""

  id: Uuid = OMIT
  line_type: Literal["product", "text"] = OMIT
  description: Annotated[ZString, max_len(2000)]
  quantity: Annotated[ZNumber, gte(0)]
  unit: Annotated[ZString, max_len(32)]
  unit_price: ZMoney
  discount_percent: Annotated[ZNumber, gte(0), lte(100)] | None = None
  vat_rate: Annotated[ZNumber, gte(0), lte(100)] = OMIT
  article_id: Uuid | None = None
  revenue_account: InvoicePostingAccount | None = None
  dimensions: DimensionsBagSchema = OMIT

  @zod_refine
  def _refine(self) -> "SalesOrderItemSchema":
    if self.line_type == "text":
      return self
    ctx = RefineCtx()
    if not js_trim(self.description):
      ctx.add("Beskrivning krävs", ["description"])
    ctx.done()
    return self


class CreateSalesOrderSchema(ZodModel):
  customer_id: Uuid
  order_date: IsoDate = OMIT
  requested_delivery_date: IsoDate | None = None
  currency: CurrencySchema = OMIT
  your_reference: Annotated[ZString, max_len(200)] | None = None
  our_reference: Annotated[ZString, max_len(200)] | None = None
  # Märkning for the order's invoices; null or blank leaves each invoice to the customer card's.
  invoice_marking: Annotated[ZString, max_len(200)] | None = None
  notes: Annotated[ZString, max_len(4000)] | None = None
  default_dimensions: DimensionsBagSchema = OMIT
  items: Annotated[list[SalesOrderItemSchema], min_len(1, "Minst en orderrad krävs"), max_len(500)]


class UpdateSalesOrderSchema(ZodModel):
  """Full replace of header + lines: lines with an id keep their history, omitted ids are deleted."""

  customer_id: Uuid = OMIT
  order_date: IsoDate = OMIT
  requested_delivery_date: IsoDate | None = None
  currency: CurrencySchema = OMIT
  your_reference: Annotated[ZString, max_len(200)] | None = None
  our_reference: Annotated[ZString, max_len(200)] | None = None
  invoice_marking: Annotated[ZString, max_len(200)] | None = None
  notes: Annotated[ZString, max_len(4000)] | None = None
  default_dimensions: DimensionsBagSchema = OMIT
  items: Annotated[list[SalesOrderItemSchema], min_len(1), max_len(500)] = OMIT


class SalesOrderTransitionSchema(ZodModel):
  action: Literal["confirm", "cancel", "reopen"]


class _DeliveryLine(ZodModel):
  sales_order_item_id: Uuid
  # Cumulative delivered quantity after this registration (not a delta).
  delivered_qty: Annotated[ZNumber, gte(0)]


class RegisterSalesOrderDeliverySchema(ZodModel):
  delivery_date: IsoDate = OMIT
  lines: Annotated[list[_DeliveryLine], min_len(1), max_len(500)]


class _InvoiceFromOrderLine(ZodModel):
  sales_order_item_id: Uuid
  quantity: Annotated[ZNumber, gt(0)]


class CreateInvoiceFromSalesOrderSchema(ZodModel):
  # Explicit picks win; without them `mode` selects the lines (remaining is the default).
  mode: Literal["remaining", "delivered"] = OMIT
  lines: Annotated[list[_InvoiceFromOrderLine], max_len(500)] = OMIT
  invoice_date: IsoDate = OMIT
  due_date: IsoDate = OMIT


class SalesOrderListQuerySchema(ZodModel):
  status: Literal["draft", "confirmed", "completed", "cancelled"] = OMIT
  customer_id: Uuid = OMIT
  q: Annotated[ZString, max_len(200)] = OMIT


# ── Parties (Kontakter register, Motparter list + aliases) ───────────────────────────────────────────────────

type _PartyIds = Annotated[list[Uuid], min_len(1), max_len(500)]


class PartiesRegisterQuerySchema(ZodModel):
  view: Literal["suggested", "observed", "all"] = OMIT
  q: Annotated[ZString, max_len(120)] = OMIT
  period: Literal["12m", "all"] = OMIT


class PartyDecideSchema(ZodModel):
  partyIds: _PartyIds
  kind: Literal["confirm", "dismiss"]
  note: Annotated[ZString, max_len(500)] = OMIT


class _PromoteItem(ZodModel):
  partyId: Uuid
  roles: Annotated[list[Literal["supplier", "customer"]], min_len(1), max_len(2)]


class PartyPromoteSchema(ZodModel):
  items: Annotated[list[_PromoteItem], min_len(1), max_len(500)]


class PartyUndoDecisionsSchema(ZodModel):
  partyIds: _PartyIds


class PartyMergeSchema(ZodModel):
  survivorId: Uuid
  mergedIds: Annotated[list[Uuid], min_len(1), max_len(50)]
  note: Annotated[ZString, max_len(500)] = OMIT


_TEN_DIGITS = regex(r"^\d{10}$").func


class PartyEnrichSchema(ZodModel):
  # Chosen from the SCB picker: sets the party's org number before the fetch.
  orgNumber: Annotated[ZString, AfterValidator(lambda v: _TEN_DIGITS(re.sub(r"[^0-9]", "", v)))] = OMIT


class PartySearchRegistryQuerySchema(ZodModel):
  q: Annotated[ZString, max_len(120)] = OMIT


class CompanySearchQuerySchema(ZodModel):
  """GET /company/search: the onboarding picker's free-text query."""

  q: Annotated[ZString, trim(), min_len(3), max_len(120)]


class CheckOrgNumberBodySchema(ZodModel):
  """POST /company/check-org-number: in the body, never the URL (a sole trader's org number is a personnummer)."""

  org_number: Annotated[ZString, trim(), min_len(1), max_len(20)]


class PartyRegistryLookupQuerySchema(ZodModel):
  org_number: Annotated[ZString, trim(), min_len(1), max_len(20)]


class PartyUndoMergeSchema(ZodModel):
  decisionId: Uuid


class PartiesListQuerySchema(ZodModel):
  q: Annotated[ZString, max_len(120)] = OMIT
  period: Literal["12m", "all"] = OMIT


class PartyAliasActionSchema(ZodModel):
  """POST /parties/aliases: rename (these strings mean <name>) or not_same."""

  aliasKeys: Annotated[list[Annotated[ZString, min_len(1), max_len(300)]], min_len(1), max_len(50)]
  action: Literal["rename", "not_same"]
  name: Annotated[ZString, trim(), min_len(1), max_len(200)] = OMIT

  @zod_refine
  def _refine(self) -> "PartyAliasActionSchema":
    ctx = RefineCtx()
    if self.action == "rename" and not self.name:
      ctx.add("name is required for rename", ["name"])
    ctx.done()
    return self


class PackageSwitchBodySchema(ZodModel):
  """POST /packages/{packageId} (the Anpassa page): switch a package on or off; dry_run answers what it means."""

  enabled: ZBool
  dry_run: ZBool = OMIT
