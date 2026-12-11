"""Settings, invoice email text and cash account schemas of lib/api/schemas.ts."""

from collections.abc import Callable
from typing import Annotated, Literal

from pydantic import AfterValidator, ConfigDict

from api.common.api_schemas._shared import InvoiceEmailAddress, InvoiceEmailAddressList, SaneIsoDate, Uuid
from api.common.api_schemas.enums import (
  AccountingMethodSchema,
  CurrencySchema,
  EntityTypeSchema,
  InvoiceQrModeSchema,
  JournalEntrySourceTypeSchema,
  MomsPeriodSchema,
  PsPeriodTypeSchema,
  TaxFilingMethodSchema,
)
from api.common.invariants.iso_date import ISO_DATE_MESSAGE_SV, ISO_DATE_RE
from api.common.zod import (
  OMIT,
  RefineCtx,
  ZBool,
  ZInt,
  ZMoney,
  ZNumber,
  ZodModel,
  ZString,
  compile_js_regex,
  gt,
  gte,
  int_check,
  lte,
  max_len,
  min_len,
  regex,
  transform,
  trim,
  union_branch,
  zod_issue,
  zod_refine,
)
from api.common.zod import email as email_format
from api.invoices.service import MAX_INVOICE_EMAIL_COPY_RECIPIENTS, NON_IBAN_CURRENCIES
from api.salary.service import SalaryCalculationPolicySchema
from api.transactions.service import is_valid_swish, normalise_swish
from api.vat.service import normalize_vat_number

_WHITESPACE = compile_js_regex(r"\s")


def _or_empty(check: Callable[[str], str]) -> AfterValidator:
  """<schema>.nullable().optional().or(z.literal('')): '' passes as itself."""
  return AfterValidator(union_branch(lambda v: v if v == "" else check(v)))


def _regex_or_empty(pattern: str, message: str) -> AfterValidator:
  return _or_empty(regex(pattern, message).func)


def _piped(normalize: Callable[[str], str], pattern: str, message: str) -> Callable[[str], str]:
  """z.string().transform(normalize).pipe(z.string().regex(pattern, message))."""
  check = regex(pattern, message).func

  def run(value: str) -> str:
    return check(normalize(value))

  return run


def _no_whitespace(value: str) -> str:
  return _WHITESPACE.sub("", value)


def _no_whitespace_upper(value: str) -> str:
  return _WHITESPACE.sub("", value).upper()


def _swish(message: str) -> AfterValidator:
  def run(value: str) -> str:
    normalised = normalise_swish(value)
    if not is_valid_swish(normalised):
      raise zod_issue("custom", message)
    return normalised

  return AfterValidator(run)


# ── Invoice and reminder email texts ─────────────────────────────────────────────────────────────────────────

type _Subject = Annotated[ZString, max_len(200, "Ämnesraden får vara max 200 tecken")]
type _Body = Annotated[ZString, max_len(2000, "Brödtexten får vara max 2000 tecken")]


class InvoiceEmailTextsLangSchema(ZodModel):
  subject: _Subject = OMIT
  greeting: Annotated[ZString, max_len(200, "Hälsningen får vara max 200 tecken")] = OMIT
  body: _Body = OMIT
  signoff: Annotated[ZString, max_len(200, "Avslutningen får vara max 200 tecken")] = OMIT


class InvoiceEmailTextsSchema(ZodModel):
  sv: InvoiceEmailTextsLangSchema = OMIT
  en: InvoiceEmailTextsLangSchema = OMIT


class ReminderTextOverrideLevelSchema(ZodModel):
  subject: _Subject = OMIT
  body: _Body = OMIT


class ReminderTextOverridesSchema(ZodModel):
  level_1: ReminderTextOverrideLevelSchema = OMIT
  level_2: ReminderTextOverrideLevelSchema = OMIT
  level_3: ReminderTextOverrideLevelSchema = OMIT


# ── Payee accounts ───────────────────────────────────────────────────────────────────────────────────────────

