"""Invoice, rot/rut, article, self-billing and recurring schedule schemas of lib/api/schemas.ts."""

from typing import Annotated, Any, Literal

from pydantic import AfterValidator, ConfigDict, Field, WrapValidator, model_validator

from api.bookkeeping.bank_leg import is_cash_ledger
from api.common.api_schemas._shared import (
  SINGLE_SIDED_LINE_MESSAGE,
  AccountNumber,
  InvoiceEmailAddressList,
  InvoiceLinePostingAccount,
  InvoicePostingAccount,
  IsoDate,
  NonNegativeAmount,
  RevenueAccrualAccount,
  Uuid,
  VatRateDecimal,
  VatRatePercent,
  empty_as_undefined,
  is_single_sided_line,
  literal_or,
  validate_accrual_period,
)
from api.common.api_schemas.enums import CurrencySchema, InvoiceDocumentTypeSchema, InvoiceQrModeSchema, QuoteStatusSchema
from api.common.shared_types import INVOICE_QR_MODES
from api.common.whatwg_url import url_protocol
from api.common.zod import (
  OMIT,
  UNDEFINED,
  RefineCtx,
  ZBool,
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
  run_checks,
  transform,
  trim,
  union_branch,
  uuid,
  zod_issue,
  zod_refine,
)
from api.dimensions.service import DimensionsBagSchema
from api.invoices.delivery_address import InvoiceDeliveryAddressSchema
from api.invoices.line_quantity import LINE_QUANTITY_MESSAGES, line_quantity_issue
from api.invoices.service import (
  ARTICLE_HOUSEWORK_TYPE_VALUES,
  DEDUCTION_LINE_ERRORS,
  MAX_INVOICE_EMAIL_COPY_RECIPIENTS,
  PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE,
  DeductionType,
  InvoiceVatTreatmentOverride,
  compute_line_net,
  deduction_line_issues,
  mentions_period_placeholder,
  normalize_housework_type,
)
from api.vat.service import is_assigned_country_code, normalize_country_code

# z.enum(DEDUCTION_TYPES), z.enum(INVOICE_VAT_TREATMENT_OVERRIDES): the owner's aliases.
type DeductionTypeSchema = DeductionType
type InvoiceVatTreatmentOverrideSchema = InvoiceVatTreatmentOverride

_BRF_ORG_NUMBER = regex(r"^(\d{6}-?\d{4}|16\d{10})$", "Ogiltigt organisationsnummer (10 siffror, ev. med bindestreck)").func
_uuid_check = uuid().func


def _or_none(v: Any) -> Any:
  return v or None


def _or_undefined(v: Any) -> Any:
  return v or UNDEFINED


# ── Invoice items ────────────────────────────────────────────────────────────────────────────────────────────


class CreateInvoiceItemSchema(ZodModel):
  # 'text' = free-text or blank spacer row: description only, amounts ignored. Defaults to 'product'.
  line_type: Literal["product", "text"] = OMIT
  description: Annotated[ZString, max_len(2000)]
  quantity: ZNumber
  unit: ZString
  unit_price: ZMoney
  discount_percent: Annotated[ZNumber, gte(0), lte(100)] | None = None
  vat_rate: Annotated[ZNumber, gte(0), lte(100)] = OMIT
  article_id: Uuid | None = None
  # Class 1-3 or interest income (PH 246); class 1-2 and interest accounts only on zero-VAT lines.
  revenue_account: InvoiceLinePostingAccount | None = None
  sales_order_item_id: Uuid | None = None
  # deduction_amount is intentionally not accepted: the API computes it from rot-rut-rules.
  deduction_type: DeductionTypeSchema | None = None
  labor_hours: Annotated[ZNumber, gte(0)] | None = None
  work_type: Annotated[ZString, max_len(64)] | None = None
  housing_designation: Annotated[ZString, max_len(128)] | None = None
  apartment_number: Annotated[ZString, max_len(32)] | None = None
  # Empty string = cleared field -> null.
  brf_org_number: Annotated[ZString, AfterValidator(literal_or(_BRF_ORG_NUMBER)), transform(_or_none)] | None = None
  accrual_period_start: IsoDate | None = None
  accrual_period_end: IsoDate | None = None
  # 29xx is a förutbetald intäkt (months from the invoice on), 17xx an upplupen intäkt (months before it).
  accrual_balance_account: RevenueAccrualAccount | None = None
  dimensions: DimensionsBagSchema = OMIT

  @zod_refine
  def _refine(self) -> "CreateInvoiceItemSchema":
    ctx = RefineCtx()
    validate_accrual_period(self.accrual_period_start, self.accrual_period_end, ctx)
    if self.accrual_period_start or self.accrual_period_end:
      if self.line_type == "text":
        ctx.add("Textrader kan inte periodiseras", ["accrual_period_start"])
      if self.deduction_type:
        ctx.add(
          "Rader med grön teknik kan inte periodiseras" if self.deduction_type == "gron_teknik" else "ROT/RUT-rader kan inte periodiseras",
          ["accrual_period_start"],
        )
      # Net of any line discount: a 100 % rebated row has nothing to defer.
      if compute_line_net(self.quantity, self.unit_price, self.discount_percent) <= 0:
        ctx.add("Endast rader med positivt belopp kan periodiseras", ["accrual_period_start"])
    if self.line_type != "text":
      if len(js_trim(self.description)) == 0:
        ctx.add("Item description is required", ["description"])
      # Zero and negative quantities are allowed, except on a skattereduktion row or (negative) a sales order row.
      quantity_issue = line_quantity_issue(self)
      if quantity_issue:
        ctx.add(LINE_QUANTITY_MESSAGES[quantity_issue], ["quantity"])
      if len(self.unit) == 0:
        ctx.add("Unit is required", ["unit"])
    ctx.done()
    return self


