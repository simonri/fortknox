"""Supplier invoice and supplier payment batch (betalfil) schemas of lib/api/schemas.ts."""

from typing import Annotated, Any, Literal

from api.bookkeeping.accruals_accounts import is_accrued_cost_account, past_period_deferral_suggestion, period_ends_before_invoice_month
from api.bookkeeping.accruals_compute import invoice_month_only_accrual_rows
from api.bookkeeping.gross_split import net_vat
from api.common.api_schemas._shared import (
  SINGLE_SIDED_LINE_MESSAGE,
  AccountNumber,
  ExchangeRate,
  ExpenseAccrualAccount,
  IsoDate,
  NonNegativeAmount,
  Uuid,
  VatRateDecimal,
  is_single_sided_line,
  validate_accrual_period,
)
from api.common.api_schemas.enums import CurrencySchema, VatTreatmentSchema
from api.common.api_schemas.invoices import OptionalIsoDateOrEmpty, SupplierVatBreakdownSchema
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.shared_types import SupplierInvoiceReverseChargeKind
from api.common.zod import (
  OMIT,
  RefineCtx,
  ZBool,
  ZCoerceInt,
  ZCoerceNumber,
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
  trim,
  zod_refine,
)
from api.dimensions.service import DimensionsBagSchema
from api.money import Number, round_ore_double, to_double
from api.vat.service import default_vat_rate_for_treatment, treatment_deducts_input_vat


def _line_total(amount: Number | None, quantity: float | None, unit_price: Number | None) -> float:
  # Refinements see the doubles Zod compared (api.common.zod.ZMoney): this is the TS's double arithmetic, and the
  # amounts become Decimal only in the parsed object.
  if amount is not None:
    return to_double(amount)
  return (quantity if quantity is not None else 1) * (to_double(unit_price) if unit_price is not None else 0)


def _sign(value: float) -> int:
  # Math.sign (0 and -0 compare equal under ===).
  return (value > 0) - (value < 0)


class CreateSupplierInvoiceItemSchema(ZodModel):
  description: Annotated[ZString, min_len(1, "Item description is required")]
  amount: ZMoney = OMIT
  account_number: AccountNumber
  vat_rate: VatRateDecimal = OMIT
  # Manual VAT override, booked as is to 2641/2645. Carries the line's sign: a negative line carries negative VAT.
  vat_amount: ZMoney = OMIT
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
  # 17xx is a förutbetald kostnad (months from the invoice on), 29xx an upplupen kostnad (months before it).
  accrual_balance_account: ExpenseAccrualAccount | None = None
  dimensions: DimensionsBagSchema = OMIT

  @zod_refine
  def _refine(self) -> "CreateSupplierInvoiceItemSchema":
    ctx = RefineCtx()
    if self.vat_amount is not None and to_double(self.vat_amount) != 0:
      line_total = _line_total(self.amount, self.quantity, self.unit_price)
      vat_rate = self.vat_rate if self.vat_rate is not None else 0.25
      vat_amount = to_double(self.vat_amount)
      # 1-öre tolerance covers POS rounding.
      if _sign(vat_amount) != _sign(line_total) or not round_ore_double(abs(vat_amount)) <= round_ore_double(abs(net_vat(line_total, vat_rate)) + 0.01):
        ctx.add("vat_amount must have the sign of the line and cannot exceed line_total × vat_rate", ["vat_amount"])
    validate_accrual_period(self.accrual_period_start, self.accrual_period_end, ctx)
    if (self.accrual_period_start or self.accrual_period_end) and _line_total(self.amount, self.quantity, self.unit_price) <= 0:
      ctx.add("Endast rader med positivt belopp kan periodiseras", ["accrual_period_start"])
    ctx.done()
    return self


# The supplier's own invoice number, stored exactly as given; a value with no visible character is refused as the
# database refuses it (supplier_invoices_number_not_blank).
type SupplierInvoiceNumber = Annotated[ZString, min_len(1, "Supplier invoice number is required"), regex(r"\S", "Supplier invoice number is required")]


