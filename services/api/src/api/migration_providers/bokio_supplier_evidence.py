"""What a Bokio supplier invoice's voucher proves about its VAT (port of src/lib/providers/bokio/supplier-evidence.ts)."""

import math
from collections.abc import Iterable, Mapping
from typing import Any, Final, Literal

from api.bookkeeping.gross_split import net_vat
from api.common.invariants import is_account_number
from api.migration_providers.bokio_attachments import BokioVoucherEvidence
from api.migration_providers.provider_dto import CREDIT_NOTE_TYPE_CODE, Dto, amount
from api.money import from_double, js_math_round, round_ore_double, to_double

_VAT_RATES: Final = (0.0, 6.0, 12.0, 25.0)
_INPUT_VAT_ACCOUNTS: Final = ("2640", "2641")

type _VoucherKind = Literal["registration", "cash_purchase", "settlement", "unsupported"]


def _same(a: float, b: float) -> bool:
  return math.isfinite(a) and math.isfinite(b) and js_math_round(a * 100) == js_math_round(b * 100)


def _total(values: Iterable[float]) -> float:
  """The doubles summed left to right, as reduce does: sum() compensates."""
  total = 0.0
  for value in values:
    total += value
  return total


def _net(line: Mapping[str, Any]) -> float:
  return to_double(line["lineExtensionAmount"]["value"])


def _line_vat(net: float, rate: float) -> float:
  return net_vat(net, rate / 100)


def _line_is_valid(line: Mapping[str, Any]) -> bool:
  rate, price, quantity = line.get("taxPercent"), line.get("unitPrice"), line.get("quantity")
  return (
    math.isfinite(_net(line))
    and _net(line) >= 0
    and (rate is None or (math.isfinite(rate) and rate >= 0))
    and price is not None
    and math.isfinite(price["value"])
    and quantity is not None
    and math.isfinite(quantity)
    and quantity > 0
  )


def _is_booked_amount(value: Any) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


class _Invoice:
  """The invoice's own statement: its net, and the VAT its lines state."""

  def __init__(self, dto: Dto) -> None:
    self.lines: list[Dto] = dto["lines"]
    self.monetary = [line for line in self.lines if _net(line) != 0]
    self.has_valid_lines = bool(self.monetary) and all(map(_line_is_valid, self.lines))
    self.net = round_ore_double(_total(map(_net, self.lines)))
    rates = [line.get("taxPercent") for line in self.monetary]
    self.states_every_rate = all(rate is not None and math.isfinite(rate) and rate >= 0 for rate in rates)
    self.stated_vat = round_ore_double(_total(_line_vat(_net(line), to_double(line.get("taxPercent") or 0)) for line in self.lines))

  def lines_with_residual_rate(self, vat: float, currency: str) -> list[Dto] | None:
    """The one line without a rate has a determinate residual. Two do not, even when their blended rate happens to equal a
    statutory one."""
    unknown = [line for line in self.monetary if line.get("taxPercent") is None]
    if len(unknown) != 1:
      return None
    residual = round_ore_double(vat - self.stated_vat)
    rates = [rate for rate in _VAT_RATES if _same(_line_vat(_net(unknown[0]), rate), residual)]
    if len(rates) != 1:
      return None
    settled = {**unknown[0], "taxPercent": from_double(rates[0]), "taxAmount": amount(from_double(residual), currency)}
    return [settled if line is unknown[0] else line for line in self.lines]


def _net_credit(items: list[dict[str, Any]], prefix: str) -> float:
  # Left to right over each term, as the TS's `n + credit - debit`.
  total = 0.0
  for item in items:
    if item["account"].startswith(prefix):
      total = total + item["credit"] - item["debit"]
  return round_ore_double(total)


def _voucher_kind(items: list[dict[str, Any]], total: float) -> _VoucherKind:
  payable, bank = _net_credit(items, "244"), _net_credit(items, "19")
  if _same(payable, total) and _same(bank, 0):
    return "registration"
  if _same(bank, total) and not any(item["account"].startswith("244") for item in items):
    return "cash_purchase"
  return "settlement" if _same(bank, total) and _same(payable, -total) else "unsupported"