@union_branch
def _iso_or_empty(value: str) -> str:
  if value == "":
    return value
  return regex(r"^\d{4}-\d{2}-\d{2}$", "Expected YYYY-MM-DD").func(value)


# isoDate.or(z.literal('')).transform(v => v || undefined).optional(): '' reads as not sent.
type OptionalIsoDateOrEmpty = Annotated[ZString, AfterValidator(_iso_or_empty), transform(_or_undefined)]


class SetQuoteStatusSchema(ZodModel):
  """POST /invoices/{id}/quote-status."""

  status: QuoteStatusSchema
  valid_until: OptionalIsoDateOrEmpty = OMIT


class ConvertQuotePartSchema(ZodModel):
  """POST /invoices/{id}/convert (crm#1196): the part of a quote to invoice, a percent of its net or a net amount
  (excl. VAT, in the quote's currency). Neither: everything not yet invoiced."""

  model_config = ConfigDict(extra="forbid")

  percent: Annotated[ZNumber, gt(0), lte(100)] = OMIT
  amount: Annotated[ZMoney, gt(0)] = OMIT

  @zod_refine
  def _refine(self) -> "ConvertQuotePartSchema":
    ctx = RefineCtx()
    if not ("percent" not in self.model_fields_set or "amount" not in self.model_fields_set):
      ctx.add("Give percent or amount, not both")
    ctx.done()
    return self


def refine_rot_rut_line_completeness(document_type: str | None, items: list[Any], ctx: RefineCtx) -> None:
  """Skattereduktion claim completeness at the invoice level: only real invoices book a deduction."""
  if document_type and document_type != "invoice":
    return
  for issue in deduction_line_issues(items):
    ctx.add(DEDUCTION_LINE_ERRORS[issue.code], ["items", issue.index, issue.field])


def _delivery_country(value: str) -> str:
  normalized = normalize_country_code(value)
  if not is_assigned_country_code(normalized):
    raise zod_issue("custom", "delivery_country must be an assigned ISO 3166-1 alpha-2 country code")
  return normalized  # type: ignore[return-value]


type DeliveryCountry = Annotated[ZString, regex(r"^[A-Za-z]{2}$", "delivery_country must be an ISO 3166-1 alpha-2 code"), AfterValidator(_delivery_country)]


class InvoiceVatOverrideShape(ZodModel):
  """Per-invoice VAT treatment (#2906), the pair the invoice schemas spread in: omitted = the customer decides
  (create) or the draft keeps what it has (edit); null clears; sending either replaces both."""

  vat_treatment: InvoiceVatTreatmentOverrideSchema | None = None
  delivery_country: DeliveryCountry | None = None


def _unique_rates(entries: list[Any]) -> list[Any]:
  """uniqueRates: one entry per VAT rate in vat_breakdown."""
  ctx = RefineCtx()
  seen: list[Any] = []
  for index, entry in enumerate(entries):
    rate = entry.vat_rate
    if any(rate == other for other in seen):
      ctx.add("Each VAT rate may appear once in vat_breakdown", [index, "vat_rate"])
    seen.append(rate)
  ctx.done()
  return entries


