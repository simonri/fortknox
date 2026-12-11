"""Transaction, webshop order and matching schemas of lib/api/schemas.ts."""

from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from api.bookkeeping.customer_receivable_lines import CUSTOMER_RECEIVABLE_DESCRIPTION_MAX, is_customer_receivable_account
from api.bookkeeping.overpayment import CUSTOMER_ADVANCE_ACCOUNT
from api.bookkeeping.payment_fee import PAYMENT_FEE_ACCOUNT
from api.bookkeeping.payout_fee_lines import MAX_PAYOUT_FEES, PAYOUT_FEE_DESCRIPTION_MAX, is_payout_fee_account, payout_fee_total, payout_fees_within_invoices
from api.bookkeeping.supplier_debt_lines import SUPPLIER_DEBT_DESCRIPTION_MAX, is_supplier_debt_account
from api.cash_accounts.card_ledger import CASH_OR_CARD_LEDGER_PATTERN
from api.common.api_schemas._shared import (
  SINGLE_SIDED_LINE_MESSAGE,
  UNDEFINED,
  AccountNumber,
  ExchangeRate,
  IsoDate,
  NonNegativeAmount,
  SaneIsoDate,
  Uuid,
  empty_as_null,
  is_single_sided_line,
)
from api.common.api_schemas.enums import CurrencySchema, TransactionCategorySchema, VatTreatmentSchema
from api.common.api_schemas.journal import AcknowledgedWarningsSchema, CreateJournalEntryLineSchema
from api.common.api_schemas.purchasing import CreateSupplierInvoiceSchema
from api.common.zod import (
  OMIT,
  RefineCtx,
  TypeMessage,
  ZBool,
  ZCoerceInt,
  ZMoney,
  ZNumber,
  ZodModel,
  ZString,
  gt,
  gte,
  lte,
  max_len,
  min_len,
  refine,
  regex,
  transform,
  trim,
  zod_refine,
)
from api.common.zod import email as email_format
from api.dimensions.service import DimensionsBagSchema
from api.documents.remove_items import MAX_INBOX_ITEMS_PER_REMOVAL
from api.money import ORE_ROUNDING_ACCOUNT, to_double
from api.reconciliation.limits import MAX_BANK_ROW_SPLIT
from api.supplier_invoices.purchase_categories import PurchaseCategoryCode

_VOUCHER_SERIES = regex(r"^[A-Z]$", "Verifikationsserie måste vara en bokstav A-Z")
_FORCE_NEEDS_EXPECTED = "expected_duplicate_transaction_id or expected_duplicate_journal_entry_id is required when force=true"


def _undefined_if_none(value: Any) -> Any:
  return UNDEFINED if value is None else value


class CreateTransactionSchema(ZodModel):
  """Manual bank-transaction creation (the "Lägg till transaktion" form)."""

  date: SaneIsoDate
  description: Annotated[ZString, min_len(1, "Description is required"), max_len(500)]
  amount: Annotated[ZMoney, refine(lambda n: n != 0, "Amount must not be zero")]
  currency: CurrencySchema
  category: TransactionCategorySchema = OMIT
  notes: Annotated[ZString, max_len(2000)] = OMIT


