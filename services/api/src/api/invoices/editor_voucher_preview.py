"""Port of src/lib/invoices/editor/voucher-preview.ts: the verifikation the editor's send confirm shows before anything
exists, the same proposal SendInvoiceDialog shows for a saved draft (propose_send_lines), fed from the form instead of
a stored invoice. Display only: the send route books through the generator. Computed in the TS's doubles.

The browser renders these in Accounted (the send confirm and the credit page); the web copy is the web chunk's
(EXECUTOR web-copy rule). The input keeps the TS's camelCase keys (DraftVoucherInput).
"""

import math
from collections.abc import Iterable, Mapping
from typing import Any

from api.bookkeeping.propose_send_lines import propose_send_lines
from api.invoices.build_credit_note import build_credit_note_fields, build_credit_note_item, credit_note_number, credit_note_original_reference
from api.invoices.line_amounts import compute_line_net
from api.money import js_math_round, round_ore_double, to_double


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


def propose_draft_send_lines(input_: Mapping[str, Any]) -> list[dict[str, Any]]:
  """proposeDraftSendLines: the proposed lines (FormLine rows), or [] when there is nothing to show: no priced rows, or
  a foreign currency (the SEK amounts need the rate the send fetches). `input_`: {invoiceNumber, currency,
  vatTreatment (the customer's VAT rule), vatRegistered (a non-momsregistrerad seller charges no VAT: every rate is 0),
  defaultVatRate (a line without a rate falls back to it), items: [{line_type?, quantity?, unit_price?,
  discount_percent?, vat_rate?, deduction_type?, work_type?}], defaultDimensions?, entityType}."""
  if input_["currency"] != "SEK":
    return []
  items: list[dict[str, Any]] = []
  for index, item in enumerate(input_["items"]):
    is_text = item.get("line_type") == "text"
    quantity = 0.0 if is_text else _number_or_zero(item.get("quantity"))
    unit_price = 0.0 if is_text else _number_or_zero(item.get("unit_price"))
    discount = item.get("discount_percent")
    vat_rate = item.get("vat_rate")
    rate = to_double(input_["defaultVatRate"] if vat_rate is None else vat_rate) if input_["vatRegistered"] else 0.0
    # The write path's arithmetic (build-invoice-write): net of the line discount, VAT rounded per line.
    line_total = compute_line_net(quantity, unit_price, discount)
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
      "vat_amount": js_math_round(line_total * rate / 100 * 100) / 100,
      "deduction_type": item.get("deduction_type"),
      "work_type": item.get("work_type"),
    }
    if discount is not None:
      row["discount_percent"] = discount
    items.append(row)
  priced = [item for item in items if item["line_type"] != "text"]
  if not priced:
    return []
  subtotal = round_ore_double(_js_sum(item["line_total"] for item in priced))
  vat_amount = round_ore_double(_js_sum(item["vat_amount"] for item in priced))
  return propose_send_lines(
    {
      "invoice": {
        "id": "draft",
        "invoice_number": input_.get("invoiceNumber"),
        "total": round_ore_double(subtotal + vat_amount),
        "subtotal": subtotal,
        "vat_amount": vat_amount,
        "currency": input_["currency"],
        "vat_treatment": input_["vatTreatment"],
        "items": items,
        "default_dimensions": input_.get("defaultDimensions"),
      },
      "entityType": input_["entityType"],
    }
  )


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