class _SupplierVatBreakdownEntry(ZodModel):
  model_config = ConfigDict(extra="forbid")

  vat_rate: VatRateDecimal
  vat_amount: ZMoney


class _SelfBilledVatBreakdownEntry(ZodModel):
  model_config = ConfigDict(extra="forbid")

  vat_rate: VatRatePercent
  vat_amount: ZMoney


# The VAT per rate a received document states (lib/vat/document-vat.ts): supplier invoices carry fractions (0.25),
# self-billed sales percent (25).
type SupplierVatBreakdownSchema = Annotated[list[_SupplierVatBreakdownEntry], min_len(1), max_len(4), AfterValidator(_unique_rates)]
type SelfBilledVatBreakdownSchema = Annotated[list[_SelfBilledVatBreakdownEntry], min_len(1), max_len(4), AfterValidator(_unique_rates)]


def _is_https_url(value: str) -> bool:
  """new URL(v).protocol === 'https:' (false where new URL throws)."""
  return url_protocol(value) == "https:"


@union_branch
def _payment_link(value: str) -> str:
  if value == "":
    return value
  return run_checks(value, max_len(2048), refine(_is_https_url, "Ogiltig betalningslänk (måste vara en https-adress)"))


@union_branch
def _external_invoice_number(value: str) -> str:
  if value == "":
    return value
  return run_checks(value, min_len(1), max_len(64))


@union_branch
def _uuid_or_empty(value: str) -> str:
  return literal_or(_uuid_check)(value)


# CreateInvoiceBaseSchema in three parts so that save_as_draft keeps its place in the key order (a model's fields
# come in reverse MRO order): the fields before it, save_as_draft, and the fields after it. UpdateInvoiceSchema is
# the same without the middle part (its .omit).
class _InvoiceHeaderFields(ZodModel):
  customer_id: Uuid
  invoice_date: IsoDate
  due_date: IsoDate
  delivery_date: OptionalIsoDateOrEmpty = OMIT
  currency: CurrencySchema
  document_type: InvoiceDocumentTypeSchema = OMIT
  # Quotes only: required when document_type is 'quote' (refine_quote_fields).
  valid_until: OptionalIsoDateOrEmpty = OMIT
  your_reference: ZString = OMIT
  our_reference: ZString = OMIT
  invoice_marking: Annotated[ZString, max_len(200)] = OMIT
  # Leveransadress (crm#1547): omitted leaves a draft's address alone; null or {} clears it.
  delivery_address: InvoiceDeliveryAddressSchema | None = None
  notes: ZString = OMIT
  payment_link_url: Annotated[ZString, AfterValidator(_payment_link), transform(_or_undefined)] = OMIT
  payment_link_auto: ZBool = OMIT
  qr_mode: InvoiceQrModeSchema | None = None
  deduction_personnummer: Annotated[ZString, max_len(20)] = OMIT
  deduction_housing_designation: Annotated[ZString, max_len(128)] = OMIT
  deduction_apartment_number: Annotated[ZString, max_len(25)] = OMIT
  deduction_brf_org_number: Annotated[ZString, AfterValidator(literal_or(_BRF_ORG_NUMBER)), transform(_or_undefined)] = OMIT


class _InvoiceSaveAsDraft(ZodModel):
  # Save as an unnumbered draft: no F-series number and no invoice.created event until finalized.
  save_as_draft: ZBool = OMIT


class _InvoiceTailFields(ZodModel):
  ore_rounding: ZBool = OMIT
  default_dimensions: DimensionsBagSchema = OMIT
  is_self_billed: ZBool = OMIT
  external_invoice_number: Annotated[ZString, AfterValidator(_external_invoice_number), transform(_or_undefined)] = OMIT
  self_billing_agreement_ref: Annotated[ZString, max_len(128), transform(_or_undefined)] = OMIT
  received_date: OptionalIsoDateOrEmpty = OMIT


class _InvoiceVatBreakdown(ZodModel):
  # Self-billed sales only: the VAT per rate the customer's document states.
  vat_breakdown: SelfBilledVatBreakdownSchema = OMIT


class _InvoiceItemFields(ZodModel):
  payment_cash_account_id: Annotated[ZString, AfterValidator(_uuid_or_empty), transform(_or_none)] | None = None
  # InvoiceVatOverrideShape: omitted = the customer decides (create) or unchanged (edit); null clears.
  vat_treatment: InvoiceVatTreatmentOverrideSchema | None = None
  delivery_country: DeliveryCountry | None = None
  items: Annotated[list[CreateInvoiceItemSchema], min_len(1, "At least one item is required")]


