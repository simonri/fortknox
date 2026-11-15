"""Supplier invoice and supplier payment batch (betalfil) schemas of lib/api/schemas.ts."""

from typing import Annotated, Literal

from api.common.api_schemas._shared import (
  SINGLE_SIDED_LINE_MESSAGE,
  AccountNumber,
  ExchangeRate,
  IsoDate,
  NonNegativeAmount,
  PrepaidExpenseAccount,
  Uuid,
  VatRateDecimal,
  is_single_sided_line,
  validate_accrual_period,
)
from api.common.api_schemas.enums import CurrencySchema, VatTreatmentSchema
from api.common.api_schemas.invoices import OptionalIsoDateOrEmpty
from api.common.zod import OMIT, RefineCtx, ZBool, ZCoerceInt, ZMoney, ZNumber, ZodModel, ZString, gt, gte, lte, max_len, min_len, refine, trim, zod_refine
from api.dimensions.service import DimensionsBagSchema
from api.money import Number, js_round2, to_double
from api.vat.service import default_vat_rate_for_treatment, treatment_deducts_input_vat


def _line_total(amount: Number | None, quantity: float | None, unit_price: Number | None) -> float:
  # Refinements see the doubles Zod compared (api.common.zod.ZMoney): this is the TS's double arithmetic, and the
  # amounts become Decimal only in the parsed object.
  if amount is not None:
    return to_double(amount)
  return (quantity if quantity is not None else 1) * (to_double(unit_price) if unit_price is not None else 0)


def _round2(value: float) -> float:
  # Math.round(x * 100) / 100 as a double.
  return float(js_round2(value))


class CreateSupplierInvoiceItemSchema(ZodModel):
  description: Annotated[ZString, min_len(1, "Item description is required")]
  amount: ZMoney = OMIT
  account_number: AccountNumber
  vat_rate: VatRateDecimal = OMIT
  # Manual VAT override, booked as is to 2641/2645.
  vat_amount: Annotated[ZMoney, gte(0)] = OMIT
  # Self-assessed rate for omvänd skattskyldighet (ML 6 kap 34 §).
  reverse_charge_rate: Annotated[ZNumber, refine(lambda r: r in (0.06, 0.12, 0.25), "reverse_charge_rate must be 0.06, 0.12, or 0.25")] = OMIT
  # Särskild löneskatt på pensionskostnader: a self-balancing 7533 D / 2514 K pair at 24.26 %.
  apply_slp: ZBool = OMIT
  vat_code: ZString = OMIT
  quantity: ZNumber = OMIT
  unit: ZString = OMIT
  unit_price: ZMoney = OMIT
  accrual_period_start: IsoDate | None = None
  accrual_period_end: IsoDate | None = None
  accrual_balance_account: PrepaidExpenseAccount | None = None
  dimensions: DimensionsBagSchema = OMIT

  @zod_refine
  def _refine(self) -> "CreateSupplierInvoiceItemSchema":
    ctx = RefineCtx()
    if self.vat_amount is not None:
      line_total = _line_total(self.amount, self.quantity, self.unit_price)
      vat_rate = self.vat_rate if self.vat_rate is not None else 0.25
      # 1-öre tolerance covers POS rounding.
      if not to_double(self.vat_amount) <= _round2(line_total * vat_rate) + 0.01:
        ctx.add("vat_amount cannot exceed line_total × vat_rate", ["vat_amount"])
    validate_accrual_period(self.accrual_period_start, self.accrual_period_end, ctx)
    if (self.accrual_period_start or self.accrual_period_end) and _line_total(self.amount, self.quantity, self.unit_price) <= 0:
      ctx.add("Endast rader med positivt belopp kan periodiseras", ["accrual_period_start"])
    ctx.done()
    return self


