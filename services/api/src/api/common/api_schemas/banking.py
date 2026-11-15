"""Transaction, webshop order and matching schemas of lib/api/schemas.ts."""

from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, model_validator

from api.common.api_schemas._shared import (
  SINGLE_SIDED_LINE_MESSAGE,
  UNDEFINED,
  AccountNumber,
  ExchangeRate,
  IsoDate,
  NonNegativeAmount,
  SaneIsoDate,
  Uuid,
  is_single_sided_line,
)
from api.common.api_schemas.enums import CurrencySchema, TransactionCategorySchema, VatTreatmentSchema
from api.common.api_schemas.journal import CreateJournalEntryLineSchema
from api.common.zod import OMIT, RefineCtx, ZBool, ZCoerceInt, ZNumber, ZodModel, ZString, gt, gte, lte, max_len, min_len, refine, regex, transform, trim
from api.dimensions.service import DimensionsBagSchema

_VOUCHER_SERIES = regex(r"^[A-Z]$", "Verifikationsserie måste vara en bokstav A-Z")
_FORCE_NEEDS_EXPECTED = "expected_duplicate_transaction_id or expected_duplicate_journal_entry_id is required when force=true"


def _undefined_if_none(value: Any) -> Any:
  return UNDEFINED if value is None else value


class CreateTransactionSchema(ZodModel):
  """Manual bank-transaction creation (the "Lägg till transaktion" form)."""

  date: SaneIsoDate
  description: Annotated[ZString, min_len(1, "Description is required"), max_len(500)]
  amount: Annotated[ZNumber, refine(lambda n: n != 0, "Amount must not be zero")]
  currency: CurrencySchema
  category: TransactionCategorySchema = OMIT
  notes: Annotated[ZString, max_len(2000)] = OMIT


class CategorizeTransactionSchema(ZodModel):
  is_business: ZBool
  category: TransactionCategorySchema = OMIT
  template_id: ZString = OMIT
  vat_treatment: VatTreatmentSchema = OMIT
  # The underlag's actual moms, in the transaction's currency.
  vat_amount: Annotated[ZNumber, gt(0)] = OMIT
  account_override: AccountNumber = OMIT
  counterparty_template_id: Uuid = OMIT
  dimensions: DimensionsBagSchema = OMIT
  user_description: Annotated[ZString, max_len(500)] = OMIT
  inbox_item_id: Uuid = OMIT
  confirm_no_match: ZBool = OMIT
  # Booking-time duplicate guard (TRANSACTION_BOOK_POSSIBLE_DUPLICATE), bound to the reviewed candidate.
  force: ZBool = OMIT
  expected_duplicate_transaction_id: Uuid = OMIT
  expected_duplicate_journal_entry_id: Uuid = OMIT

  @model_validator(mode="after")
  def _refine(self) -> "CategorizeTransactionSchema":
    ctx = RefineCtx()
    if self.force and not self.expected_duplicate_transaction_id and not self.expected_duplicate_journal_entry_id:
      ctx.add(_FORCE_NEEDS_EXPECTED, ["expected_duplicate_journal_entry_id"])
    ctx.done()
    return self


class BookTransactionSchema(ZodModel):
  fiscal_period_id: Uuid
  entry_date: IsoDate
  description: Annotated[ZString, min_len(1, "Description is required")]
  lines: Annotated[list[CreateJournalEntryLineSchema], min_len(1, "At least one line is required")]
  voucher_series: Annotated[ZString, _VOUCHER_SERIES] = OMIT
  force: ZBool = OMIT
  expected_duplicate_transaction_id: Uuid = OMIT
  expected_duplicate_journal_entry_id: Uuid = OMIT

  @model_validator(mode="after")
  def _refine(self) -> "BookTransactionSchema":
    ctx = RefineCtx()
    if self.force and not self.expected_duplicate_transaction_id and not self.expected_duplicate_journal_entry_id:
      ctx.add(_FORCE_NEEDS_EXPECTED, ["expected_duplicate_journal_entry_id"])
    ctx.done()
    return self


# ── Webshop orders (Orders page) ─────────────────────────────────────────────────────────────────────────────

type WebshopPlatformSchema = Literal["woocommerce", "shopify", "zettle"]


class WebshopOrdersListQuerySchema(ZodModel):
  platform: WebshopPlatformSchema = OMIT
  store_scope: Annotated[ZString, max_len(255)] = OMIT
  status: Annotated[ZString, max_len(64)] = OMIT
  row_type: Literal["order", "refund"] = OMIT
  paid: Literal["paid", "unpaid"] = OMIT
  booked: Literal["booked", "unbooked"] = OMIT
  limit: Annotated[ZCoerceInt, gte(1), lte(200)] = OMIT
  offset: Annotated[ZCoerceInt, gte(0)] = OMIT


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


class CreateInvoiceFromWebshopOrderSchema(ZodModel):
  customer_id: Uuid = OMIT


class MarkWebshopOrderBookedSchema(ZodModel):
  journal_entry_id: Uuid = OMIT


class _BookPaymentMethod(ZodModel):
  mode: Literal["book"]
  account: AccountNumber


class _InvoicePaymentMethod(ZodModel):
  mode: Literal["invoice"]


class WebshopStoreSettingsUpdateSchema(ZodModel):
  """{"<payment_method>": {mode:'book', account:'1930'} | {mode:'invoice'}}"""

  platform: WebshopPlatformSchema
  store_scope: Annotated[ZString, min_len(1), max_len(255)]
  payment_method_account_map: dict[
    Annotated[ZString, min_len(1), max_len(64)],
    Annotated[_BookPaymentMethod | _InvoicePaymentMethod, Field(discriminator="mode")],
  ]