def _voucher_refusal(entry: BokioVoucherEvidence) -> str | None:
  """Why the voucher itself can prove nothing."""
  if entry.reversing_journal_entry_id or entry.reversed_by_journal_entry_id:
    return "reversed_voucher"
  if not entry.items or not all(
    is_account_number(item["account"]) and _is_booked_amount(item.get("debit")) and _is_booked_amount(item.get("credit")) for item in entry.items
  ):
    return "invalid_voucher"
  debit = _total(item["debit"] for item in entry.items)
  return None if debit > 0 and _same(debit, _total(item["credit"] for item in entry.items)) else "unbalanced_voucher"


def enrich_bokio_supplier_invoice(dto: Dto, entry: BokioVoucherEvidence | None = None) -> Dto:
  """enrichBokioSupplierInvoice.

  The voucher describes the booking, not necessarily the supplier's invoice VAT. Only a source net that independently
  corroborates ordinary invoiced VAT can establish that split: reverse charge, restricted deduction and unknown line
  allocations stay unresolved. Invoice rows are never synthesised from journal lines."""
  evidence: Dto = {"version": 1, "voucherKind": "unsupported", "vatSource": "unresolved", "vatReason": "no_invoice_vat", "itemsComplete": False}
  result: Dto = {**dto, "supplierEvidence": evidence}
  if entry:
    dated = entry.ref.date is not None
    evidence |= {"sourceEntryId": entry.id, **({"entryDate": entry.ref.date} if dated else {})}
    result["sourceVoucher"] = {"series": entry.ref.series, "number": entry.ref.number, **({"date": entry.ref.date} if dated else {})}
  currency = dto["currencyCode"]
  total = to_double(dto["legalMonetaryTotal"]["payableAmount"]["value"])
  invoice = _Invoice(dto)

  def accept(vat: float, source: Literal["invoice_lines", "voucher"]) -> None:
    result["taxTotal"] = {"taxAmount": amount(from_double(vat), currency)}
    result["legalMonetaryTotal"] = {**dto["legalMonetaryTotal"], "lineExtensionAmount": amount(from_double(invoice.net), currency)}
    evidence.update(vatSource=source, vatReason="corroborated", itemsComplete=invoice.states_every_rate)
    if not invoice.states_every_rate and (lines := invoice.lines_with_residual_rate(vat, currency)):
      result["lines"] = lines
      evidence["itemsComplete"] = True

  if invoice.has_valid_lines and invoice.states_every_rate and _same(invoice.net + invoice.stated_vat, total):
    accept(invoice.stated_vat, "invoice_lines")
  if not entry:
    return result
  refusal = _judge_voucher(dto, entry, invoice, total, evidence)
  if evidence["vatSource"] == "unresolved":
    if refusal:
      evidence["vatReason"] = refusal
    else:
      accept(to_double(evidence["bookedVat"]), "voucher")
  return result


def _judge_voucher(dto: Dto, entry: BokioVoucherEvidence, invoice: _Invoice, total: float, evidence: Dto) -> str | None:
  """Writes the voucher's kind and booked VAT to the evidence; answers why it corroborates no invoice VAT, or None."""
  if dto.get("invoiceTypeCode") == CREDIT_NOTE_TYPE_CODE or dto["currencyCode"] != "SEK" or not math.isfinite(total) or total <= 0:
    return "unsupported_invoice"
  if refusal := _voucher_refusal(entry):
    return refusal
  evidence["voucherKind"] = _voucher_kind(entry.items, total)
  if evidence["voucherKind"] == "unsupported":
    return "voucher_amount_mismatch"
  if evidence["voucherKind"] == "settlement":
    return "payment_has_no_invoice_vat"
  if any(item["account"].startswith("26") and item["account"] not in _INPUT_VAT_ACCOUNTS for item in entry.items):
    return "unsupported_vat_accounts"
  booked = 0.0
  for item in entry.items:
    if item["account"] in _INPUT_VAT_ACCOUNTS:
      booked = booked + item["debit"] - item["credit"]
  booked = round_ore_double(booked)
  evidence["bookedVat"] = from_double(booked)
  if not invoice.has_valid_lines:
    return "missing_invoice_net"
  return None if booked >= 0 and _same(invoice.net + booked, total) else "invoice_net_mismatch"