def add_self_billing_number_issues(invoice: Any, ctx: RefineCtx) -> None:
  """The supplier's own number is required on an ordinary invoice and refused on a self-billing one, whose number
  the database assigns (crm#1367); the agreement reference belongs to a self-billing invoice only."""
  sent = invoice.model_fields_set
  if invoice.is_self_billed:
    if "supplier_invoice_number" in sent:
      ctx.add("A self-billing invoice takes its number from the company series: omit supplier_invoice_number", ["supplier_invoice_number"])
    return
  if "supplier_invoice_number" not in sent:
    ctx.add("Supplier invoice number is required", ["supplier_invoice_number"])
  if "self_billing_agreement_ref" in sent:
    ctx.add("self_billing_agreement_ref is only accepted with is_self_billed", ["self_billing_agreement_ref"])


class CreateSupplierInvoiceSchema(ZodModel):
  supplier_id: Uuid
  document_id: Uuid = OMIT
  # Required, except on a self-billing invoice, which takes its number from the company's own series.
  supplier_invoice_number: SupplierInvoiceNumber = OMIT
  # Självfaktura (crm#1367): issued in the supplier's name under a prior agreement (ML 2023:200 17 kap 15 §).
  is_self_billed: ZBool = OMIT
  self_billing_agreement_ref: Annotated[ZString, trim(), min_len(1), max_len(128)] = OMIT
  invoice_date: IsoDate
  # Omitted: invoice_date + the supplier's default_payment_terms (30 days when unset).
  due_date: IsoDate = OMIT
  delivery_date: OptionalIsoDateOrEmpty = OMIT
  currency: CurrencySchema = OMIT
  exchange_rate: ExchangeRate = OMIT
  vat_treatment: VatTreatmentSchema = OMIT
  reverse_charge: ZBool = OMIT
  # Under reverse charge from a supplier in another EU country: goods (ruta 20) or services (ruta 21).
  reverse_charge_kind: SupplierInvoiceReverseChargeKind = OMIT
  payment_reference: ZString = OMIT
  notes: ZString = OMIT
  ore_rounding: ZBool = OMIT
  paid_with_private_funds: ZBool = OMIT
  employee_id: Uuid | None = None
  claimant_name: Annotated[ZString, trim(), max_len(200)] = OMIT
  inbox_item_id: Uuid | None = None
  payment_date: IsoDate = OMIT
  default_dimensions: DimensionsBagSchema = OMIT
  # The VAT per rate the supplier's document states, spread onto the lines (lib/vat/document-vat.ts, crm#1367).
  vat_breakdown: SupplierVatBreakdownSchema = OMIT
  items: Annotated[list[CreateSupplierInvoiceItemSchema], min_len(1, "At least one item is required")]

  @zod_refine
  def _refine(self) -> "CreateSupplierInvoiceSchema":
    ctx = RefineCtx()
    add_self_billing_number_issues(self, ctx)
    # The invoice's vat_treatment decides the rate a line without vat_rate books at (issue #2553).
    treatment = self.vat_treatment
    deducts = treatment_deducts_input_vat(treatment)
    treatment_rate = default_vat_rate_for_treatment(treatment)
    shown = "undefined" if treatment is None else treatment
    if self.vat_breakdown and (not deducts or self.reverse_charge is True or treatment == "reverse_charge"):
      ctx.add("vat_breakdown is only accepted on an invoice that charges Swedish VAT (not reverse charge, exempt or export)", ["vat_breakdown"])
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
      max_vat = abs(net_vat(line_total, treatment_rate))
      if round_ore_double(abs(to_double(item.vat_amount))) > round_ore_double(max_vat + 0.01):
        from api.common.js_json import js_number

        ctx.add(f"vat_amount cannot exceed line_total × the vat_treatment rate ({js_number(treatment_rate)})", ["items", index, "vat_amount"])

    # Periodisering: a period only in the invoice month books the cost to 17xx and straight back in the same month.
    for index in invoice_month_only_accrual_rows(self.invoice_date, self.items):
      ctx.add("Perioden måste omfatta en annan månad än fakturamånaden", ["items", index, "accrual_period_end"])

    # An upplupen kostnad (29xx) is the cost of months before the invoice month: a period reaching it is refused.
    if not is_iso_date_shaped(self.invoice_date):
      ctx.done()
      return self
    for index, item in enumerate(self.items):
      if not is_accrued_cost_account(item.accrual_balance_account) or not item.accrual_period_end:
        continue
      if period_ends_before_invoice_month(item.accrual_period_end, self.invoice_date):
        continue
      ctx.add(
        "En upplupen kostnad (29xx) måste avse månader före fakturamånaden. Dela raden: "
        + "månaderna före fakturamånaden på 29xx och resten som förutbetald kostnad (17xx) eller direkt på kostnadskontot.",
        ["items", index, "accrual_period_end"],
      )

    # The opposite (accounted#113): a förutbetald kostnad (17xx) of months that ended before the invoice month.
    for index, item in enumerate(self.items):
      if not item.accrual_period_start or not item.accrual_balance_account:
        continue
      suggested = past_period_deferral_suggestion("expense", item.account_number, item.accrual_balance_account, item.accrual_period_end, self.invoice_date)
      if not suggested:
        continue
      ctx.add(
        f"Perioden slutar före fakturamånaden, så kostnaden är en upplupen kostnad: välj {suggested} i stället för "
        + f"{item.accrual_balance_account}, så bokförs varje månad i sin egen månad. På 17xx skulle hela beloppet bokföras på fakturadatumet.",
        ["items", index, "accrual_balance_account"],
      )
    ctx.done()
    return self