class CategorizeTransactionSchema(ZodModel):
  is_business: ZBool
  category: TransactionCategorySchema = OMIT
  template_id: ZString = OMIT
  vat_treatment: VatTreatmentSchema = OMIT
  # Basis box of a reverse-charge purchase booked by category or account (ruta 20, 21 or 22); only with
  # vat_treatment 'reverse_charge'.
  reverse_charge_kind: Literal["eu_goods", "eu_services", "non_eu_services"] = OMIT
  # The underlag's actual moms, in the transaction's currency.
  vat_amount: Annotated[ZMoney, gt(0)] = OMIT
  account_override: AccountNumber = OMIT
  counterparty_template_id: Uuid = OMIT
  dimensions: DimensionsBagSchema = OMIT
  user_description: Annotated[ZString, max_len(500)] = OMIT
  inbox_item_id: Uuid = OMIT
  # The stable id of the suggestion the booking started from, recorded in suggestion_log.
  proposal_id: Annotated[ZString, min_len(1), max_len(200)] = OMIT
  confirm_no_match: ZBool = OMIT
  # The caller's word that the VAT on the underlag is foreign VAT charged in error (crm#1765).
  confirm_foreign_seller_vat: ZBool = OMIT
  # Booking-time duplicate guard (TRANSACTION_BOOK_POSSIBLE_DUPLICATE), bound to the reviewed candidate.
  force: ZBool = OMIT
  expected_duplicate_transaction_id: Uuid = OMIT
  expected_duplicate_journal_entry_id: Uuid = OMIT

  @zod_refine
  def _refine(self) -> "CategorizeTransactionSchema":
    ctx = RefineCtx()
    if self.force and not self.expected_duplicate_transaction_id and not self.expected_duplicate_journal_entry_id:
      ctx.add(_FORCE_NEEDS_EXPECTED, ["expected_duplicate_journal_entry_id"])
    if self.reverse_charge_kind and self.vat_treatment != "reverse_charge":
      ctx.add("reverse_charge_kind is only valid with vat_treatment 'reverse_charge'", ["reverse_charge_kind"])
    ctx.done()
    return self


class DashboardCategorizeSchema(CategorizeTransactionSchema):
  """POST /transactions/{id}/categorize, the dashboard's door: the v1 body plus whether the person saw the booking's
  review (false is the row's one click), a bulk selection, and the answer to TX_CATEGORIZE_VAT_PERIOD_FILED."""

  review_shown: ZBool = OMIT
  in_bulk: ZBool = OMIT
  confirm_filed_vat_period: ZBool = OMIT


class _ProposalPreviewBooking(ZodModel):
  model_config = ConfigDict(extra="forbid")

  transaction_id: Uuid
  booking: CategorizeTransactionSchema


class _ProposalPreviewTemplate(ZodModel):
  model_config = ConfigDict(extra="forbid")

  amount: Annotated[ZMoney, gt(0), lte(1_000_000_000)]
  template_id: Annotated[ZString, min_len(1), max_len(100)]


class _ProposalPreviewPairLines(ZodModel):
  model_config = ConfigDict(extra="forbid")

  debit_account: AccountNumber
  credit_account: AccountNumber
  vat_treatment: VatTreatmentSchema | None
  reverse_charge_supplier_type: Literal["eu_business", "non_eu_business", "swedish_business"] = OMIT


class _ProposalPreviewPair(ZodModel):
  model_config = ConfigDict(extra="forbid")

  amount: Annotated[ZMoney, gt(0), lte(1_000_000_000)]
  pair: _ProposalPreviewPairLines


# POST /bookkeeping/proposal-preview: a bank row's categorize body, a catalog template on a typed total, or one
# cost/liability pair booked as money out (an utlägg's omvänd skattskyldighet).
type ProposalPreviewSchema = _ProposalPreviewBooking | _ProposalPreviewTemplate | _ProposalPreviewPair


class BookTransactionSchema(ZodModel):
  fiscal_period_id: Uuid
  entry_date: IsoDate
  description: Annotated[ZString, min_len(1, "Description is required")]
  lines: Annotated[list[CreateJournalEntryLineSchema], min_len(1, "At least one line is required")]
  voucher_series: Annotated[ZString, _VOUCHER_SERIES] = OMIT
  force: ZBool = OMIT
  expected_duplicate_transaction_id: Uuid = OMIT
  expected_duplicate_journal_entry_id: Uuid = OMIT
  # Booking-time warnings on the typed lines (AcknowledgedWarningsSchema).
  acknowledged_warnings: AcknowledgedWarningsSchema = OMIT

  @zod_refine
  def _refine(self) -> "BookTransactionSchema":
    ctx = RefineCtx()
    if self.force and not self.expected_duplicate_transaction_id and not self.expected_duplicate_journal_entry_id:
      ctx.add(_FORCE_NEEDS_EXPECTED, ["expected_duplicate_journal_entry_id"])
    ctx.done()
    return self


# ── Webshop orders (Orders page) ─────────────────────────────────────────────────────────────────────────────

type WebshopPlatformSchema = Literal["woocommerce", "shopify", "zettle", "kustom"]


