"""Provider DTOs mapped to our rows (port of src/extensions/general/arcim-migration/lib/entity-mapper.ts, started early
by import_export.api.02 with the company card /preview shows and the two invoice mappers the completion passes need; the
customer and supplier registers and the exchange-rate index are import_export.api.03's).

A DTO is a dict under its TS keys (src/lib/providers/dto.ts); a mapped row is a dict of our columns, amounts as Decimal."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal

from api.common.invariants.account_number import is_account_number
from api.common.shared_types import CURRENCIES, ExchangeRate
from api.common.zod import js_trim
from api.migration_providers.amounts import line_vat_from_percent, sum_line_vat
from api.migration_providers.settlement import NOTHING_SETTLED, resolve_invoice_settlement
from api.money import Number, from_double, round_ore, sum_ore, to_double
from api.vat.vat_rate_unit import normalize_vat_rate_to_fraction

CREDIT_NOTE_TYPE_CODE: Final = "381"
"""UNCL1001 document type of a kreditfaktura: the value `invoiceTypeCode` is read for."""

_ZERO: Final = Decimal(0)


def _dec(value: Number) -> Decimal:
  return from_double(to_double(value))


# ── VAT of an imported invoice ────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _InvoiceVat:
  subtotal: Decimal
  vat_amount: Decimal
  rate: int | None
  """Percent (25 / 12 / 6 / 0), or None when no evidence established it."""
  treatment: str
  unresolved: bool
  """True when neither a VAT total, line VAT, nor a net could be found."""


_SWEDISH_VAT_RATES: Final = (25, 12, 6, 0)


def _snap_to_swedish_rate(ratio: Decimal) -> int | None:
  """An observed ratio (25 or 0.25, with the provider's rounding) as a statutory rate, or None for one matching none: a
  foreign invoice may legitimately carry 19 %."""
  percent = ratio if ratio > 1 else ratio * 100
  return next((rate for rate in _SWEDISH_VAT_RATES if abs(percent - rate) < Decimal("0.5")), None)


def _treatment_for_rate(rate: Number, currency_code: str | None) -> str:
  """A 0 % rate is ambiguous in the source (momsfritt, omvänd skattskyldighet, export); currency is the only signal
  here, so a non-SEK invoice reads as export and a SEK one as exempt."""
  named = {25: "standard_25", 12: "reduced_12", 6: "reduced_6"}.get(rate)  # type: ignore[call-overload]
  return named or ("export" if currency_code and currency_code != "SEK" else "exempt")


def _value(amount: Mapping[str, Any] | None) -> Any:
  return None if amount is None else amount.get("value")


def _carries_no_money(line: Mapping[str, Any]) -> bool:
  return not line.get("quantity") and not _value(line.get("unitPrice")) and _value(line.get("lineExtensionAmount")) == 0


def _is_text_line(line: Mapping[str, Any]) -> bool:
  """A free-text row: the provider's own row kind where it states one, else a row with no quantity, amount or unit
  price (Fortnox ships text rows as ordinary rows of 0)."""
  return line["lineType"] == "text" if line.get("lineType") else _carries_no_money(line)


def _resolve_invoice_vat(dto: Mapping[str, Any]) -> _InvoiceVat:
  """Subtotal, VAT and rate from evidence only, in descending authority: the provider's VAT total, the per-line VAT, the
  gap between a stated net and the gross. With none of them the invoice keeps its gross and a None rate, so no reader
  mistakes silence for 25 %."""
  totals = dto["legalMonetaryTotal"]
  total = round_ore(totals["payableAmount"]["value"])
  stated_net = _value(totals.get("lineExtensionAmount"))
  net = round_ore(stated_net) if stated_net is not None else None
  lines: Sequence[Mapping[str, Any]] = dto["lines"]

  vat_amount: Decimal | None
  if dto.get("taxTotal") is not None:
    vat_amount = round_ore(dto["taxTotal"]["taxAmount"]["value"])
  else:
    vat_amount = sum_line_vat(lines)
    if vat_amount is None and net is not None:
      vat_amount = round_ore(total - net)
  if vat_amount is None:
    # The None rate is the signal the UI and the repair read; the treatment column keeps its default.
    return _InvoiceVat(subtotal=total, vat_amount=_ZERO, rate=None, treatment="standard_25", unresolved=True)

  subtotal = net if net is not None else round_ore(total - vat_amount)
  # A rate stated on a line beats one divided out of the totals, which for a mixed invoice is a blend matching no
  # statutory rate. A row that carries no money states no rate.
  stated_rates: list[Decimal] = []
  for line in lines:
    if line.get("taxPercent") is None or _is_text_line(line) or _carries_no_money(line):
      continue
    percent = _dec(line["taxPercent"])
    snapped = _snap_to_swedish_rate(percent)
    rate_of_line = percent if snapped is None else Decimal(snapped)
    if rate_of_line not in stated_rates:
      stated_rates.append(rate_of_line)

  # Mixed rates store a None rate beside a treatment, as a natively created mixed invoice does; the highest stated rate
  # decides the treatment.
  mixed = len(stated_rates) > 1
  rate: int | None = None
  if len(stated_rates) == 1:
    rate = _snap_to_swedish_rate(stated_rates[0])
  elif not mixed and subtotal > 0:
    rate = _snap_to_swedish_rate(vat_amount / subtotal)
  treatment_rate: Number | None = max(stated_rates) if mixed else rate
  return _InvoiceVat(
    subtotal=subtotal,
    vat_amount=vat_amount,
    rate=rate,
    treatment=_treatment_for_rate(treatment_rate, dto.get("currencyCode")) if treatment_rate is not None else "standard_25",
    unresolved=False,
  )


# ── Currency conversion ───────────────────────────────────────────────────────────────────────────────────────────
# A DTO carries no exchange rate and no SEK amount, so a foreign document's SEK value is established at the rate of its
# own date. It is räkenskapsinformation (BFL 7 kap): never today's rate, never a fabricated 1:1.

type FxRateIndex = Mapping[str, ExchangeRate]
"""Pre-resolved rates, keyed by fx_rate_key."""


@dataclass(frozen=True, slots=True)
class FxUnresolved:
  currency: str
  date: str
  """The document's own date, the date a rate was needed for."""
  reason: Literal["unsupported_currency", "rate_unavailable"]


@dataclass(frozen=True, slots=True)
class _Fx:
  rate: Decimal | None = None
  rate_date: str | None = None
  sek_factor: Decimal | None = None
  """1 for a SEK document, the rate for a converted one, None when no conversion could be established."""
  unresolved: FxUnresolved | None = None


def fx_rate_key(currency_code: str, iso_date: str) -> str:
  return f"{currency_code.upper()}|{iso_date}"


def _iso_day(value: str | None) -> str | None:
  return value[:10] if value and re.match(r"\d{4}-\d{2}-\d{2}", value, re.ASCII) else None


def _resolve_fx(currency_code: str | None, issue_date: str | None, rates: FxRateIndex | None) -> _Fx:
  """Without an index a foreign document is reported as rate_unavailable, never converted 1:1."""
  code = (currency_code or "SEK").upper()
  if code == "SEK":
    return _Fx(sek_factor=Decimal(1))
  day = _iso_day(issue_date)
  if code not in CURRENCIES:
    return _Fx(unresolved=FxUnresolved(code, day or "", "unsupported_currency"))
  if not day:
    return _Fx(unresolved=FxUnresolved(code, issue_date or "", "rate_unavailable"))
  hit = (rates or {}).get(fx_rate_key(code, day))
  if hit is None or not hit["rate"] > 0:
    return _Fx(unresolved=FxUnresolved(code, day, "rate_unavailable"))
  return _Fx(rate=hit["rate"], rate_date=hit["date"], sek_factor=hit["rate"])


def _to_sek(amount: Decimal, sek_factor: Decimal | None) -> Decimal | None:
  return None if sek_factor is None else round_ore(to_double(amount) * to_double(sek_factor))


# ── Invoices ──────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class MappedInvoice:
  invoice: dict[str, Any]
  items: list[dict[str, Any]]
  fx_unresolved: FxUnresolved | None
  """Set only for a foreign document whose SEK value could not be established: imported with a null rate, so every
  booking path refuses it, and reported."""
  vat_unresolved: bool
  """The payload established no VAT at all."""
  credit_note_unlinked: bool
  """An imported kreditfaktura: the row as mapped carries no pointer at the invoice it credits."""
  credited_invoice_ref: dict[str, Any] | None
  """The credited invoice as the provider named it, for the importer's pairing pass."""
  rows_mismatch: bool = False
  """map_supplier_invoice: the provider's rows contradict the invoice the same payload states, so `items` is empty."""
  rows_unaccounted: bool = False
  """map_supplier_invoice: a row carried no account, so `items` is empty; no account is guessed."""


def _negate(value: Decimal) -> Decimal:
  return _ZERO if value == 0 else -value


def _with_absolute_amounts(dto: Mapping[str, Any]) -> dict[str, Any]:
  """A kreditfaktura stated in magnitudes: what it would read as if it were the invoice it reverses. Fortnox and Visma
  report one with negative amounts, Bokio with magnitudes beside type 381; both land on one convention.

  The rows flip together, by the one factor that makes their net non-negative, and keep their sign relative to each
  other: a credit note can credit goods and charge a return fee. The unit price stays a magnitude, the quantity carries
  the row's sign. The header flips as one unit too, by the sign of its total: its VAT need not share it. A zero total
  states no direction, so its figures keep their absolute values."""

  def with_value(amount: Mapping[str, Any], value: Decimal) -> dict[str, Any]:
    return {**amount, "value": value}

  def absolute(amount: Mapping[str, Any]) -> dict[str, Any]:
    return with_value(amount, abs(_dec(amount["value"])))

  def flipped(amount: Mapping[str, Any], factor: int) -> dict[str, Any]:
    value = _dec(amount["value"])
    return with_value(amount, _ZERO if value == 0 else value * factor)

  totals = dto["legalMonetaryTotal"]
  row_net = sum_ore(line["lineExtensionAmount"]["value"] for line in dto["lines"])
  payable = _dec(totals["payableAmount"]["value"])
  factor = -1 if (row_net < 0 if row_net != 0 else payable < 0) else 1
  header_total = round_ore(payable)

  def header_oriented(amount: Mapping[str, Any]) -> dict[str, Any]:
    return absolute(amount) if header_total == 0 else flipped(amount, -1 if header_total < 0 else 1)

  lines = []
  for line in dto["lines"]:
    extension = flipped(line["lineExtensionAmount"], factor)
    quantity = line.get("quantity")
    lines.append(
      {
        **line,
        "quantity": abs(_dec(quantity)) * (-1 if extension["value"] < 0 else 1) if quantity is not None else None,
        "unitPrice": absolute(line["unitPrice"]) if line.get("unitPrice") else None,
        "lineExtensionAmount": extension,
        "taxAmount": flipped(line["taxAmount"], factor) if line.get("taxAmount") else None,
      }
    )
  tax_total = dto.get("taxTotal")
  net = totals.get("lineExtensionAmount")
  return {
    **dto,
    "lines": lines,
    "taxTotal": {**tax_total, "taxAmount": header_oriented(tax_total["taxAmount"])} if tax_total else None,
    "legalMonetaryTotal": {
      **totals,
      "lineExtensionAmount": header_oriented(net) if net else None,
      "payableAmount": absolute(totals["payableAmount"]),
    },
  }


_SALES_STATUS: Final = {
  "draft": "draft",
  "sent": "sent",
  "booked": "sent",
  "paid": "paid",
  "overdue": "overdue",
  "cancelled": "cancelled",
  "credited": "credited",
}


def map_sales_invoice(dto: Mapping[str, Any], user_id: str, company_id: str, customer_id: str, fx_rates: FxRateIndex | None = None) -> MappedInvoice:
  """mapSalesInvoice: a SalesInvoiceDto as an invoices row and its invoice_items."""
  is_credit_note = dto.get("invoiceTypeCode") == CREDIT_NOTE_TYPE_CODE
  amounts = _with_absolute_amounts(dto) if is_credit_note else dto

  def sign(value: Decimal) -> Decimal:
    return _negate(value) if is_credit_note else value

  total = sign(round_ore(amounts["legalMonetaryTotal"]["payableAmount"]["value"]))
  vat = _resolve_invoice_vat(amounts)
  subtotal, vat_amount = sign(vat.subtotal), sign(vat.vat_amount)

  # A kreditfaktura is never an open or paid receivable, so it gets a terminal status whatever the provider's lifecycle
  # says. A draft the source never issued and one it voided reduced nothing: those two are kept.
  source_status = dto["status"]
  if is_credit_note:
    lifecycle_status = source_status if source_status in ("draft", "cancelled") else "credited"
  else:
    lifecycle_status = _SALES_STATUS.get(source_status, "sent")
  settlement = NOTHING_SETTLED if is_credit_note else resolve_invoice_settlement(dto["paymentStatus"], source_status, total)
  fx = _resolve_fx(dto.get("currencyCode"), dto.get("issueDate"), fx_rates)

  invoice: dict[str, Any] = {
    "user_id": user_id,
    "company_id": company_id,
    "customer_id": customer_id,
    # '' would collide on the partial unique index over (company_id, invoice_number).
    "invoice_number": dto.get("invoiceNumber") or None,
    "invoice_date": dto["issueDate"],
    "due_date": dto.get("dueDate") or dto["issueDate"],
    "status": settlement.status or lifecycle_status,
    "currency": dto.get("currencyCode") or "SEK",
    "exchange_rate": fx.rate,
    "exchange_rate_date": fx.rate_date,
    "subtotal": subtotal,
    "subtotal_sek": _to_sek(subtotal, fx.sek_factor),
    "vat_amount": vat_amount,
    "vat_amount_sek": _to_sek(vat_amount, fx.sek_factor),
    "total": total,
    "total_sek": _to_sek(total, fx.sek_factor),
    "vat_treatment": vat.treatment,
    "vat_rate": vat.rate,
    "your_reference": None,
    "our_reference": None,
    "notes": _credit_note_note(dto.get("note"), dto.get("creditedInvoiceRef")) if is_credit_note else (dto.get("note") or None),
    # A kreditfaktura is an invoice row with reversed amounts, not a document type of its own.
    "document_type": "invoice",
    "paid_at": settlement.paid_at,
    "paid_amount": settlement.paid_amount,
    "remaining_amount": settlement.remaining_amount,
  }
  return MappedInvoice(
    invoice=invoice,
    items=[_map_sales_invoice_line(line, index, vat.rate, is_credit_note) for index, line in enumerate(amounts["lines"])],
    fx_unresolved=fx.unresolved,
    vat_unresolved=vat.unresolved,
    credit_note_unlinked=is_credit_note,
    credited_invoice_ref=dto.get("creditedInvoiceRef") if is_credit_note else None,
  )


def _credit_note_note(provider_note: str | None, ref: Mapping[str, Any] | None) -> str:
  """The durable note of a migrated kreditfaktura: ML 17 kap 22-23 § and BFL 5 kap 6-7 § require a legible reference to
  the original, so the credited number is written on the record, or its absence disclosed, below the provider's note."""
  credited_number = js_trim((ref or {}).get("invoiceNumber") or "")
  if credited_number:
    disclosure = f"Kreditfaktura importerad vid systembyte. Krediterar faktura {credited_number} i källsystemet."
  else:
    disclosure = (
      "Kreditfaktura importerad vid systembyte. Referens till ursprungsfakturan saknas: källsystemet skickade ingen sådan referens vid migreringen."
    )
  existing = js_trim(provider_note or "")
  return f"{existing}\n\n{disclosure}" if existing else disclosure


def _map_sales_invoice_line(line: Mapping[str, Any], index: int, invoice_rate: int | None, is_credit_note: bool) -> dict[str, Any]:
  """One invoice_items row; vat_rate is a percent here, unlike supplier_invoice_items'. `invoice_rate` is used only when
  the line states none. A kreditfaktura reverses quantity, line total and VAT and keeps the unit price and rate positive."""
  description = line.get("description") or line.get("itemName") or ""
  if _is_text_line(line):
    return {
      "sort_order": index + 1,
      "description": description,
      "quantity": _ZERO,
      "unit": line.get("unitCode") or "st",
      "unit_price": _ZERO,
      "line_total": _ZERO,
      "vat_rate": 0,
      "vat_amount": _ZERO,
      "line_type": "text",
    }

  def sign(value: Decimal) -> Decimal:
    return _negate(value) if is_credit_note else value

  extension = line["lineExtensionAmount"]["value"]
  line_total = round_ore(extension)
  rate = _snap_to_swedish_rate(_dec(line["taxPercent"])) if line.get("taxPercent") is not None else invoice_rate
  stated_vat = _value(line.get("taxAmount"))
  vat_amount = stated_vat if stated_vat is not None else line_vat_from_percent(line_total, rate)
  unit_price = _value(line.get("unitPrice"))
  unit = line.get("unitCode")
  return {
    "sort_order": index + 1,
    "description": description,
    "quantity": sign(_dec(line.get("quantity") or 1)),
    # An empty unit is a stated "no unit"; the default only when the source said nothing.
    "unit": unit if unit is not None else "st",
    "unit_price": round_ore(unit_price if unit_price is not None else extension),
    "line_total": sign(line_total),
    "vat_rate": rate if rate is not None else 0,
    "vat_amount": sign(round_ore(vat_amount if vat_amount is not None else 0)),
    "line_type": "product",
  }


def _supplier_invoice_rows(dto: Mapping[str, Any]) -> Mapping[str, Any]:
  """A supplier invoice's own rows: its kontering without the voucher legs the booking engine writes itself.

  Visma and Fortnox send the registration voucher's rows, cost and VAT against the payable, while every reader of
  supplier_invoice_items books each item as a cost line and writes the payable leg itself. So the payable leg (244x)
  always goes, and the VAT leg (26xx) goes when the provider also states a non-zero VAT elsewhere. When the rows are the
  only record of the VAT they stay, reverse-charge pairs included. Rows without an account are never touched."""

  def account(line: Mapping[str, Any]) -> str:
    return line.get("accountNumber") or ""

  without_payable = [line for line in dto["lines"] if not account(line).startswith("244")]
  stated = _resolve_invoice_vat({**dto, "lines": without_payable})
  vat_stated_elsewhere = not stated.unresolved and stated.vat_amount != 0
  lines = [line for line in without_payable if not account(line).startswith("26")] if vat_stated_elsewhere else without_payable
  return dto if len(lines) == len(dto["lines"]) else {**dto, "lines": lines}


ROWS_TOLERANCE_KR: Final = 1
"""How far rows may disagree with their header, net and VAT each, before none of them are stored: öresavrundning and
per-row VAT rounding stay inside it, a row set off by a leg of the voucher does not."""


def rows_total(items: Sequence[Mapping[str, Any]], column: str) -> Decimal:
  return sum((item[column] for item in items), _ZERO)


def rows_contradict_header(items: Sequence[Mapping[str, Any]], subtotal: Decimal, vat_amount: Decimal) -> bool:
  return abs(rows_total(items, "line_total") - subtotal) > ROWS_TOLERANCE_KR or abs(rows_total(items, "vat_amount") - vat_amount) > ROWS_TOLERANCE_KR


_SUPPLIER_STATUS: Final = {
  "draft": "registered",
  "sent": "registered",
  "booked": "registered",
  "paid": "paid",
  "overdue": "overdue",
  "cancelled": "credited",
  "credited": "credited",
}


def map_supplier_invoice(dto: Mapping[str, Any], user_id: str, company_id: str, supplier_id: str, fx_rates: FxRateIndex | None = None) -> MappedInvoice:
  """mapSupplierInvoice: a SupplierInvoiceDto as a supplier_invoices row and its supplier_invoice_items. A supplier
  kreditfaktura is stored in magnitudes beside is_credit_note, as Kreditera writes one: the flag carries the sign."""
  is_credit_note = dto.get("invoiceTypeCode") == CREDIT_NOTE_TYPE_CODE
  rows = _supplier_invoice_rows(dto)
  amounts = _with_absolute_amounts(rows) if is_credit_note else rows

  total = round_ore(amounts["legalMonetaryTotal"]["payableAmount"]["value"])
  vat = _resolve_invoice_vat(amounts)
  source_status = dto["status"]
  settlement = NOTHING_SETTLED if is_credit_note else resolve_invoice_settlement(dto["paymentStatus"], source_status, total)
  # The payment state wins over the lifecycle, and the terminal lifecycles imply none.
  status = "credited" if is_credit_note else settlement.status or _SUPPLIER_STATUS.get(source_status, "registered")
  fx = _resolve_fx(dto.get("currencyCode"), dto.get("issueDate"), fx_rates)
  number = dto.get("invoiceNumber")

  invoice: dict[str, Any] = {
    "user_id": user_id,
    "company_id": company_id,
    "supplier_id": supplier_id,
    # A blank number becomes NULL; a real one is kept exactly as sent, adoption matches on the stored value.
    "supplier_invoice_number": number if number and js_trim(number) else None,
    "invoice_date": dto["issueDate"],
    "due_date": dto.get("dueDate") or dto["issueDate"],
    "received_date": dto["issueDate"],
    "delivery_date": dto.get("deliveryDate") or None,
    "status": status,
    "currency": dto.get("currencyCode") or "SEK",
    "exchange_rate": fx.rate,
    "exchange_rate_date": fx.rate_date,
    "subtotal": vat.subtotal,
    "subtotal_sek": _to_sek(vat.subtotal, fx.sek_factor),
    "vat_amount": vat.vat_amount,
    "vat_amount_sek": _to_sek(vat.vat_amount, fx.sek_factor),
    "total": total,
    "total_sek": _to_sek(total, fx.sek_factor),
    "vat_treatment": vat.treatment,
    "reverse_charge": vat.treatment == "reverse_charge",
    "payment_reference": dto.get("ocrNumber") or None,
    "paid_at": settlement.paid_at,
    "paid_amount": settlement.paid_amount,
    "remaining_amount": settlement.remaining_amount,
    "is_credit_note": is_credit_note,
    "notes": _credit_note_note(dto.get("note"), dto.get("creditedInvoiceRef")) if is_credit_note else (dto.get("note") or None),
  }

  evidence = dto.get("supplierEvidence")
  withheld = bool(evidence and not evidence.get("itemsComplete"))
  mapped = [] if withheld else [_map_supplier_invoice_line(line, index, vat.rate) for index, line in enumerate(amounts["lines"])]
  # Rows that contradict their own invoice are worse than no rows: every booking path debits them as they stand. A row
  # set the filter above emptied describes its invoice no better.
  filtered_away = not withheld and len(dto["lines"]) > 0 and not amounts["lines"] and total != 0
  mismatch = filtered_away or (bool(mapped) and rows_contradict_header(mapped, vat.subtotal, vat.vat_amount))
  unaccounted = not mismatch and any(not is_account_number(item["account_number"]) for item in mapped)
  return MappedInvoice(
    invoice=invoice,
    items=[] if mismatch or unaccounted else mapped,
    fx_unresolved=fx.unresolved,
    vat_unresolved=vat.unresolved,
    credit_note_unlinked=is_credit_note,
    credited_invoice_ref=dto.get("creditedInvoiceRef") if is_credit_note else None,
    rows_mismatch=mismatch,
    rows_unaccounted=unaccounted,
  )


def _map_supplier_invoice_line(line: Mapping[str, Any], index: int, invoice_rate: int | None) -> dict[str, Any]:
  """One supplier_invoice_items row; vat_rate is a fraction (0.25). A foreign rate (19 % DE) is kept as stated."""
  extension = line["lineExtensionAmount"]["value"]
  line_total = round_ore(extension)
  percent: Number = line["taxPercent"] if line.get("taxPercent") is not None else invoice_rate if invoice_rate is not None else 0
  stated_vat = _value(line.get("taxAmount"))
  vat_amount = stated_vat if stated_vat is not None else line_vat_from_percent(line_total, percent)
  unit_price = _value(line.get("unitPrice"))
  return {
    "sort_order": index + 1,
    "description": line.get("description") or line.get("itemName") or "",
    "quantity": _dec(line.get("quantity") or 1),
    "unit": line.get("unitCode") or "st",
    "unit_price": round_ore(unit_price if unit_price is not None else extension),
    "line_total": line_total,
    "account_number": line.get("accountNumber") or None,
    "vat_rate": from_double(normalize_vat_rate_to_fraction(percent)),
    "vat_amount": round_ore(vat_amount if vat_amount is not None else 0),
  }


# ── Company card ──────────────────────────────────────────────────────────────────────────────────────────────────


def map_company_info(dto: dict[str, Any]) -> dict[str, Any]:
  """mapCompanyInfo: a CompanyInformationDto (under its TS keys) as company settings values."""
  address = dto.get("address") or {}
  contact = dto.get("contact") or {}
  # "MM-DD"; parseInt reads the leading digits.
  month = re.match(r"\s*\+?(\d+)", (dto.get("fiscalYearStart") or "").split("-")[0], re.ASCII)
  start_month = int(month[1]) if month and 1 <= int(month[1]) <= 12 else 1
  return {
    "company_name": dto.get("companyName") or None,
    "org_number": dto.get("organizationNumber") or None,
    "vat_number": dto.get("vatNumber") or None,
    "fiscal_year_start_month": start_month,
    "address_line1": " ".join(part for part in (address.get("streetName"), address.get("buildingNumber")) if part) or None,
    "postal_code": address.get("postalZone") or None,
    "city": address.get("cityName") or None,
    "phone": contact.get("telephone") or None,
    "email": contact.get("email") or None,
  }