def refine_quote_fields(document_type: str | None, valid_until: str | None, ctx: RefineCtx) -> None:
  """A quote must say how long it is valid."""
  if document_type == "quote" and not valid_until:
    ctx.add("Giltig till (valid_until) krävs för en offert.", ["valid_until"])


class _InvoiceRefinements(ZodModel):
  @zod_refine
  def _refine(self) -> Any:
    invoice: Any = self
    ctx = RefineCtx()
    refine_rot_rut_line_completeness(invoice.document_type, invoice.items, ctx)
    refine_quote_fields(invoice.document_type, invoice.valid_until, ctx)
    ctx.done()
    return self


class CreateInvoiceSchema(_InvoiceItemFields, _InvoiceVatBreakdown, _InvoiceTailFields, _InvoiceSaveAsDraft, _InvoiceHeaderFields, _InvoiceRefinements):
  pass


class UpdateInvoiceSchema(_InvoiceItemFields, _InvoiceTailFields, _InvoiceHeaderFields, _InvoiceRefinements):
  """Edit an existing DRAFT invoice in place: CreateInvoiceSchema minus save_as_draft and vat_breakdown."""


class CreateCreditNoteSchema(ZodModel):
  credited_invoice_id: Uuid
  reason: ZString = OMIT


# ── Preview ──────────────────────────────────────────────────────────────────────────────────────────────────


@union_branch
def _sane_or_empty(value: str) -> str:
  if value == "":
    return value
  from api.common.invariants.iso_date import SANE_DATE_MESSAGE, is_sane_date_string

  if not is_sane_date_string(value):
    raise zod_issue("custom", SANE_DATE_MESSAGE)
  return value


# saneIsoDate.or('').nullish().transform(v => v || null): absent, null and '' all read as null.
type PreviewDate = Annotated[ZString, AfterValidator(_sane_or_empty), transform(_or_none)] | None


def _zero_if_none(value: Any) -> Any:
  return 0 if value is None else value


def _uuid_or_null(value: Any) -> Any:
  if not value:
    return None
  try:
    _uuid_check(value)
  except Exception:
    return None
  return value


def _none() -> None:
  return None


class PreviewInvoiceItemSchema(ZodModel):
  """One row of the invoice editor's live preview: CreateInvoiceItemSchema without its completeness rules."""

  line_type: Literal["product", "text"] = OMIT
  description: Annotated[ZString, max_len(2000)] | None = Field(default="")
  quantity: ZNumber | None = Field(default=0)
  unit: Annotated[ZString, max_len(64)] | None = Field(default="")
  # Field-level, so the default is an amount when the parse converts amounts (a model transform runs after that).
  unit_price: Annotated[ZMoney | None, transform(_zero_if_none)] = Field(default=0)
  discount_percent: Annotated[ZNumber, gte(0), lte(100)] | None = None
  vat_rate: Annotated[ZNumber, gte(0), lte(100)] | None = None
  # The article link, for the article number column (crm#1084): anything but a uuid previews as a line without one.
  article_id: Annotated[ZString, max_len(64)] | None = Field(default_factory=_none)
  deduction_type: DeductionTypeSchema | None = None
  labor_hours: Annotated[ZNumber, gte(0)] | None = None
  work_type: Annotated[ZString, max_len(64)] | None = None
  housing_designation: Annotated[ZString, max_len(128)] | None = None
  apartment_number: Annotated[ZString, max_len(32)] | None = None
  brf_org_number: Annotated[ZString, max_len(32)] | None = None

  @model_validator(mode="after")
  def _defaults(self) -> "PreviewInvoiceItemSchema":
    # .nullish().transform(v => v ?? default): an explicit null reads as the default too.
    for name, default in (("description", ""), ("quantity", 0), ("unit", "")):
      if getattr(self, name) is None:
        object.__setattr__(self, name, default)
    object.__setattr__(self, "article_id", _uuid_or_null(self.article_id))
    return self


def _qr_mode_or_empty(value: Any) -> Any:
  if value == "" or (isinstance(value, str) and value in INVOICE_QR_MODES):
    return value or None
  raise zod_issue("invalid_union", "Invalid input")