class UpdateTransactionTitleSchema(ZodModel):
  description: Annotated[ZString, trim(), min_len(1, "Title cannot be empty"), max_len(500)]


class MoveTransactionCashAccountSchema(ZodModel):
  account_number: Annotated[ZString, regex(r"^19\d{2}$", "Expected a BAS 19xx bank account number")]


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


class BulkBookInboxSchema(ZodModel):
  """Bulk-book selected underlag against their matched bank transactions. Optionals are nullish (staged pending
  operations persist absent optionals as null) and null reads as not sent."""

  item_ids: Annotated[list[Uuid], min_len(1, "Minst ett underlag krävs"), max_len(200, "Högst 200 underlag per bokföring")]
  category: TransactionCategorySchema
  vat_treatment: Annotated[VatTreatmentSchema | None, transform(_undefined_if_none)] = OMIT
  vat_amount: Annotated[Annotated[ZNumber, gt(0)] | None, transform(_undefined_if_none)] = OMIT
  notes: Annotated[Annotated[ZString, max_len(2000)] | None, transform(_undefined_if_none)] = OMIT
  allow_duplicate: Annotated[ZBool | None, transform(_undefined_if_none)] = OMIT
  dimensions: Annotated[DimensionsBagSchema | None, transform(_undefined_if_none)] = OMIT


# ── Matching ─────────────────────────────────────────────────────────────────────────────────────────────────


class _PaymentLine(ZodModel):
  account_number: AccountNumber
  debit_amount: NonNegativeAmount = 0
  credit_amount: NonNegativeAmount = 0
  line_description: ZString = OMIT
  dimensions: DimensionsBagSchema = OMIT


class _SingleSidedPaymentLine(_PaymentLine):
  @model_validator(mode="after")
  def _single_side(self) -> "_SingleSidedPaymentLine":
    ctx = RefineCtx()
    if not is_single_sided_line(self):
      ctx.add(SINGLE_SIDED_LINE_MESSAGE)
    ctx.done()
    return self


class MatchInvoiceSchema(ZodModel):
  invoice_id: Uuid
  # Bypass the soft-duplicate guard, bound to the reviewed candidate.
  force: ZBool = OMIT
  expected_journal_entry_id: Uuid = OMIT
  lines: Annotated[list[_SingleSidedPaymentLine], min_len(2)] = OMIT
  # Caller-supplied SEK rate when Riksbanken has none for the date.
  manual_exchange_rate: ExchangeRate = OMIT

  @model_validator(mode="after")
  def _refine(self) -> "MatchInvoiceSchema":
    ctx = RefineCtx()
    if self.force and not self.expected_journal_entry_id:
      ctx.add("expected_journal_entry_id is required when force=true", ["expected_journal_entry_id"])
    ctx.done()
    return self


class LinkInvoiceToVoucherSchema(ZodModel):
  journal_entry_id: Uuid
  notes: Annotated[ZString, max_len(2000)] = OMIT


class LinkSupplierInvoiceToVoucherSchema(ZodModel):
  journal_entry_id: Uuid
  notes: Annotated[ZString, max_len(2000)] = OMIT


_LINE_MAX = lte(99_999_999, "Line amount exceeds maximum")


class _ManualLine(ZodModel):
  account_number: AccountNumber
  # Bound at 99,999,999 SEK per line.
  debit_amount: Annotated[NonNegativeAmount, _LINE_MAX]
  credit_amount: Annotated[NonNegativeAmount, _LINE_MAX]
  currency: Annotated[ZString, min_len(3), max_len(3)] = "SEK"
  line_description: Annotated[ZString, max_len(200)] = OMIT
  dimensions: DimensionsBagSchema = OMIT

  @model_validator(mode="after")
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

  @model_validator(mode="after")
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
    if has_template:
      if not self.mode:
        ctx.add("mode is required when template_id is set", ["mode"])
      if not self.entry_description:
        ctx.add("entry_description is required when template_id is set", ["entry_description"])
    if has_manual and not self.entry_description:
      ctx.add("entry_description is required when manual_lines is set", ["entry_description"])
    ctx.done()
    return self


_POSITIVE_ALLOCATION = gt(0, "Allocation amount must be greater than 0")


class _CustomerAllocation(ZodModel):
  kind: Literal["customer_invoice"]
  invoice_id: Uuid
  amount: Annotated[ZNumber, _POSITIVE_ALLOCATION]


class _SupplierAllocation(ZodModel):
  kind: Literal["supplier_invoice"]
  supplier_invoice_id: Uuid
  amount: Annotated[ZNumber, _POSITIVE_ALLOCATION]


class MatchBatchSchema(ZodModel):
  """Allocate one bank transaction across N customer OR N supplier invoices (match_batch_allocate)."""

  allocations: Annotated[
    list[Annotated[_CustomerAllocation | _SupplierAllocation, Field(discriminator="kind")]],
    min_len(1, "At least one allocation is required"),
    max_len(100, "At most 100 allocations per batch"),
  ]
  force: ZBool = OMIT
  expected_journal_entry_ids: Annotated[list[Uuid], max_len(10)] = OMIT

  @model_validator(mode="after")
  def _refine(self) -> "MatchBatchSchema":
    ctx = RefineCtx()
    if self.force and not self.expected_journal_entry_ids:
      ctx.add("expected_journal_entry_ids is required when force=true", ["expected_journal_entry_ids"])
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

  @model_validator(mode="after")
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