type InvoiceIbanSchema = Annotated[ZString, _or_empty(_piped(_no_whitespace_upper, r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$", "Ogiltigt IBAN"))] | None


class InvoicePaymentAccountSchema(ZodModel):
  bank_name: Annotated[ZString, trim(), max_len(100)] | None = None
  clearing_number: Annotated[ZString, _regex_or_empty(r"^\d{4,5}$", "Clearingnummer måste vara 4-5 siffror")] | None = None
  account_number: Annotated[ZString, _regex_or_empty(r"^\d{6,12}$", "Kontonummer måste vara 6-12 siffror")] | None = None
  bankgiro: Annotated[ZString, _regex_or_empty(r"^(\d{3,4}-\d{4}|\d{7,8})$", "Ogiltigt bankgironummer")] | None = None
  plusgiro: Annotated[ZString, _regex_or_empty(r"^\d{1,7}-\d$", "Ogiltigt plusgironummer")] | None = None
  swish: Annotated[ZString, _swish("Ogiltigt Swish-nummer")] | None = None
  iban: InvoiceIbanSchema = None
  bic: Annotated[ZString, _or_empty(_piped(_no_whitespace_upper, r"^[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?$", "Ogiltig BIC/SWIFT"))] | None = None
  # Foreign non-IBAN routing (USD ABA routing number, GBP sort code).
  bank_code: Annotated[ZString, _or_empty(_piped(_no_whitespace, r"^\d{2,3}(-?\d{2,3}){1,2}$|^\d{6,9}$", "Ogiltig bankkod"))] | None = None
  foreign_account_number: Annotated[ZString, _or_empty(_piped(_no_whitespace, r"^[A-Za-z0-9-]{4,34}$", "Ogiltigt kontonummer"))] | None = None


type _VoucherSeriesLetter = Annotated[ZString, regex(r"^[A-Z]$", "Verifikationsserie måste vara en bokstav A-Z")]


class UpdateCashAccountFieldsSchema(InvoicePaymentAccountSchema):
  """PATCH /cash-accounts/{id}: the verifikationsserie override plus the payee fields."""

  model_config = ConfigDict(extra="forbid")

  voucher_series: _VoucherSeriesLetter | None = None
  name: Annotated[ZString, trim(), min_len(1), max_len(100)] | None = None
  invoice_payee: ZBool = OMIT
  enabled: ZBool = OMIT


class UpdateCashAccountSchema(UpdateCashAccountFieldsSchema):
  @zod_refine
  def _refine(self) -> "UpdateCashAccountSchema":
    ctx = RefineCtx()
    if not self.model_fields_set:
      ctx.add("Inget att uppdatera")
    ctx.done()
    return self


class CreateCashAccountSchema(ZodModel):
  """POST /cash-accounts: a bank account typed by hand (no bank connection)."""

  model_config = ConfigDict(extra="forbid")

  name: Annotated[ZString, trim(), min_len(1, "Ange ett namn"), max_len(100)]
  currency: CurrencySchema
  ledger_account: Annotated[ZString, regex(r"^19[2-9]\d$", "Bankkonton bokförs på 1920-1999")] = OMIT
  invoice_payee: ZBool = OMIT
  payee: InvoicePaymentAccountSchema = OMIT


class RemoveCashAccountQuerySchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  dry_run: Literal["true", "false"] = OMIT


class SetInvoicePayeeDefaultSchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  currency: CurrencySchema
  cash_account_id: Uuid | None


def _payment_accounts(accounts: dict[str, InvoicePaymentAccountSchema]) -> dict[str, InvoicePaymentAccountSchema]:
  ctx = RefineCtx()
  for currency, account in accounts.items():
    if currency == "SEK" or not account:
      continue
    if account.iban:
      continue
    # Non-IBAN banking systems (US, UK): bank code + account number + BIC identify the account.
    non_iban = currency in NON_IBAN_CURRENCIES
    if non_iban and account.bank_code and account.foreign_account_number and account.bic:
      continue
    ctx.add(
      f"Ange IBAN eller bankkod, kontonummer och BIC/SWIFT för betalningskontot i {currency}" if non_iban else f"IBAN krävs för betalningskonto i {currency}",
      [currency, "iban"],
    )
  ctx.done()
  return accounts


type InvoicePaymentAccountsSchema = Annotated[dict[CurrencySchema, InvoicePaymentAccountSchema], AfterValidator(_payment_accounts)]


def _drop_empty_labels(labels: dict[str, str]) -> dict[str, str]:
  return {letter: name for letter, name in labels.items() if len(name) > 0}


class SetSkattekontoAccountSchema(ZodModel):
  """PUT /settings/skattekonto-account: the skattekonto's ledger account (PH 175). Added ahead of platform's schemas.ts
  delta by tenancy.api.05 (RULINGS 1)."""

  account: Literal["1630", "2012"]


class SkattekontoTransferDraftSchema(ZodModel):
  """POST /settings/skattekonto-account/transfer-draft: the draft's date, today when omitted. Added ahead of
  platform's schemas.ts delta by tenancy.api.05 (RULINGS 1)."""

  entry_date: SaneIsoDate = OMIT


type _Email = Annotated[ZString, email_format()]


class UpdateSettingsSchema(ZodModel):
  entity_type: EntityTypeSchema = OMIT
  company_name: ZString = OMIT
  org_number: ZString = OMIT
  address_line1: ZString = OMIT
  address_line2: ZString = OMIT
  postal_code: ZString = OMIT
  city: ZString = OMIT
  # Säte: the municipality the company is registered in (not the postal town).
  registered_office: Annotated[ZString, trim(), max_len(100, "Säte får vara max 100 tecken")] | None = None
  country: ZString = OMIT
  f_skatt: ZBool = OMIT
  vat_registered: ZBool = OMIT
  vat_number: (
    Annotated[ZString, AfterValidator(_piped(normalize_vat_number, r"^SE\d{12}$", "Momsregistreringsnummer måste vara SE följt av 12 siffror"))] | None
  ) = None
  moms_period: MomsPeriodSchema | None = None
  vat_taxable_base_over_40m: ZBool = OMIT
  vat_has_eu_trade: ZBool = OMIT
  vat_filing_method: TaxFilingMethodSchema = OMIT
  periodisk_sammanstallning_enabled: ZBool = OMIT
  periodisk_sammanstallning_period: PsPeriodTypeSchema = OMIT
  periodisk_sammanstallning_filing_method: TaxFilingMethodSchema = OMIT
  kontrolluppgifter_enabled: ZBool = OMIT
  rot_rut_enabled: ZBool = OMIT
  oss_enabled: ZBool = OMIT
  ioss_enabled: ZBool = OMIT
  intrastat_enabled: ZBool = OMIT
  punktskatt_enabled: ZBool = OMIT
  fyllnadsinbetalning_enabled: ZBool = OMIT
  tax_contact_name: Annotated[ZString, max_len(200)] | None = None
  tax_contact_phone: Annotated[ZString, max_len(40)] | None = None
  tax_contact_email: Annotated[ZString, _or_empty(email_format().func)] | None = None
  fiscal_year_start_month: Annotated[ZInt, gte(1), lte(12)] = OMIT
  preliminary_tax_monthly: ZMoney | None = None
  # Share capital per Bolagsverket (annual report aktiekapital note).
  aktiekapital: Annotated[ZMoney, int_check("Aktiekapital anges i hela kronor"), gt(0, "Aktiekapital måste vara större än 0")] | None = None
  antal_aktier: Annotated[ZNumber, int_check("Antal aktier måste vara ett heltal"), gt(0, "Antal aktier måste vara större än 0")] | None = None
  employer_registered: ZBool | None = None
  employer_seasonal: ZBool = OMIT
  bank_name: Annotated[ZString, max_len(100, "Banknamn får vara max 100 tecken")] | None = None
  clearing_number: Annotated[ZString, _regex_or_empty(r"^\d{4,5}$", "Clearingnummer måste vara 4-5 siffror")] | None = None
  account_number: Annotated[ZString, _regex_or_empty(r"^\d{6,12}$", "Kontonummer måste vara 6-12 siffror")] | None = None
  bankgiro: Annotated[ZString, _regex_or_empty(r"^(\d{3,4}-\d{4}|\d{7,8})$", "Ogiltigt bankgironummer (7-8 siffror)")] | None = None
  plusgiro: Annotated[ZString, _regex_or_empty(r"^\d{1,7}-\d{1}$", "Ogiltigt plusgironummer")] | None = None
  swish: Annotated[ZString, _swish("Ogiltigt Swish-nummer (företagsnummer 123XXXXXXX eller mobilnummer 07XXXXXXXX)")] | None = None
  # Legacy SEK mirror of invoice_payment_accounts.SEK.
  iban: InvoiceIbanSchema = None
  bic: Annotated[ZString, _regex_or_empty(r"^[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?$", "Ogiltig BIC/SWIFT (8 eller 11 tecken)")] | None = None
  invoice_payment_accounts: InvoicePaymentAccountsSchema = OMIT
  accounting_method: AccountingMethodSchema = OMIT
  # #967: register/send invoices without booking; booking is a separate step.
  defer_invoice_booking: ZBool = OMIT
  invoice_prefix: ZString | None = None
  next_invoice_number: Annotated[ZInt, gt(0)] = OMIT
  next_arrival_number: Annotated[ZInt, gt(0)] = OMIT
  invoice_default_days: Annotated[ZInt, gt(0)] = OMIT
  invoice_default_notes: ZString | None = None
  default_our_reference: Annotated[ZString, max_len(200)] | None = None
  phone: ZString = OMIT
  email: Annotated[ZString, _or_empty(email_format().func)] = OMIT
  website: Annotated[ZString, _or_empty(lambda v: v)] = OMIT  # z.string().optional().or(z.literal(""))
  pays_salaries: ZBool = OMIT
  sector_slug: ZString | None = None
  bookkeeping_locked_through: Annotated[ZString, regex(ISO_DATE_RE, ISO_DATE_MESSAGE_SV)] | None = None
  auto_lock_period_days: Annotated[ZInt, gt(0)] | None = None
  default_voucher_series: _VoucherSeriesLetter = OMIT
  # Sparse per-source-type voucher series map (partialRecord: a source type may be left out).
  default_voucher_series_per_source_type: dict[JournalEntrySourceTypeSchema, _VoucherSeriesLetter] = OMIT
  # Display names per series letter; an empty name clears it and is dropped.
  voucher_series_labels: Annotated[
    dict[_VoucherSeriesLetter, Annotated[ZString, trim(), max_len(40, "Serienamn får vara högst 40 tecken")]],
    transform(_drop_empty_labels),
  ] = OMIT
  ore_rounding: ZBool = OMIT
  invoice_show_ocr: ZBool = OMIT
  invoice_show_bankgiro: ZBool = OMIT
  invoice_show_plusgiro: ZBool = OMIT
  invoice_show_swish: ZBool = OMIT
  # Superseded by invoice_qr_mode: accepted for compatibility, no longer changes the PDF.
  invoice_show_payment_qr: ZBool = OMIT
  invoice_qr_mode: InvoiceQrModeSchema = OMIT
  invoice_show_logo: ZBool = OMIT
  # Superseded by the fixed invoice layout: accepted for compatibility.
  invoice_show_company_name: ZBool = OMIT
  invoice_company_name_position: Literal["header", "footer"] = OMIT
  invoice_late_fee_text: ZString | None = None
  invoice_credit_terms_text: ZString | None = None
  invoice_payment_links_enabled: ZBool = OMIT
  invoice_email_texts: InvoiceEmailTextsSchema | None = None
  invoice_email_cc_addresses: InvoiceEmailAddressList | None = None
  invoice_email_bcc_addresses: InvoiceEmailAddressList | None = None
  invoice_email_reply_to: InvoiceEmailAddress | None = None
  invoice_primary_color: Annotated[ZString, regex(r"^#[0-9A-Fa-f]{6}$", "Ange en giltig hex-färg (#RRGGBB)")] = OMIT
  invoice_accent_color: Annotated[ZString, regex(r"^#[0-9A-Fa-f]{6}$", "Ange en giltig hex-färg (#RRGGBB)")] = OMIT
  invoice_font_family: Literal["Helvetica", "Times-Roman", "Courier", "Source Sans 3", "Source Serif 4", "Custom"] = OMIT
  invoice_header_text: Annotated[ZString, max_len(200)] | None = None
  invoice_footer_text: Annotated[ZString, max_len(500)] | None = None
  send_invoice_reminders: ZBool = OMIT
  reminder_days_level_1: Annotated[ZInt, gte(1), lte(365)] = OMIT
  reminder_days_level_2: Annotated[ZInt, gte(1), lte(365)] = OMIT
  reminder_days_level_3: Annotated[ZInt, gte(1), lte(365)] = OMIT
  reminder_text_overrides: ReminderTextOverridesSchema | None = None
  reminder_fee_enabled: ZBool = OMIT
  reminder_fee_amount: Annotated[
    ZMoney,
    gte(0, "Påminnelseavgift kan inte vara negativ"),
    lte(60, "Lagstadgad maxgräns för påminnelseavgift är 60 kr (Lag 1981:739)"),
  ] = OMIT
  reminder_interest_rate_override: (
    Annotated[
      ZNumber,
      gte(0, "Räntesats kan inte vara negativ"),
      lte(0.9999, "Ange räntesatsen som en decimal mindre än 1 (t.ex. 0.115 för 11,5%)"),
    ]
    | None
  ) = None
  ai_flow_enabled: ZBool = OMIT
  dimensions_enabled: ZBool = OMIT
  mileage_enabled: ZBool = OMIT
  sales_orders_enabled: ZBool = OMIT
  quotes_enabled: ZBool = OMIT
  proforma_enabled: ZBool = OMIT
  recurring_invoices_enabled: ZBool = OMIT
  self_billing_enabled: ZBool = OMIT
  preferred_payment_format: Literal["bg_lb", "pain001"] = OMIT
  # Day of month salaries are paid (1-28 so it exists in every month).
  salary_pay_day: Annotated[ZInt, gte(1), lte(28)] = OMIT
  salary_default_bank: Literal["swedbank", "seb", "handelsbanken", "nordea", "other"] | None = None
  salary_net_rounding: ZBool = OMIT
  salary_payslip_show_employer_cost: ZBool = OMIT
  salary_payslip_show_breakdown: ZBool = OMIT
  salary_calculation_policy: SalaryCalculationPolicySchema = OMIT
  salary_deviation_period: Literal["same_month", "previous_month"] = OMIT
  salary_vacation_year_basis: Literal["calendar", "statutory_apr_mar"] = OMIT

  @zod_refine
  def _refine(self) -> "UpdateSettingsSchema":
    ctx = RefineCtx()
    if len(self.invoice_email_cc_addresses or []) + len(self.invoice_email_bcc_addresses or []) > MAX_INVOICE_EMAIL_COPY_RECIPIENTS:
      ctx.add(f"Högst {MAX_INVOICE_EMAIL_COPY_RECIPIENTS} fasta kopiemottagare är tillåtna totalt", ["invoice_email_cc_addresses"])
    # BFL 3 kap.: an enskild firma's fiscal year starts in January.
    if self.entity_type == "enskild_firma" and self.fiscal_year_start_month is not None and self.fiscal_year_start_month != 1:
      ctx.add("Enskild firma must have fiscal year starting in January (BFL 3 kap.)", ["fiscal_year_start_month"])
    ctx.done()
    return self