class InvoicePreviewSchema(ZodModel):
  """POST /invoices/preview-pdf: the editor's draft as it is now, rendered without being saved."""

  customer_id: Annotated[ZString, AfterValidator(_uuid_or_empty), transform(_or_none)] | None = Field(default_factory=_none)
  credited_invoice_id: Uuid | None = None
  document_type: InvoiceDocumentTypeSchema = OMIT
  invoice_number: Annotated[ZString, max_len(64)] | None = None
  invoice_date: PreviewDate = Field(default_factory=_none)
  due_date: PreviewDate = Field(default_factory=_none)
  delivery_date: PreviewDate = Field(default_factory=_none)
  valid_until: PreviewDate = Field(default_factory=_none)
  currency: CurrencySchema = OMIT
  your_reference: Annotated[ZString, max_len(500)] | None = None
  our_reference: Annotated[ZString, max_len(500)] | None = None
  invoice_marking: Annotated[ZString, max_len(200)] | None = None
  # The write path's shape: half-filled parts are fine, '' is not set.
  delivery_address: InvoiceDeliveryAddressSchema | None = None
  notes: Annotated[ZString, max_len(10000)] | None = None
  payment_link_url: Annotated[ZString, max_len(2048)] | None = None
  payment_cash_account_id: Annotated[ZString, AfterValidator(_uuid_or_empty), transform(_or_none)] | None = Field(default_factory=_none)
  qr_mode: Annotated[Any, AfterValidator(_qr_mode_or_empty)] | None = Field(default_factory=_none)
  ore_rounding: ZBool | None = None
  vat_treatment: InvoiceVatTreatmentOverrideSchema | None = None
  delivery_country: DeliveryCountry | None = None
  # A räntefaktura draft (is_late_interest_invoice): no late-payment terms on its PDF.
  is_late_interest_invoice: ZBool = OMIT
  deduction_personnummer: Annotated[ZString, max_len(20)] | None = None
  deduction_housing_designation: Annotated[ZString, max_len(128)] | None = None
  deduction_apartment_number: Annotated[ZString, max_len(25)] | None = None
  deduction_brf_org_number: Annotated[ZString, max_len(32)] | None = None
  items: Annotated[list[PreviewInvoiceItemSchema], max_len(1000)] = Field(default_factory=list)


INVOICE_EMAIL_SUBJECT_MAX_LENGTH = 200
INVOICE_EMAIL_BODY_MAX_LENGTH = 5000


class InvoiceEmailOverrideShape(ZodModel):
  """InvoiceEmailOverrideShape: this send's own email subject and message (never stored on the invoice)."""

  email_subject: Annotated[ZString, max_len(INVOICE_EMAIL_SUBJECT_MAX_LENGTH)] | None = None
  email_body: Annotated[ZString, max_len(INVOICE_EMAIL_BODY_MAX_LENGTH)] | None = None


class InvoiceEmailPreviewSchema(InvoiceEmailOverrideShape, InvoicePreviewSchema):
  """POST /invoices/preview-email: the preview draft plus this send's own texts."""


# ── Rot/rut begäran om utbetalning ───────────────────────────────────────────────────────────────────────────


class RotRutPayoutFileSchema(ZodModel):
  # rot and rut make the HUS file, gron_teknik the grön teknik Begaran file.
  deduction_type: DeductionTypeSchema
  invoice_ids: Annotated[list[Uuid], min_len(1), max_len(500)]
  name: Annotated[ZString, min_len(1), max_len(16)] = OMIT


class RotRutRequestPatchSchema(ZodModel):
  status: Literal["submitted", "paid", "partially_paid", "rejected", "cancelled"]
  decided_total: NonNegativeAmount = OMIT


class RotRutSettleSchema(ZodModel):
  payment_date: IsoDate
  amount: Annotated[ZMoney, gt(0)] = OMIT
  bank_account: Annotated[ZString, regex(r"^19\d{2}$", "Bankkontot måste vara ett BAS 19xx-konto")] = OMIT


class RotRutReclaimSchema(ZodModel):
  booking_date: IsoDate


class RotRutLinkVoucherSchema(ZodModel):
  journal_entry_id: Uuid
  request_ids: Annotated[list[Uuid], max_len(10)] = OMIT
  dry_run: ZBool = OMIT


class _BeslutArende(ZodModel):
  personnummer: Annotated[ZString, regex(r"^\d{12}$")]
  fakturanummer: Annotated[ZString, max_len(20)] = OMIT
  godkantBelopp: Annotated[ZInt, gte(0)]