class SupplierInvoiceExistsQuerySchema(ZodModel):
  """Pre-submit duplicate lookup: the number, the payment reference or both, and the invoice date and amount to pay
  (with its currency, SEK when omitted) to find the same document among the invoices with the reference."""

  supplier_id: Uuid
  number: Annotated[ZString, min_len(1), max_len(200)] = OMIT
  reference: Annotated[ZString, min_len(1), max_len(200)] = OMIT
  invoice_date: IsoDate = OMIT
  total: ZCoerceNumber = OMIT
  currency: CurrencySchema = OMIT

  @zod_refine
  def _refine(self) -> "SupplierInvoiceExistsQuerySchema":
    ctx = RefineCtx()
    if "number" not in self.model_fields_set and "reference" not in self.model_fields_set:
      ctx.add("number or reference is required", ["number"])
    ctx.done()
    return self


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
  supplier_invoice_number: SupplierInvoiceNumber = OMIT
  invoice_date: IsoDate = OMIT
  due_date: IsoDate = OMIT
  delivery_date: OptionalIsoDateOrEmpty = OMIT
  payment_reference: ZString = OMIT
  notes: ZString = OMIT
  # "Dras automatiskt" (crm#1463): the supplier debits the invoice itself, so it stays out of to-pay lists.
  auto_debit: ZBool = OMIT


class SupplierInvoiceItemAccountSchema(ZodModel):
  """PATCH /supplier-invoices/{id}/items/{itemId}: move one line to another expense account."""

  account_number: AccountNumber


# No format: the company's bank decides the file form (pain.001, or the LB file for a bank that takes no pain.001).
# An old client's `format` is stripped like any unknown key.
class PreviewSupplierPaymentBatchSchema(ZodModel):
  ids: Annotated[list[Uuid], min_len(1), max_len(100)]


class SupplierPaymentBatchItemInputSchema(ZodModel):
  supplier_invoice_id: Uuid
  amount: Annotated[ZMoney, gt(0)] = OMIT
  payment_date: IsoDate = OMIT


class CreateSupplierPaymentBatchSchema(ZodModel):
  items: Annotated[list[SupplierPaymentBatchItemInputSchema], min_len(1), max_len(100)]
  confirm_already_batched: ZBool = OMIT


class SupplierPaymentBatchListQuerySchema(ZodModel):
  status: Literal["created", "cancelled", "all"] = "all"
  limit: Annotated[ZCoerceInt, gte(1), lte(100)] = 50
  offset: Annotated[ZCoerceInt, gte(0)] = 0