class WebshopOrdersListQuerySchema(ZodModel):
  platform: WebshopPlatformSchema = OMIT
  store_scope: Annotated[ZString, max_len(255)] = OMIT
  status: Annotated[ZString, max_len(64)] = OMIT
  row_type: Literal["order", "refund"] = OMIT
  paid: Literal["paid", "unpaid"] = OMIT
  booked: Literal["booked", "unbooked"] = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(200)] = OMIT
  offset: Annotated[ZCoerceInt, gte(0)] = OMIT


class OssUnderlagQuerySchema(ZodModel):
  """A calendar quarter of the OSS underlag; the OSS scheme started 1 July 2021."""

  year: Annotated[ZCoerceInt, gte(2021), lte(2100)]
  quarter: Annotated[ZCoerceInt, gte(1), lte(4)]


class BookWebshopOrderSchema(ZodModel):
  fiscal_period_id: Uuid
  entry_date: IsoDate
  description: Annotated[ZString, min_len(1, "Description is required"), max_len(500)]
  lines: Annotated[list[CreateJournalEntryLineSchema], min_len(2, "At least two lines are required")]
  voucher_series: Annotated[ZString, _VOUCHER_SERIES] = OMIT
  notes: Annotated[ZString, max_len(2000)] = OMIT


# Revenue account for the bulk revenue template: class 3 only, and never 3740 (öresavrundning).
type _WebshopRevenueAccount = Annotated[
  AccountNumber,
  refine(lambda n: n.startswith("3"), "Intäktskontot måste vara ett konto i klass 3 (3000-3999)"),
  refine(lambda n: n != "3740", "Öresavrundningskontot 3740 kan inte användas som intäktskonto"),
]


class _RevenueAccounts(ZodModel):
  model_config = ConfigDict(extra="forbid")

  rate_25: _WebshopRevenueAccount = Field(default=OMIT, alias="25")
  rate_12: _WebshopRevenueAccount = Field(default=OMIT, alias="12")
  rate_6: _WebshopRevenueAccount = Field(default=OMIT, alias="6")
  rate_0: _WebshopRevenueAccount = Field(default=OMIT, alias="0")


class BulkBookWebshopOrdersSchema(ZodModel):
  """Bulk booking of webshop orders: each order books as its own verifikat. Max 50 = one orders page."""

  order_ids: Annotated[list[Uuid], min_len(1), max_len(50)]
  payment_account: AccountNumber = OMIT
  revenue_accounts: _RevenueAccounts = OMIT


class _WebshopOrderNewCustomer(ZodModel):
  """The new customer as the user confirmed it in the dialog: a person, a company, or both."""

  model_config = ConfigDict(extra="forbid")

  name: Annotated[Annotated[ZString, trim(), max_len(200)] | None, empty_as_null()] = OMIT
  company: Annotated[Annotated[ZString, trim(), max_len(200)] | None, empty_as_null()] = OMIT
  email: Annotated[Annotated[ZString, trim(), email_format("Ange en giltig e-postadress"), max_len(254)] | None, empty_as_null()] = OMIT

  @zod_refine
  def _refine(self) -> "_WebshopOrderNewCustomer":
    ctx = RefineCtx()
    if not (self.name or self.company):
      ctx.add("Ange kundens namn eller företag", ["name"])
    ctx.done()
    return self


class CreateInvoiceFromWebshopOrderSchema(ZodModel):
  # Omitted: match by email/orgnr within the company, else create.
  customer_id: Uuid = OMIT
  # Used only when the route creates the customer.
  customer: _WebshopOrderNewCustomer = OMIT
  # The draft is for a kontantfaktura (crm#2322): the order must be paid, and the invoice is dated the day it was.
  paid_at_issue: ZBool = OMIT


class MarkWebshopOrderBookedSchema(ZodModel):
  """Booked outside the integration (optionally linking the verifikat that covers it), or voided: an order the
  store cancelled, which books nothing and links no verifikat."""

  journal_entry_id: Uuid = OMIT
  voided: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "MarkWebshopOrderBookedSchema":
    ctx = RefineCtx()
    if self.voided and self.journal_entry_id:
      ctx.add("A voided order links no journal entry", ["journal_entry_id"])
    ctx.done()
    return self


class _BookPaymentMethod(ZodModel):
  mode: Literal["book"]
  account: AccountNumber


