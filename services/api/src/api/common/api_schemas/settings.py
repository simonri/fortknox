"""Settings, invoice email text and cash account schemas of lib/api/schemas.ts."""

from collections.abc import Callable
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, ConfigDict, Field

from api.cash_accounts.card_ledger import CARD_LEDGER_PATTERN, CARD_LEDGER_RANGE_TEXT
from api.cash_accounts.nordea import NORDEA_AGREEMENT_ID_PATTERN, NORDEA_SIGNER_ID_PATTERN
from api.cash_accounts.swedbank import SWEDBANK_CORPORATE_PAY_ID_PATTERN, SWEDBANK_ISO1_AGREEMENT_PATTERN, SWEDBANK_SIGNER_ID_PATTERN, normalize_swedbank_id
from api.common.api_schemas._shared import AccountNumber, InvoiceEmailAddress, InvoiceEmailAddressList, SaneIsoDate, Uuid, empty_as_null
from api.common.api_schemas.enums import (
  JOURNAL_ENTRY_SOURCE_TYPES,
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
from api.common.shared_types import CURRENCIES, CardIssuer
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
  enum_record,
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
from api.common.zod import length as length_check
from api.common.zod import refine as refine_check
from api.invoices.pdf_parts import INVOICE_COLOR_PATTERN, INVOICE_FOOTER_TEXT_MAX_LENGTH, INVOICE_HEADER_TEXT_MAX_LENGTH
from api.invoices.send_order import SendOrderWay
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


CARD_LEDGER_MESSAGE = f"Ett företagskort bokförs på {CARD_LEDGER_RANGE_TEXT}"
_CARD_LEDGER = compile_js_regex(CARD_LEDGER_PATTERN)
_BANK_LEDGER = compile_js_regex(r"^19[2-9]\d$")
_LAST4_MESSAGE = "Ange kortets fyra sista siffror"


def _dedupe(values: list[str]) -> list[str]:
  return list(dict.fromkeys(values))


# The card's liability account: the allowlist of the cash_accounts_card_shape CHECK.
type _CardLedgerAccount = Annotated[ZString, regex(CARD_LEDGER_PATTERN, CARD_LEDGER_MESSAGE)]
# The last four digits of each card billed on the statement, deduplicated.
type _CardLast4 = Annotated[
  list[Annotated[ZString, trim(), length_check(4, _LAST4_MESSAGE), regex(r"^\d+$", _LAST4_MESSAGE)]], min_len(1), max_len(20), transform(_dedupe)
]


class CreateCardAccountSchema(ZodModel):
  """POST /cash-accounts with kind 'card': a company card (företagskort), booked on a liability account; never a
  payee, the primary or bank-connected. ledger_account omitted gets the suggested one."""

  model_config = ConfigDict(extra="forbid")

  kind: Literal["card"]
  name: Annotated[ZString, trim(), min_len(1, "Ange ett namn"), max_len(100)]
  currency: CurrencySchema
  card_issuer: CardIssuer
  ledger_account: _CardLedgerAccount = OMIT
  card_last4: _CardLast4 = OMIT
  voucher_series: _VoucherSeriesLetter | None = None


class CreateCashAccountRequestSchema(CreateCashAccountSchema):
  """The one request shape of every create door: a bank account (kind omitted or 'bank') or a company card (kind
  'card'). Flat, so the MCP tool keeps a plain object schema; split_create_cash_account_request hands each service
  its own input."""

  ledger_account: AccountNumber = OMIT
  kind: Literal["bank", "card"] = OMIT
  card_issuer: CardIssuer = OMIT
  card_last4: _CardLast4 = OMIT
  voucher_series: _VoucherSeriesLetter | None = None

  @zod_refine
  def _refine(self) -> "CreateCashAccountRequestSchema":
    ctx = RefineCtx()
    sent = self.model_fields_set
    if self.kind == "card":
      if self.ledger_account is not None and not _CARD_LEDGER.search(self.ledger_account):
        ctx.add(CARD_LEDGER_MESSAGE, ["ledger_account"])
      if self.card_issuer is None:
        ctx.add("Välj kortutgivare", ["card_issuer"])
      if self.payee is not None:
        ctx.add("Ett företagskort har inga betaluppgifter", ["payee"])
      if self.invoice_payee is True:
        ctx.add("Ett företagskort visas aldrig som betalningsmottagare", ["invoice_payee"])
      ctx.done()
      return self
    if self.ledger_account is not None and not _BANK_LEDGER.search(self.ledger_account):
      ctx.add("Bankkonton bokförs på 1920-1999", ["ledger_account"])
    if self.card_issuer is not None:
      ctx.add("Bara ett företagskort har kortutgivare", ["card_issuer"])
    if self.card_last4 is not None:
      ctx.add("Bara ett företagskort har kortsiffror", ["card_last4"])
    if "voucher_series" in sent:
      ctx.add("Sätt verifikationsserien på kontot efteråt", ["voucher_series"])
    ctx.done()
    return self


def split_create_cash_account_request(request: CreateCashAccountRequestSchema) -> tuple[str, dict[str, Any]]:
  """A validated create request, split into ("bank" | "card", the input of the service it names)."""
  sent = request.model_fields_set
  if request.kind == "card":
    card: dict[str, Any] = {
      "kind": "card",
      "name": request.name,
      "currency": request.currency,
      # The refinement refused a card without an issuer.
      "card_issuer": request.card_issuer if request.card_issuer is not None else "other",
    }
    if "ledger_account" in sent:
      card["ledger_account"] = request.ledger_account
    if "card_last4" in sent:
      card["card_last4"] = request.card_last4
    if "voucher_series" in sent:
      card["voucher_series"] = request.voucher_series
    return "card", card
  bank: dict[str, Any] = {"name": request.name, "currency": request.currency}
  if "ledger_account" in sent:
    bank["ledger_account"] = request.ledger_account
  if "invoice_payee" in sent:
    bank["invoice_payee"] = request.invoice_payee
  if "payee" in sent:
    bank["payee"] = request.payee
  return "bank", bank


class RemoveCashAccountQuerySchema(ZodModel):
  model_config = ConfigDict(extra="forbid")

  dry_run: Literal["true", "false"] = OMIT


class LedgerSuggestionsQuerySchema(ZodModel):
  """GET /cash-accounts/ledger-suggestions: every suggestion of the company, or one bank connection's."""

  model_config = ConfigDict(extra="forbid")

  connection_id: Uuid = OMIT


class _BankLedgerChange(ZodModel):
  model_config = ConfigDict(extra="forbid")

  uid: Annotated[ZString, min_len(1), max_len(200)]
  # An account number; that it is a bank account (19xx) is the service's rule.
  ledger_account: AccountNumber


class ChangeBankLedgersSchema(ZodModel):
  """PATCH /bank/connections/{id}/ledgers: the bank ledger each named synced account books on from now on."""

  model_config = ConfigDict(extra="forbid")

  accounts: Annotated[list[_BankLedgerChange], min_len(1), max_len(50)]


class ChangeBankLedgersQuerySchema(ZodModel):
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


type InvoicePaymentAccountsSchema = Annotated[dict[CurrencySchema, InvoicePaymentAccountSchema], enum_record(CURRENCIES), AfterValidator(_payment_accounts)]


def _bank_file_id(pattern: str, message: str, refused: tuple[str, str, str] | None = None) -> AfterValidator:
  """bankFileIdSchema: spaces and hyphens dropped and upper case, then the bank's documented format; an emptied field
  clears the id (null). `refused` (pattern, sv, en) is a number the bank assigns to another service: refused by name
  (abort), before the format check."""
  check = regex(pattern, message).func
  refused_re = compile_js_regex(refused[0]) if refused else None

  def run(value: str) -> str | None:
    normalized = normalize_swedbank_id(value)
    if refused and refused_re is not None and refused_re.search(normalized):
      raise zod_issue("custom", refused[1], abort=True, en=refused[2])
    if normalized != "":
      check(normalized)
    return normalized or None

  return AfterValidator(run)


def _swedbank_iso1_agreement(not_sv: str, not_en: str) -> tuple[str, str, str]:
  """Swedbank's ISO 20022 1.0 agreement number typed into a 2.0 id field."""
  return (
    SWEDBANK_ISO1_AGREEMENT_PATTERN,
    f"Det här är Swedbanks avtalsnummer för ISO 20022 1.0 (06 + organisationsnummer + B001 eller R001), inte {not_sv}. "
    + "Betalar du med Betala via banken behövs inget filavtal. Betalfiler härifrån följer Swedbanks ISO 2.0 och kräver "
    + "SignerID (123456789ORI0001) och avtals-id för Corporate Pay (123456789CPO0001): be Swedbank om dem.",
    f"This is Swedbank's ISO 20022 1.0 agreement number (06 + organisation number + B001 or R001), not {not_en}. "
    + "Paying with Pay through the bank needs no file agreement. Payment files from here follow Swedbank ISO 2.0 and need "
    + "the SignerID (123456789ORI0001) and the Corporate Pay agreement id (123456789CPO0001): ask Swedbank for them.",
  )


class SetSkattekontoAccountSchema(ZodModel):
  """PUT /settings/skattekonto-account: the skattekonto's ledger account (2012 only for an enskild firma is the
  service's rule)."""

  account: Literal["1630", "2012"]


class SkattekontoTransferDraftSchema(ZodModel):
  """POST /settings/skattekonto-account/transfer-draft: the draft's date, today when omitted."""

  entry_date: SaneIsoDate = OMIT


def _no_trailing_digit(prefix: str) -> bool:
  return not (prefix and prefix[-1] in "0123456789")


def _distinct(ways: list[str]) -> bool:
  return len(set(ways)) == len(ways)


def _drop_empty_labels(labels: dict[str, str]) -> dict[str, str]:
  return {letter: name for letter, name in labels.items() if len(name) > 0}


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
  # The first förfallodag in Skatteverket's decision on debiterad preliminärskatt.
  preliminary_tax_first_due_date: SaneIsoDate | None = None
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
  # Swedbank's own ids for pain.001 files: the SignerID in InitgPty, the Corporate Pay agreement id in Dbtr/Id.
  swedbank_signer_id: (
    Annotated[
      ZString,
      _bank_file_id(
        SWEDBANK_SIGNER_ID_PATTERN,
        "SignerID ska ha formatet 123456789ORI0001 (9 siffror, ORI, 4 siffror)",
        _swedbank_iso1_agreement("ett SignerID", "a SignerID"),
      ),
    ]
    | None
  ) = None
  swedbank_corporate_pay_id: (
    Annotated[
      ZString,
      _bank_file_id(
        SWEDBANK_CORPORATE_PAY_ID_PATTERN,
        "Avtals-id ska ha formatet 123456789CPO0001 (9 siffror, CPO, 4 siffror)",
        _swedbank_iso1_agreement("ett avtals-id för Corporate Pay", "a Corporate Pay agreement id"),
      ),
    ]
    | None
  ) = None
  # Nordea's Signer ID (InitgPty, SchmeNm CUST) and CCM agreement id (Dbtr, SchmeNm BANK) for pain.001 files.
  nordea_signer_id: (
    Annotated[ZString, _bank_file_id(NORDEA_SIGNER_ID_PATTERN, "Signer ID får bara innehålla bokstäver och siffror, högst 35 tecken")] | None
  ) = None
  nordea_agreement_id: (
    Annotated[ZString, _bank_file_id(NORDEA_AGREEMENT_ID_PATTERN, "Avtals-ID får bara innehålla bokstäver och siffror, högst 35 tecken")] | None
  ) = None
  invoice_payment_accounts: InvoicePaymentAccountsSchema = OMIT
  accounting_method: AccountingMethodSchema = OMIT
  # Not a column: why accounting_method changes in a fiscal year that already has posted verifikat (audit_log only).
  accounting_method_correction_reason: Annotated[
    ZString, trim(), min_len(10, "Skälet ska vara minst 10 tecken"), max_len(500, "Skälet får vara max 500 tecken")
  ] = OMIT
  # #967: register/send invoices without booking; booking is a separate step.
  defer_invoice_booking: ZBool = OMIT
  # #523: month-end currency revaluation, reversed the next day.
  fx_revaluation_monthly: ZBool = OMIT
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
  # K3 kapitel 20: capitalise finansiella leasingavtal instead of the 20.29 relief.
  finance_lease_capitalisation: ZBool = OMIT
  bookkeeping_locked_through: Annotated[ZString, regex(ISO_DATE_RE, ISO_DATE_MESSAGE_SV)] | None = None
  auto_lock_period_days: Annotated[ZInt, gt(0)] | None = None
  default_voucher_series: _VoucherSeriesLetter = OMIT
  # Sparse per-source-type voucher series map (partialRecord: a source type may be left out).
  default_voucher_series_per_source_type: Annotated[dict[JournalEntrySourceTypeSchema, _VoucherSeriesLetter], enum_record(JOURNAL_ENTRY_SOURCE_TYPES)] = OMIT
  # Display names per series letter; an empty name clears it and is dropped.
  voucher_series_labels: Annotated[
    dict[_VoucherSeriesLetter, Annotated[ZString, trim(), max_len(40, "Serienamn får vara högst 40 tecken")]],
    transform(_drop_empty_labels),
  ] = OMIT
  ore_rounding: ZBool = OMIT
  invoice_show_ocr: ZBool = OMIT
  invoice_ocr_length_digit: Annotated[
    ZBool,
    Field(
      description="true: the OCR reference on invoices carries Bankgirot's length digit before the check digit (invoice 1042 is paid as 104265, "
      + "not 10421). For a bankgiro whose OCR control at the bank checks the reference's length; such a bankgiro refuses a reference "
      + "without it. Default false."
    ),
  ] = OMIT
  invoice_show_bankgiro: ZBool = OMIT
  invoice_show_plusgiro: ZBool = OMIT
  invoice_show_swish: ZBool = OMIT
  invoice_show_payment_qr: Annotated[ZBool, Field(description="Superseded by invoice_qr_mode: accepted for compatibility, no longer changes the PDF.")] = OMIT
  invoice_qr_mode: Annotated[
    InvoiceQrModeSchema,
    Field(
      description="Payment QR code on the invoice PDF: auto (Swish to private customers when usable, else bank app, else Swish, else the "
      + "payment link), bank_app, swish, payment_link or none. An explicit mode that cannot be printed prints no QR."
    ),
  ] = OMIT
  invoice_show_logo: ZBool = OMIT
  # An article number column on the invoice PDF and the seller's item identifier in the e-invoice (crm#1084).
  invoice_show_article_number: ZBool = OMIT
  invoice_show_company_name: Annotated[
    ZBool,
    Field(description="Superseded by the fixed invoice layout, which always prints the company name in Från and the footer: " + "accepted for compatibility."),
  ] = OMIT
  invoice_company_name_position: Annotated[
    Literal["header", "footer"], Field(description="Superseded by the fixed invoice layout: accepted for compatibility, no longer changes the PDF.")
  ] = OMIT
  invoice_late_fee_text: ZString | None = None
  invoice_credit_terms_text: ZString | None = None
  # The English texts of the two above (crm#1735), printed to customers whose language is en.
  invoice_late_fee_text_en: Annotated[
    ZString | None,
    Field(description="English invoice_late_fee_text, printed on invoices to customers whose language is en. Null or empty prints the Swedish text."),
  ] = None
  invoice_credit_terms_text_en: Annotated[
    ZString | None,
    Field(description="English invoice_credit_terms_text, printed on invoices to customers whose language is en. " + "Null or empty prints the Swedish text."),
  ] = None
  invoice_payment_links_enabled: ZBool = OMIT
  # The ways invoices go out, in the order the editor tries them: a non-empty list of distinct ways; null clears.
  invoice_send_order: Annotated[
    Annotated[list[SendOrderWay], min_len(1), refine_check(_distinct, "Each way may appear once.")] | None,
    Field(
      description="The order invoices are sent in: peppol, kivra, billo, email, each at most once. The invoice editor picks the first way in the "
      + "list that the invoice can use. Null clears the order."
    ),
  ] = None
  invoice_email_texts: InvoiceEmailTextsSchema | None = None
  invoice_email_cc_addresses: InvoiceEmailAddressList | None = None
  invoice_email_bcc_addresses: InvoiceEmailAddressList | None = None
  invoice_email_reply_to: InvoiceEmailAddress | None = None
  invoice_primary_color: Annotated[ZString, regex(INVOICE_COLOR_PATTERN, "Ange en giltig hex-färg (#RRGGBB)")] = OMIT
  invoice_accent_color: Annotated[ZString, regex(INVOICE_COLOR_PATTERN, "Ange en giltig hex-färg (#RRGGBB)")] = OMIT
  invoice_font_family: Literal["Helvetica", "Times-Roman", "Courier", "Source Sans 3", "Source Serif 4", "Custom"] = OMIT
  invoice_header_text: Annotated[ZString, max_len(INVOICE_HEADER_TEXT_MAX_LENGTH)] | None = None
  invoice_footer_text: Annotated[ZString, max_len(INVOICE_FOOTER_TEXT_MAX_LENGTH)] | None = None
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
  # One click on a suggestion books it without a review when the direct-booking policy allows it (accounted#130).
  direct_booking_enabled: ZBool = OMIT
  # An incoming payment naming one open customer invoice books against it on arrival (crm#2226).
  auto_book_customer_payments: ZBool = OMIT
  mileage_enabled: ZBool = OMIT
  sales_orders_enabled: ZBool = OMIT
  quotes_enabled: ZBool = OMIT
  proforma_enabled: ZBool = OMIT
  recurring_invoices_enabled: ZBool = OMIT
  self_billing_enabled: ZBool = OMIT
  # Self-billing on the purchase side (crm#1367): the series' prefix (never ending in a digit), where it continues,
  # and the acceptance clause the document prints (empty = the built-in text).
  self_billing_prefix: Annotated[
    ZString,
    trim(),
    max_len(12),
    regex(r"^[A-Za-z0-9-]*$", "Prefixet får bara innehålla bokstäver, siffror och bindestreck"),
    refine_check(_no_trailing_digit, "Prefixet får inte sluta med en siffra"),
  ] = OMIT
  next_self_billing_number: Annotated[ZInt, gte(1), lte(999_999_999)] = OMIT
  self_billing_acceptance_text: Annotated[Annotated[ZString, trim(), max_len(1000)] | None, empty_as_null()] = OMIT
  preferred_payment_format: Literal["bg_lb", "pain001"] = OMIT
  # Day of month salaries are paid (1-28 so it exists in every month).
  salary_pay_day: Annotated[ZInt, gte(1), lte(28)] = OMIT
  salary_default_bank: Literal["swedbank", "seb", "handelsbanken", "nordea", "other"] | None = None
  salary_net_rounding: ZBool = OMIT
  salary_payslip_show_employer_cost: ZBool = OMIT
  salary_payslip_show_breakdown: ZBool = OMIT
  # Regionalt stöd: employees work at a fast driftställe in a stödområde (FK471/FK476).
  salary_regional_support: ZBool = OMIT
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