class _Beslut(ZodModel):
  namn: Annotated[ZString, min_len(1)]
  referensnummer: Annotated[ZString, regex(r"^\d{11}(-\d+)?$")]
  arenden: list[_BeslutArende]


class RotRutBeslutFileSchema(ZodModel):
  """The beslutsfil JSON downloaded from Skatteverkets rot/rut e-tjänst (lib/invoices/rot-rut-beslut-file.ts at the
  pin, which lib/api/schemas.ts re-exports)."""

  version: ZString
  utforare: Annotated[ZString, regex(r"^\d{10,12}$")]
  beslut: Annotated[list[_Beslut], min_len(1)]


# ── Articles ─────────────────────────────────────────────────────────────────────────────────────────────────

type ArticleTypeSchema = Literal["vara", "tjanst"]


def _housework_type(value: str | None) -> Any:
  if value is None:
    return value
  if js_trim(value) == "":
    return None
  normalized = normalize_housework_type(value)
  if not normalized:
    raise zod_issue("custom", f"Ogiltig arbetstyp för skattereduktion. Tillåtna värden: {', '.join(ARTICLE_HOUSEWORK_TYPE_VALUES)}")
  return normalized


# articles.housework_type: an arbetstypskod or the bare kind ROT / RUT, stored upper-case; '' clears to null.
type HouseworkTypeSchema = Annotated[ZString, max_len(64), AfterValidator(_housework_type)] | None


def _article_currency(value: Any, handler: Any) -> Any:
  """z.preprocess: null is not sent; a string is trimmed and upper-cased ('eur' is EUR) and blank is not sent."""
  if value is None:
    return UNDEFINED
  if isinstance(value, str):
    value = js_trim(value).upper()
    if js_trim(value) == "":
      return UNDEFINED
  return handler(value)


# One rule set for every article door: '' (and a null currency) for unit or currency means "not sent".
type _ArticleUnit = Annotated[ZString, trim(), min_len(1), max_len(32), empty_as_undefined()]
type _ArticleCurrency = Annotated[CurrencySchema, WrapValidator(_article_currency)]


class _ArticleFields(ZodModel):
  name: Annotated[ZString, trim(), min_len(1, "Article name is required"), max_len(200)]
  type: ArticleTypeSchema = OMIT
  unit: _ArticleUnit = OMIT
  price_excl_vat: NonNegativeAmount
  vat_rate: VatRatePercent = OMIT
  currency: _ArticleCurrency = OMIT
  revenue_account: InvoicePostingAccount | None = None
  cost_price: NonNegativeAmount | None = None
  ean: Annotated[ZString, max_len(32)] | None = None
  housework_type: HouseworkTypeSchema = None
  name_en: Annotated[ZString, max_len(200)] | None = None
  notes: Annotated[ZString, max_len(2000)] | None = None
  article_number: Annotated[ZString, max_len(64)] | None = None


class CreateArticleSchema(_ArticleFields):
  pass


class UpdateArticleSchema(ZodModel):
  """CreateArticleSchema.partial() plus the soft-delete flag."""

  name: Annotated[ZString, trim(), min_len(1, "Article name is required"), max_len(200)] = OMIT
  type: ArticleTypeSchema = OMIT
  unit: _ArticleUnit = OMIT
  price_excl_vat: NonNegativeAmount = OMIT
  vat_rate: VatRatePercent = OMIT
  currency: _ArticleCurrency = OMIT
  revenue_account: InvoicePostingAccount | None = None
  cost_price: NonNegativeAmount | None = None
  ean: Annotated[ZString, max_len(32)] | None = None
  housework_type: HouseworkTypeSchema = None
  name_en: Annotated[ZString, max_len(200)] | None = None
  notes: Annotated[ZString, max_len(2000)] | None = None
  article_number: Annotated[ZString, max_len(64)] | None = None
  active: ZBool = OMIT


# ── Self-billing received (mottagen självfaktura, ML 17 kap 15§) ─────────────────────────────────────────────


class SelfBillingInvoiceItemSchema(ZodModel):
  description: Annotated[ZString, min_len(1, "Item description is required")]
  quantity: Annotated[ZNumber, gt(0, "Quantity must be positive")]
  unit: Annotated[ZString, min_len(1, "Unit is required")] = "st"
  unit_price: ZMoney
  vat_rate: VatRatePercent = OMIT