class _InvoicePaymentMethod(ZodModel):
  mode: Literal["invoice"]


type _WebshopCountryRuleCountry = Annotated[ZString, regex(r"^([A-Z]{2}|EU|NON_EU)$")]
type _WebshopCountryRuleRate = Annotated[ZNumber, gte(0), lte(100)] | None


class _CountryRuleAccounts(ZodModel):
  country: _WebshopCountryRuleCountry
  vat_rate: _WebshopCountryRuleRate
  mode: Literal["accounts"]
  revenue_account: AccountNumber
  vat_account: AccountNumber | None


class _CountryRuleSwedish(ZodModel):
  country: _WebshopCountryRuleCountry
  vat_rate: _WebshopCountryRuleRate
  mode: Literal["swedish"]
  revenue_account: AccountNumber | None = None


class WebshopStoreSettingsUpdateSchema(ZodModel):
  """{"<payment_method>": {mode:'book', account:'1930'} | {mode:'invoice'}} and the country rules: a PUT replaces only
  the parts it carries, so the two forms never overwrite each other."""

  platform: WebshopPlatformSchema
  store_scope: Annotated[ZString, min_len(1), max_len(255)]
  payment_method_account_map: dict[
    Annotated[ZString, min_len(1), max_len(64)],
    Annotated[_BookPaymentMethod | _InvoicePaymentMethod, Field(discriminator="mode")],
  ] = OMIT
  country_account_rules: Annotated[list[Annotated[_CountryRuleAccounts | _CountryRuleSwedish, Field(discriminator="mode")]], max_len(100)] = OMIT

  @zod_refine
  def _refine(self) -> "WebshopStoreSettingsUpdateSchema":
    ctx = RefineCtx()
    if self.payment_method_account_map is None and self.country_account_rules is None:
      ctx.add("Nothing to update: send payment_method_account_map, country_account_rules or both")
    ctx.done()
    return self


class UpdateTransactionTitleSchema(ZodModel):
  description: Annotated[ZString, trim(), min_len(1, "Title cannot be empty"), max_len(500)]


class MoveTransactionCashAccountSchema(ZodModel):
  """A BAS 19xx bank account, or a company card's liability account for a row already on a card."""

  account_number: Annotated[ZString, regex(CASH_OR_CARD_LEDGER_PATTERN, "Expected a BAS 19xx bank account or a company card account number")]


class UpdateCashAccountVoucherSeriesSchema(ZodModel):
  voucher_series: Annotated[ZString, _VOUCHER_SERIES] | None


class BookInboxItemDirectlySchema(ZodModel):
  fiscal_period_id: Uuid
  entry_date: IsoDate
  description: Annotated[ZString, min_len(1, "Beskrivning krävs")]
  # Absent = no opinion (the route may default it), '' = the user cleared the note: keep optional, no default.
  notes: Annotated[ZString, max_len(2000)] = OMIT
  lines: Annotated[list[CreateJournalEntryLineSchema], min_len(2, "Minst två rader krävs för dubbel bokföring")]
  transaction_id: Uuid = OMIT
  # Booking-time warnings on the typed lines (AcknowledgedWarningsSchema).
  acknowledged_warnings: AcknowledgedWarningsSchema = OMIT


class BulkBookInboxSchema(ZodModel):
  """Bulk-book selected underlag against their matched bank transactions. Optionals are nullish (staged pending
  operations persist absent optionals as null) and null reads as not sent."""

  item_ids: Annotated[list[Uuid], min_len(1, "Minst ett underlag krävs"), max_len(200, "Högst 200 underlag per bokföring")]
  category: TransactionCategorySchema
  vat_treatment: Annotated[VatTreatmentSchema | None, transform(_undefined_if_none)] = OMIT
  vat_amount: Annotated[Annotated[ZMoney, gt(0)] | None, transform(_undefined_if_none)] = OMIT
  notes: Annotated[Annotated[ZString, max_len(2000)] | None, transform(_undefined_if_none)] = OMIT
  allow_duplicate: Annotated[ZBool | None, transform(_undefined_if_none)] = OMIT
  dimensions: Annotated[DimensionsBagSchema | None, transform(_undefined_if_none)] = OMIT


