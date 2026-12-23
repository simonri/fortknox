"""Port of src/lib/invoices/editor/voucher-preview.ts: the verifikation the editor's send confirm shows before anything
exists, the same proposal SendInvoiceDialog shows for a saved draft (propose_send_lines), fed from the form instead of
a stored invoice. Display only: the send route books through the generator. Computed in the TS's doubles.

The browser renders these in Accounted (the send confirm and the credit page); the web copy is the web chunk's
(EXECUTOR web-copy rule). The input keeps the TS's camelCase keys (DraftVoucherInput).
"""

import math
from collections.abc import Iterable, Mapping
from typing import Any

from api.bookkeeping.accruals_accounts import DEFAULT_DEFERRED_REVENUE_ACCOUNT, is_accrued_income_account, item_has_accrual
from api.bookkeeping.accruals_compute import accrued_cost_release_dates, deferral_release_date, list_calendar_months, max_iso_date
from api.bookkeeping.invoice_line_vat_treatment import is_zero_rated_invoice_treatment, resolve_line_vat_treatment
from api.bookkeeping.invoice_lines import build_invoice_cash_lines
from api.bookkeeping.propose_send_lines import propose_send_lines
from api.invoices.build_credit_note import build_credit_note_fields, build_credit_note_item, credit_note_number, credit_note_original_reference
from api.invoices.line_amounts import compute_line_net, compute_line_vat
from api.money import round_ore_double, to_double


def _number_or_zero(value: Any) -> float:
  """`Number(value) || 0`: null, undefined, NaN and unparseable read 0."""
  if value is None:
    return 0.0
  try:
    n = to_double(value)
  except (ArithmeticError, ValueError, TypeError):
    return 0.0
  return 0.0 if math.isnan(n) else n


def _js_sum(values: Iterable[float]) -> float:
  """`reduce((sum, x) => sum + x, 0)`: plain left-to-right double addition (Python's sum compensates)."""
  total = 0.0
  for value in values:
    total += value
  return total


def _draft_invoice(input_: Mapping[str, Any]) -> dict[str, Any] | None:
  """draftInvoice: the form as a stored invoice row, or None when it cannot be stated in kronor (a foreign currency) or
  prices nothing."""
  if input_["currency"] != "SEK":
    return None
  items: list[dict[str, Any]] = []
  for index, item in enumerate(input_["items"]):
    is_text = item.get("line_type") == "text"
    quantity = 0.0 if is_text else _number_or_zero(item.get("quantity"))
    unit_price = 0.0 if is_text else _number_or_zero(item.get("unit_price"))
    discount = item.get("discount_percent")
    vat_rate = item.get("vat_rate")
    rate = to_double(input_["defaultVatRate"] if vat_rate is None else vat_rate) if input_["vatRegistered"] else 0.0
    # The write path's arithmetic (build-invoice-write): net of the line discount, VAT rounded per line. The net is
    # rounded here until compute_line_net rounds an undiscounted line itself (invoicing.delta.07).
    line_total = round_ore_double(compute_line_net(quantity, unit_price, discount))
    # Periodisering as the write path stores it: never on a text or ROT/RUT row, the account only with both dates, 2970
    # when none was picked.
    deferred = not is_text and not item.get("deduction_type") and item_has_accrual(item)
    row: dict[str, Any] = {
      "id": f"draft-{index}",
      "invoice_id": "draft",
      "sort_order": index,
      "line_type": "text" if is_text else "product",
      "description": "",
      "quantity": quantity,
      "unit": "",
      "unit_price": unit_price,
      "line_total": line_total,
      "vat_rate": rate,
      "vat_amount": compute_line_vat(line_total, rate),
      "deduction_type": item.get("deduction_type"),
      "work_type": item.get("work_type"),
      "revenue_account": None if is_text else item.get("revenue_account"),
      "accrual_period_start": item.get("accrual_period_start") if deferred else None,
      "accrual_period_end": item.get("accrual_period_end") if deferred else None,
      "accrual_balance_account": (item.get("accrual_balance_account") or DEFAULT_DEFERRED_REVENUE_ACCOUNT) if deferred else None,
      "dimensions": {} if is_text else (item.get("dimensions") or {}),
    }
    if discount is not None:
      row["discount_percent"] = discount
    items.append(row)
  priced = [item for item in items if item["line_type"] != "text"]
  if not priced:
    return None
  subtotal = round_ore_double(_js_sum(item["line_total"] for item in priced))
  vat_amount = round_ore_double(_js_sum(item["vat_amount"] for item in priced))
  return {
    "id": "draft",
    "invoice_number": input_.get("invoiceNumber"),
    "total": round_ore_double(subtotal + vat_amount),
    "subtotal": subtotal,
    "vat_amount": vat_amount,
    "currency": input_["currency"],
    "vat_treatment": input_["vatTreatment"],
    "items": items,
    "default_dimensions": input_.get("defaultDimensions"),
  }