class CreateSelfBillingInvoiceSchema(ZodModel):
  customer_id: Uuid
  # The VAT per rate the customer's document states (percent rates, like the items). Omitted: the VAT on the summed
  # base per rate (crm#1367).
  vat_breakdown: SelfBilledVatBreakdownSchema = OMIT
  external_invoice_number: Annotated[ZString, min_len(1, "External invoice number is required"), max_len(64)]
  self_billing_agreement_ref: Annotated[ZString, max_len(128)] = OMIT
  invoice_date: IsoDate
  received_date: IsoDate
  due_date: IsoDate
  currency: CurrencySchema
  notes: ZString = OMIT
  items: Annotated[list[SelfBillingInvoiceItemSchema], min_len(1, "At least one item is required")]


# ── Recurring invoice schedules ──────────────────────────────────────────────────────────────────────────────


class RecurringScheduleItemSchema(ZodModel):
  line_type: Literal["product", "text"] = OMIT
  description: Annotated[ZString, max_len(2000)]
  quantity: ZNumber
  unit: ZString = "st"
  unit_price: ZMoney
  # Swedish VAT rates per ML 17 kap 24§ p.9; null = the customer's default rate.
  vat_rate: VatRatePercent | None = None
  dimensions: DimensionsBagSchema = OMIT
  # Article the line was picked from (accounted#52); ignored on text rows.
  article_id: Uuid | None = None

  @zod_refine
  def _refine(self) -> "RecurringScheduleItemSchema":
    if self.line_type == "text":
      return self
    ctx = RefineCtx()
    if len(js_trim(self.description)) == 0:
      ctx.add("Item description is required", ["description"])
    if self.quantity <= 0:
      ctx.add("Quantity must be positive", ["quantity"])
    if len(js_trim(self.unit)) == 0:
      ctx.add("Unit is required", ["unit"])
    ctx.done()
    return self


def require_billable_recurring_line(items: list[Any] | None, ctx: RefineCtx) -> None:
  """A schedule needs something to bill: text rows alone make an empty invoice."""
  if items is not None and not any(item.line_type != "text" for item in items):
    ctx.add("At least one billable (non-text) line is required", ["items"])


class CreateRecurringScheduleObjectSchema(ZodModel):
  customer_id: Uuid
  name: Annotated[ZString, min_len(1, "Schedule name is required"), max_len(200)]
  day_of_month: Annotated[ZInt, gte(1), lte(31)]
  interval_months: Annotated[ZInt, gte(1), lte(12)] = 1
  send_hour: Annotated[ZInt, gte(0), lte(23)] = 8
  payment_terms_days: Annotated[ZInt, gte(0), lte(90)] = 30
  currency: CurrencySchema = "SEK"
  your_reference: ZString = OMIT
  our_reference: ZString = OMIT
  notes: ZString = OMIT
  auto_send: ZBool = False
  default_dimensions: DimensionsBagSchema = OMIT
  start_date: IsoDate = OMIT
  period_start: IsoDate | None = None
  items: Annotated[list[RecurringScheduleItemSchema], min_len(1, "At least one item is required")]


def refine_create_recurring_schedule(data: CreateRecurringScheduleObjectSchema, ctx: RefineCtx) -> None:
  require_billable_recurring_line(data.items, ctx)
  if not data.period_start and mentions_period_placeholder([data.notes, *(item.description for item in data.items)]):
    ctx.add(PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE, ["period_start"])


class CreateRecurringScheduleSchema(CreateRecurringScheduleObjectSchema):
  @zod_refine
  def _refine(self) -> "CreateRecurringScheduleSchema":
    ctx = RefineCtx()
    refine_create_recurring_schedule(self, ctx)
    ctx.done()
    return self


class UpdateRecurringScheduleObjectSchema(ZodModel):
  customer_id: Uuid = OMIT
  name: Annotated[ZString, min_len(1), max_len(200)] = OMIT
  day_of_month: Annotated[ZInt, gte(1), lte(31)] = OMIT
  interval_months: Annotated[ZInt, gte(1), lte(12)] = OMIT
  send_hour: Annotated[ZInt, gte(0), lte(23)] = OMIT
  payment_terms_days: Annotated[ZInt, gte(0), lte(90)] = OMIT
  currency: CurrencySchema = OMIT
  your_reference: ZString | None = None
  our_reference: ZString | None = None
  notes: ZString | None = None
  auto_send: ZBool = OMIT
  status: Literal["active", "paused"] = OMIT
  next_run_date: IsoDate = OMIT
  default_dimensions: DimensionsBagSchema = OMIT
  period_start: IsoDate | None = None
  items: Annotated[list[RecurringScheduleItemSchema], min_len(1)] = OMIT