class DashboardBulkBookInboxSchema(BulkBookInboxSchema):
  """POST /items/bulk-book, Inkorgen's "Bokför valda": the shared body plus the person's answer about the underlag
  held back for a filed momsdeklaration (skipped with reason filed_vat_period)."""

  confirm_filed_vat_period: ZBool = OMIT


# ── Matching ─────────────────────────────────────────────────────────────────────────────────────────────────


class _PaymentLine(ZodModel):
  account_number: AccountNumber
  debit_amount: NonNegativeAmount = 0
  credit_amount: NonNegativeAmount = 0
  line_description: ZString = OMIT
  dimensions: DimensionsBagSchema = OMIT


class _SingleSidedPaymentLine(_PaymentLine):
  @zod_refine
  def _single_side(self) -> "_SingleSidedPaymentLine":
    ctx = RefineCtx()
    if not is_single_sided_line(self):
      ctx.add(SINGLE_SIDED_LINE_MESSAGE)
    ctx.done()
    return self


def force_names_candidate(value: Any, ctx: RefineCtx) -> None:
  """A forced match names the candidate verifikat the person reviewed."""
  if value.force and not value.expected_journal_entry_id:
    ctx.add("expected_journal_entry_id is required when force=true", ["expected_journal_entry_id"])


class _MatchInvoiceFields(ZodModel):
  invoice_id: Uuid
  # Bypass the soft-duplicate guard, bound to the reviewed candidate.
  force: ZBool = OMIT
  expected_journal_entry_id: Uuid = OMIT
  lines: Annotated[list[_SingleSidedPaymentLine], min_len(2)] = OMIT
  # Caller-supplied SEK rate when Riksbanken has none for the date.
  manual_exchange_rate: ExchangeRate = OMIT


class MatchInvoiceSchema(_MatchInvoiceFields):
  @zod_refine
  def _refine(self) -> "MatchInvoiceSchema":
    ctx = RefineCtx()
    force_names_candidate(self, ctx)
    ctx.done()
    return self


class DashboardMatchInvoiceSchema(_MatchInvoiceFields):
  """The dashboard match dialog's body: MatchInvoiceSchema plus where a customer's excess is booked and the excess
  the dialog showed (crm#1045), and the payment provider's fee the dialog showed (crm#1364)."""

  overpayment_account: Literal[CUSTOMER_ADVANCE_ACCOUNT, ORE_ROUNDING_ACCOUNT] = OMIT  # type: ignore[valid-type]
  overpayment_amount: Annotated[ZMoney, gt(0)] = OMIT
  fee_account: Literal[PAYMENT_FEE_ACCOUNT] = OMIT  # type: ignore[valid-type]
  fee_amount: Annotated[ZMoney, gt(0)] = OMIT

  @zod_refine
  def _refine(self) -> "DashboardMatchInvoiceSchema":
    ctx = RefineCtx()
    force_names_candidate(self, ctx)
    if (self.overpayment_account is None) != (self.overpayment_amount is None):
      ctx.add("overpayment_account and overpayment_amount are sent together", ["overpayment_amount"])
    if (self.fee_account is None) != (self.fee_amount is None):
      ctx.add("fee_account and fee_amount are sent together", ["fee_amount"])
    ctx.done()
    return self


class VoucherCandidatesQuerySchema(ZodModel):
  """Query of the "Koppla till verifikat" candidate lists: `voucher` names a verifikat by its number ("A17")."""

  voucher: Annotated[ZString, trim(), max_len(40)] = OMIT


class LinkInvoiceToVoucherSchema(ZodModel):
  journal_entry_id: Uuid
  notes: Annotated[ZString, max_len(2000)] = OMIT
  # The share of the verifikat that is this invoice's, in the invoice's currency.
  amount: Annotated[ZMoney, gt(0)] = OMIT


class LinkSupplierInvoiceToVoucherSchema(ZodModel):
  journal_entry_id: Uuid
  notes: Annotated[ZString, max_len(2000)] = OMIT
  amount: Annotated[ZMoney, gt(0)] = OMIT


class UnlinkSupplierInvoiceFromVoucherSchema(ZodModel):
  """Undo a link: `payment_id` is the supplier_invoice_payments row the link wrote; the verifikat is not touched."""

  payment_id: Uuid