class CreateSupplierInvoiceSchema(ZodModel):
  supplier_id: Uuid
  document_id: Uuid = OMIT
  supplier_invoice_number: Annotated[ZString, min_len(1, "Supplier invoice number is required")]
  invoice_date: IsoDate
  due_date: IsoDate
  delivery_date: OptionalIsoDateOrEmpty = OMIT
  currency: CurrencySchema = OMIT
  exchange_rate: ExchangeRate = OMIT
  vat_treatment: VatTreatmentSchema = OMIT
  reverse_charge: ZBool = OMIT
  payment_reference: ZString = OMIT
  notes: ZString = OMIT
  ore_rounding: ZBool = OMIT
  paid_with_private_funds: ZBool = OMIT
  employee_id: Uuid | None = None
  claimant_name: Annotated[ZString, trim(), max_len(200)] = OMIT
  inbox_item_id: Uuid | None = None
  payment_date: IsoDate = OMIT
  default_dimensions: DimensionsBagSchema = OMIT
  items: Annotated[list[CreateSupplierInvoiceItemSchema], min_len(1, "At least one item is required")]

  @zod_refine
  def _refine(self) -> "CreateSupplierInvoiceSchema":
    # The invoice's vat_treatment decides the rate a line without vat_rate books at (issue #2553).
    ctx = RefineCtx()
    treatment = self.vat_treatment
    deducts = treatment_deducts_input_vat(treatment)
    treatment_rate = default_vat_rate_for_treatment(treatment)
    shown = "undefined" if treatment is None else treatment
    for index, item in enumerate(self.items):
      line_total = _line_total(item.amount, item.quantity, item.unit_price)
      if not deducts:
        if (item.vat_rate or 0) != 0:
          ctx.add(f"vat_treatment '{shown}' carries no Swedish VAT: vat_rate must be 0 or omitted", ["items", index, "vat_rate"])
        if (item.vat_amount or 0) != 0:
          ctx.add(f"vat_treatment '{shown}' carries no Swedish VAT: vat_amount must be 0 or omitted", ["items", index, "vat_amount"])
        continue
      if item.vat_amount is None or item.vat_rate is not None:
        continue
      if to_double(item.vat_amount) > _round2(line_total * treatment_rate) + 0.01:
        from api.common.js_json import js_number

        ctx.add(f"vat_amount cannot exceed line_total × the vat_treatment rate ({js_number(treatment_rate)})", ["items", index, "vat_amount"])
    ctx.done()
    return self


class SupplierInvoiceExistsQuerySchema(ZodModel):
  supplier_id: Uuid
  number: Annotated[ZString, min_len(1, "number is required")]


class _SupplierPaymentLine(ZodModel):
  account_number: AccountNumber
  debit_amount: NonNegativeAmount = 0
  credit_amount: NonNegativeAmount = 0
  line_description: ZString = OMIT
  dimensions: DimensionsBagSchema = OMIT

  @zod_refine
  def _single_side(self) -> "_SupplierPaymentLine":
    ctx = RefineCtx()
    if not is_single_sided_line(self):
      ctx.add(SINGLE_SIDED_LINE_MESSAGE)
    ctx.done()
    return self


class MarkSupplierInvoicePaidSchema(ZodModel):
  amount: Annotated[ZMoney, gt(0)] = OMIT
  payment_date: IsoDate = OMIT
  exchange_rate_difference: ZMoney = OMIT
  # #2955: the SEK that actually left the payment account, for a foreign-currency invoice.
  amount_sek: Annotated[ZMoney, gt(0)] = OMIT
  notes: ZString = OMIT
  force: ZBool = OMIT
  payment_account: AccountNumber = OMIT
  lines: Annotated[list[_SupplierPaymentLine], min_len(2)] = OMIT


class SupplierInvoiceBankEnteredSchema(ZodModel):
  """ "Inlagd i banken" (#2220): a boolean mark, not a payment."""

  entered: ZBool


class UpdateSupplierInvoiceSchema(ZodModel):
  supplier_invoice_number: Annotated[ZString, min_len(1)] = OMIT
  invoice_date: IsoDate = OMIT
  due_date: IsoDate = OMIT
  delivery_date: OptionalIsoDateOrEmpty = OMIT
  payment_reference: ZString = OMIT
  notes: ZString = OMIT


class SupplierInvoiceItemAccountSchema(ZodModel):
  """PATCH /supplier-invoices/{id}/items/{itemId}: move one line to another expense account."""

  account_number: AccountNumber


# v1 gates the API to pain001; the DB CHECK also allows 'bg_lb'.
type _SupplierPaymentBatchFormat = Literal["pain001"]


class PreviewSupplierPaymentBatchSchema(ZodModel):
  format: _SupplierPaymentBatchFormat
  ids: Annotated[list[Uuid], min_len(1), max_len(100)]


class SupplierPaymentBatchItemInputSchema(ZodModel):
  supplier_invoice_id: Uuid
  amount: Annotated[ZMoney, gt(0)] = OMIT
  payment_date: IsoDate = OMIT


class CreateSupplierPaymentBatchSchema(ZodModel):
  format: _SupplierPaymentBatchFormat
  items: Annotated[list[SupplierPaymentBatchItemInputSchema], min_len(1), max_len(100)]
  confirm_already_batched: ZBool = OMIT


class SupplierPaymentBatchListQuerySchema(ZodModel):
  status: Literal["created", "cancelled", "all"] = "all"
  limit: Annotated[ZCoerceInt, gte(1), lte(100)] = 50
  offset: Annotated[ZCoerceInt, gte(0)] = 0