def refine_update_recurring_schedule(data: UpdateRecurringScheduleObjectSchema, ctx: RefineCtx) -> None:
  require_billable_recurring_line(data.items if "items" in data.model_fields_set else None, ctx)


class UpdateRecurringScheduleSchema(UpdateRecurringScheduleObjectSchema):
  @zod_refine
  def _refine(self) -> "UpdateRecurringScheduleSchema":
    ctx = RefineCtx()
    refine_update_recurring_schedule(self, ctx)
    ctx.done()
    return self


# ── Payments, issuance and send ──────────────────────────────────────────────────────────────────────────────


class _PaymentLine(ZodModel):
  account_number: AccountNumber
  debit_amount: NonNegativeAmount = 0
  credit_amount: NonNegativeAmount = 0
  line_description: ZString = OMIT
  dimensions: DimensionsBagSchema = OMIT


class MarkInvoicePaidLineSchema(_PaymentLine):
  @zod_refine
  def _single_side(self) -> "MarkInvoicePaidLineSchema":
    ctx = RefineCtx()
    if not is_single_sided_line(self):
      ctx.add(SINGLE_SIDED_LINE_MESSAGE)
    ctx.done()
    return self


class MarkInvoicePaidSchema(ZodModel):
  payment_date: IsoDate = OMIT
  exchange_rate_difference: ZMoney = OMIT
  notes: ZString = OMIT
  lines: Annotated[list[MarkInvoicePaidLineSchema], min_len(2)] = OMIT
  # Bypass the duplicate-payment guard after the user reviewed the candidates.
  force: ZBool = OMIT
  # crm#1823: the 19xx account the payment landed on, when it is not the one the invoice asked to be paid to.
  payment_account: Annotated[AccountNumber, refine(is_cash_ledger, "Betalkontot måste vara ett 19xx-konto (kassa, bank eller Swish)")] = OMIT

  @zod_refine
  def _refine(self) -> "MarkInvoicePaidSchema":
    ctx = RefineCtx()
    if self.payment_account and self.lines:
      ctx.add("payment_account and lines are not sent together: custom lines carry their own accounts", ["payment_account"])
    ctx.done()
    return self


class MarkInvoiceSentSchema(ZodModel):
  # User-edited issuance lines; the single-side rule is parseCustomIssuanceLines' (see the TS for why).
  lines: Annotated[list[_PaymentLine], min_len(2)] = OMIT


class _PaidAtIssue(ZodModel):
  # A 19xx cash or bank account, 1686, or an account a webshop store books a payment method to (decided by
  # issueAndBookInvoice, INVOICE_PAID_AT_ISSUE_ACCOUNT_NOT_ALLOWED).
  account_number: AccountNumber


class MarkInvoiceSentPaidAtIssueSchema(ZodModel):
  """The kontantfaktura (crm#1281): mark-sent only, never on MarkInvoiceSentSchema (the send route extends it)."""

  paid_at_issue: _PaidAtIssue = OMIT


class InvoicesBulkBookSchema(ZodModel):
  ids: Annotated[list[Uuid], min_len(1), max_len(200)]


class _SendInvoiceCopies(ZodModel):
  additional_cc: InvoiceEmailAddressList = OMIT
  additional_bcc: InvoiceEmailAddressList = OMIT


class SendInvoiceSchema(InvoiceEmailOverrideShape, _SendInvoiceCopies, MarkInvoiceSentSchema):
  @zod_refine
  def _refine(self) -> "SendInvoiceSchema":
    ctx = RefineCtx()
    if len(self.additional_cc or []) + len(self.additional_bcc or []) > MAX_INVOICE_EMAIL_COPY_RECIPIENTS:
      ctx.add(f"Högst {MAX_INVOICE_EMAIL_COPY_RECIPIENTS} extra kopiemottagare är tillåtna totalt", ["additional_cc"])
    ctx.done()
    return self


class LinkInvoiceAttachmentsSchema(ZodModel):
  """POST /invoices/{id}/attachments: attach archived documents to a draft invoice (MAX_INVOICE_ATTACHMENTS)."""

  document_ids: Annotated[list[Uuid], min_len(1), max_len(10)]


class UncreditInvoiceSchema(ZodModel):
  """POST /invoices/{id}/uncredit: Ångra kreditering. attest_not_delivered is the person's word that a credit note
  marked as sent never reached the customer."""

  dry_run: ZBool = OMIT
  attest_not_delivered: ZBool = OMIT