def propose_draft_send_lines(input_: Mapping[str, Any]) -> list[dict[str, Any]]:
  """proposeDraftSendLines: the proposed lines (FormLine rows), or [] when there is nothing to show: no priced rows, or
  a foreign currency (the SEK amounts need the rate the send fetches). `input_`: {invoiceNumber, invoiceDate, currency,
  vatTreatment (the customer's VAT rule), vatRegistered (a non-momsregistrerad seller charges no VAT: every rate is 0),
  defaultVatRate (a line without a rate falls back to it), items: [{line_type?, quantity?, unit_price?,
  discount_percent?, vat_rate?, deduction_type?, work_type?, revenue_account?, accrual_period_start?,
  accrual_period_end?, accrual_balance_account?, dimensions?}], defaultDimensions?, entityType}."""
  invoice = _draft_invoice(input_)
  if invoice is None:
    return []
  return propose_send_lines({"invoice": invoice, "entityType": input_["entityType"]})


def propose_draft_cash_lines(input_: Mapping[str, Any], settlement_account_number: str, *, defer_deduction_share: bool = False) -> list[dict[str, Any]]:
  """proposeDraftCashLines: the kontantfaktura's one verifikat (crm#1281), shown by the editor's "Redan betald" confirm:
  the payment account debit against revenue and output VAT, from build_invoice_cash_lines, the generator the payment at
  issue books with. [] under the same conditions as propose_draft_send_lines. `defer_deduction_share` as the payment
  passes it: true for a kontantmetod company (a ROT/RUT invoice's two steps)."""
  invoice = _draft_invoice(input_)
  if invoice is None:
    return []
  built = build_invoice_cash_lines(invoice, input_["entityType"], None, settlement_account_number, None, None, {"deferDeductionShare": defer_deduction_share})
  rows = [
    {
      "account_number": line["account_number"],
      "debit_amount": round_ore_double(to_double(line.get("debit_amount") or 0)),
      "credit_amount": round_ore_double(to_double(line.get("credit_amount") or 0)),
    }
    for line in built["lines"]
  ]
  return [row for row in rows if row["debit_amount"] != 0 or row["credit_amount"] != 0]


def draft_accrual_entry_dates(input_: Mapping[str, Any]) -> list[str]:
  """draftAccrualEntryDates: the dates of the periodisering entries the send books after the verifikat, in date order,
  before any lock date moves one: an upplupen intäkt (17xx) on the last day of each month of its period, a förutbetald
  intäkt on the first of each month but never before the invoice date. Reverse charge and export rows are never
  deferred. [] under the same conditions as propose_draft_send_lines."""
  invoice = _draft_invoice(input_)
  if invoice is None:
    return []
  dates: list[str] = []
  for item in invoice["items"]:
    start, end = item["accrual_period_start"], item["accrual_period_end"]
    # _draft_invoice already cleared the period on rows the send never defers.
    if not start or not end or is_zero_rated_invoice_treatment(resolve_line_vat_treatment(item["vat_rate"], input_["vatTreatment"])):
      continue
    if is_accrued_income_account(item["accrual_balance_account"]):
      dates.extend(accrued_cost_release_dates(start, end))
    else:
      dates.extend(max_iso_date(deferral_release_date(month, None), input_["invoiceDate"]) for month in list_calendar_months(start, end))
  return sorted(dates)


def propose_credit_note_send_lines(original: Mapping[str, Any], options: Mapping[str, Any]) -> list[dict[str, Any]]:
  """proposeCreditNoteSendLines: the reversal the credit page's confirm shows, the kreditfaktura POST /invoices creates
  for `original` (with its items), proposed as SendInvoiceDialog proposes a saved credit note. [] when it cannot be
  stated in kronor before it exists (a foreign original without its rate) or the original has no number to refer to.
  `options`: {entityType, today}."""
  reference = credit_note_original_reference(original)
  if not reference:
    return []
  fields = build_credit_note_fields(original, original_reference=reference, reason=None, today=options["today"])
  items = [{**build_credit_note_item("credit-preview", item), "id": f"credit-{index}"} for index, item in enumerate(original["items"])]
  try:
    return propose_send_lines(
      {
        "invoice": {
          "id": "credit-preview",
          "invoice_number": credit_note_number(reference),
          "total": fields["total"],
          "total_sek": fields["total_sek"],
          "subtotal": fields["subtotal"],
          "subtotal_sek": fields["subtotal_sek"],
          "vat_amount": fields["vat_amount"],
          "vat_amount_sek": fields["vat_amount_sek"],
          "currency": fields["currency"],
          "exchange_rate": fields["exchange_rate"],
          "vat_treatment": fields["vat_treatment"],
          "delivery_country": fields["delivery_country"],
          "credited_invoice_id": fields["credited_invoice_id"],
          "items": items,
          "default_dimensions": fields["default_dimensions"],
        },
        "entityType": options["entityType"],
      }
    )
  except Exception:
    # A missing FX rate on a foreign original: the confirm says how it books instead.
    return []