_LINE_MAX = lte(99_999_999, "Line amount exceeds maximum")


class _ManualLine(ZodModel):
  account_number: AccountNumber
  # Bound at 99,999,999 SEK per line.
  debit_amount: Annotated[NonNegativeAmount, _LINE_MAX]
  credit_amount: Annotated[NonNegativeAmount, _LINE_MAX]
  currency: Annotated[ZString, min_len(3), max_len(3)] = "SEK"
  line_description: Annotated[ZString, max_len(200)] = OMIT
  dimensions: DimensionsBagSchema = OMIT

  @zod_refine
  def _single_side(self) -> "_ManualLine":
    ctx = RefineCtx()
    if not is_single_sided_line(self):
      ctx.add(SINGLE_SIDED_LINE_MESSAGE)
    ctx.done()
    return self


class BulkBookSchema(ZodModel):
  """Bulk-book N bank transactions into one samlingsverifikation (BFL 5 kap 6§): link, template or manual lines."""

  tx_ids: Annotated[list[Uuid], min_len(1, "At least one transaction is required"), max_len(200, "At most 200 transactions per batch")]
  existing_journal_entry_id: Uuid = OMIT
  template_id: Uuid = OMIT
  mode: Literal["one_line_per_tx", "sum_per_account"] = OMIT
  entry_description: Annotated[ZString, min_len(1), max_len(500)] = OMIT
  manual_lines: Annotated[list[_ManualLine], min_len(2, "A verifikat needs at least two lines"), max_len(200)] = OMIT
  default_dimensions: DimensionsBagSchema = OMIT
  force: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "BulkBookSchema":
    ctx = RefineCtx()
    has_existing = bool(self.existing_journal_entry_id)
    has_template = bool(self.template_id)
    has_manual = self.manual_lines is not None
    if [has_existing, has_template, has_manual].count(True) != 1:
      ctx.add(
        "Provide exactly one of: existing_journal_entry_id (link), template_id (template), or manual_lines (manual)",
        ["existing_journal_entry_id"],
      )
      ctx.done()
    if has_existing and self.default_dimensions is not None:
      ctx.add(
        "default_dimensions only applies when a new verifikat is created: a posted verifikat is immutable, so a link cannot tag it",
        ["default_dimensions"],
      )
    if has_template:
      if not self.mode:
        ctx.add("mode is required when template_id is set", ["mode"])
      if not self.entry_description:
        ctx.add("entry_description is required when template_id is set", ["entry_description"])
    if has_manual and not self.entry_description:
      ctx.add("entry_description is required when manual_lines is set", ["entry_description"])
    ctx.done()
    return self


class DashboardBulkBookSchema(BulkBookSchema):
  """POST /transactions/bulk-book, the dashboard's door: the shared body plus the answer to
  BULK_BOOK_VAT_PERIOD_FILED."""

  confirm_filed_vat_period: ZBool = OMIT


_POSITIVE_ALLOCATION = gt(0, "Allocation amount must be greater than 0")
_ALLOCATION_KIND_MESSAGE = (
  'kind is required: "customer_invoice" (incoming payment, pass invoice_id) or "supplier_invoice" (outgoing payment, pass supplier_invoice_id)'
)


def _positive(message: str) -> Any:
  return refine(lambda amount: amount > 0, message)


def _at_most(maximum: int) -> Any:
  return refine(lambda text: len(text.encode("utf-16-le", "surrogatepass")) // 2 <= maximum, f"At most {maximum} characters")


class _PayoutFee(ZodModel):
  account: Annotated[ZString, refine(is_payout_fee_account, "Fee account must be a BAS class 6 cost account, e.g. 6570")]
  amount: Annotated[ZMoney, _positive("Fee amount must be greater than 0")]
  description: Annotated[ZString, _at_most(PAYOUT_FEE_DESCRIPTION_MAX)] = OMIT


class _SupplierDebt(ZodModel):
  account: Annotated[ZString, refine(is_supplier_debt_account, "Debt account must be a supplier debt account 2440 to 2449, e.g. 2440")]
  amount: Annotated[ZMoney, _positive("Debt amount must be greater than 0")]
  description: Annotated[ZString, _at_most(SUPPLIER_DEBT_DESCRIPTION_MAX)] = OMIT


class _CustomerReceivable(ZodModel):
  account: Annotated[ZString, refine(is_customer_receivable_account, "Receivable account must be a customer receivable account 1510 to 1519, e.g. 1510")]
  amount: Annotated[ZMoney, _positive("Receivable amount must be greater than 0")]
  description: Annotated[ZString, _at_most(CUSTOMER_RECEIVABLE_DESCRIPTION_MAX)] = OMIT


class _CustomerAllocation(ZodModel):
  kind: Literal["customer_invoice"]
  invoice_id: Uuid
  amount: Annotated[ZMoney, _POSITIVE_ALLOCATION]


class _SupplierAllocation(ZodModel):
  kind: Literal["supplier_invoice"]
  supplier_invoice_id: Uuid
  amount: Annotated[ZMoney, _POSITIVE_ALLOCATION]


class MatchBatchSchema(ZodModel):
  """Allocate one bank transaction across N customer OR N supplier invoices (match_batch_allocate)."""

  allocations: Annotated[
    list[Annotated[_CustomerAllocation | _SupplierAllocation, Field(discriminator="kind"), TypeMessage(_ALLOCATION_KIND_MESSAGE)]],
    min_len(1, "At least one allocation is required"),
    # Bounds the FOR UPDATE locks the RPC takes: the shared bank row split (a ROT/RUT payout pays 100+ invoices).
    max_len(MAX_BANK_ROW_SPLIT, f"At most {MAX_BANK_ROW_SPLIT} allocations per batch"),
  ]
  force: ZBool = OMIT
  expected_journal_entry_ids: Annotated[list[Uuid], max_len(10)] = OMIT
  # A payment service's fee on the row (lib/bookkeeping/payout-fee-lines.ts): a class 6 debit, no VAT.
  fees: list[_PayoutFee] = OMIT
  # Supplier invoices from before the books moved here, only in the 2440 balance (supplier batches only).
  supplier_debts: list[_SupplierDebt] = OMIT
  # The customer side: invoices only in the 1510 balance (customer batches only).
  customer_receivables: list[_CustomerReceivable] = OMIT

  @zod_refine
  def _refine(self) -> "MatchBatchSchema":
    ctx = RefineCtx()
    if self.force and not self.expected_journal_entry_ids:
      ctx.add("expected_journal_entry_ids is required when force=true", ["expected_journal_entry_ids"])
    if self.fees:
      allocated = 0.0
      for allocation in self.allocations:
        allocated += to_double(allocation.amount)
      if not payout_fees_within_invoices(allocated, payout_fee_total(self.fees)):
        ctx.add("The fees must be smaller than the invoices they settle", ["fees"])
    if self.supplier_debts and any(allocation.kind != "supplier_invoice" for allocation in self.allocations):
      ctx.add("supplier_debts go with supplier_invoice allocations only (an outgoing payment)", ["supplier_debts"])
    if self.customer_receivables and any(allocation.kind != "customer_invoice" for allocation in self.allocations):
      ctx.add("customer_receivables go with customer_invoice allocations only (an incoming payment)", ["customer_receivables"])
    # At most five extra rows on the verifikat, fees and the rows from before together, as the RPC.
    debt_rows = len(self.supplier_debts or [])
    receivable_rows = len(self.customer_receivables or [])
    if len(self.fees or []) + debt_rows + receivable_rows > MAX_PAYOUT_FEES:
      path = "supplier_debts" if debt_rows > 0 else "customer_receivables" if receivable_rows > 0 else "fees"
      ctx.add(f"At most {MAX_PAYOUT_FEES} fee, debt and receivable rows together", [path])
    if len({allocation.kind for allocation in self.allocations}) > 1:
      ctx.add("Allocations cannot mix customer_invoice and supplier_invoice kinds", ["allocations"])
    ctx.done()
    return self


class LinkTransactionJournalEntrySchema(ZodModel):
  journal_entry_id: Uuid
  invoice_id: Uuid = OMIT


class MatchRotRutPayoutSchema(ZodModel):
  """POST /transactions/{id}/match-rot-rut-payout: exactly one of request_id or request_ids (#2239)."""

  request_id: Uuid = OMIT
  request_ids: Annotated[list[Uuid], min_len(1), max_len(10)] = OMIT

  @zod_refine
  def _refine(self) -> "MatchRotRutPayoutSchema":
    ctx = RefineCtx()
    if (1 if self.request_id else 0) + (1 if self.request_ids is not None else 0) != 1:
      ctx.add("Ange antingen request_id eller request_ids")
    ctx.done()
    return self


class MatchExpensePayoutSchema(ZodModel):
  claim_ids: Annotated[list[Uuid], min_len(1), max_len(200)]


class MatchSupplierInvoiceSchema(ZodModel):
  supplier_invoice_id: Uuid
  lines: Annotated[list[_PaymentLine], min_len(2)] = OMIT
  # A bank row already booked: true reverses the row's own categorization verifikat and books the payment in its
  # place (accounted#58).
  storno_existing: ZBool = OMIT
  # Bypass the soft-duplicate guard (MATCH_SI_POSSIBLE_DUPLICATE), bound to the reviewed verifikat.
  force: ZBool = OMIT
  expected_journal_entry_id: Uuid = OMIT

  @zod_refine
  def _refine(self) -> "MatchSupplierInvoiceSchema":
    ctx = RefineCtx()
    force_names_candidate(self, ctx)
    ctx.done()
    return self


class RegisterAndSettleInboxItemSchema(ZodModel):
  """The Inkorg's "Registrera och koppla till betalningen": the inbox convert body and the bank row it was paid by."""

  transaction_id: Uuid
  invoice: CreateSupplierInvoiceSchema

  @zod_refine
  def _refine(self) -> "RegisterAndSettleInboxItemSchema":
    ctx = RefineCtx()
    if self.invoice.paid_with_private_funds is True:
      ctx.add("A privately paid invoice is an utlägg, not a payment from the bank row", ["invoice", "paid_with_private_funds"])
    ctx.done()
    return self


class _OneClickAnswerFields(ZodModel):
  # What a person answered on the page (never stored): what was bought, and where the seller is.
  purchase_category: PurchaseCategoryCode = OMIT
  seller_country: Literal["se", "eu", "non_eu"] = OMIT


class InboxItemBookingPlanQuerySchema(_OneClickAnswerFields):
  """GET /inkorg/items/{id}/booking-plan."""


class BookInboxItemOneClickSchema(ZodModel):
  """POST /inkorg/items/{id}/book: the plan's preview token, the answers it was planned with, and the bank row."""

  preview_token: Annotated[ZString, regex(r"^pv1\.[A-Za-z0-9_-]{43}$", "Not a preview token: send back the preview_token the booking plan answered.")]
  purchase_category: PurchaseCategoryCode = OMIT
  seller_country: Literal["se", "eu", "non_eu"] = OMIT
  transaction_id: Uuid = OMIT
  acknowledged_warnings: AcknowledgedWarningsSchema = OMIT


class FollowInboxCompanionSchema(ZodModel):
  """POST /inkorg/items/{id}/companion: the receipt that came with the invoice as one purchase."""

  receipt_item_id: Uuid


class RemoveInboxItemsSchema(ZodModel):
  """POST /inkorg/items/remove: the inbox items to take out of the Inkorg in one go."""

  inbox_item_ids: Annotated[list[Uuid], min_len(1), max_len(MAX_INBOX_ITEMS_PER_REMOVAL)]


class RestoreInboxItemSchema(ZodModel):
  """POST /inkorg/items/restore: the deleted inbox item to put back."""

  inbox_item_id: Uuid


# The link to a company portal as pasted: the server applies the URL rule (INKORG_PORTAL_URL_INVALID).
type _PortalUrlInput = Annotated[ZString, trim(), min_len(1), max_len(4096)]


class CreateCompanyPortalSchema(ZodModel):
  """POST /inkorg/portals: the purchase whose supplier keeps its invoices in a portal, and the link."""

  transaction_id: Uuid
  url: _PortalUrlInput


class UpdateCompanyPortalSchema(ZodModel):
  """PATCH /inkorg/portals/{id}: a new link for the portal."""

  url: _PortalUrlInput
