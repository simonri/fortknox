"""Where Fortnox keeps files, and the voucher each belongs to (port of src/lib/providers/fortnox/attachments.ts, ported
early by import_export.api.03).

Voucher file connections identify the archive file and the target voucher directly. VoucherYear is Fortnox's
financial-year ID, not a calendar year, so callers must resolve it through /financialyears before matching the
SIE-preserved voucher series and number.

Supplier-invoice file connections name the supplier invoice instead; the verifikat is the one that booked that invoice.
Scopes: both file-connection registers are `connectfile`, /archive is `archive`, /supplierinvoices is `supplierinvoice`.
Customer-invoice files have no file-connection register there, so they are not read here.

A customer invoice's own document is read here: its preview PDF (the action that renders without marking the invoice
sent; `/print` and `/email` are never called) and the booking voucher its detail form names. Scope: invoice.
"""

import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Literal

from api.common.js_error import js_str, js_trim
from api.common.js_json import js_to_number
from api.mailer.community_templates import encode_uri_component
from api.migration_providers.fortnox_client import FortnoxClient
from api.migration_providers.fortnox_mapper import fortnox_supplier_invoice_settled
from api.migration_providers.fortnox_supplier_invoice_voucher import (
  FortnoxVoucherParts,
  fortnox_supplier_invoice_booking_parts,
  fortnox_supplier_invoice_cash_booking_parts,
  fortnox_supplier_invoice_payment_parts,
)
from api.migration_providers.provider_errors import FortnoxApiError
from api.migration_providers.provider_http import BinaryResource

_PAGE_SIZE = 500
_SUPPLIER_INVOICE_PAGE_SIZE = 100
"""The supplier-invoice list is read at Fortnox's default page size: its items are whole invoices with their vouchers, and
a 500-item page of a large register took longer than the client's 15 s per request (that list timed out six attempts in
a row on 3 of 65 slices of one company's runs, 2026-11-03)."""


type AccountingMethod = Literal["ACCRUAL", "CASH"]
_ACCOUNTING_METHODS: dict[str, AccountingMethod] = {"ACCRUAL": "ACCRUAL", "CASH": "CASH"}


@dataclass(frozen=True, slots=True)
class FortnoxFinancialYear:
  id: int
  from_date: str
  to_date: str
  accounting_method: AccountingMethod | None = None
  """The year's bookkeeping method, when Fortnox states it: CASH is kontantmetoden."""


@dataclass(frozen=True, slots=True)
class FortnoxBookingVoucher:
  """A verifikat as Fortnox numbers it; the financial-year ID is resolved through /financialyears."""

  series: str
  number: int
  financial_year_id: int


@dataclass(frozen=True, slots=True)
class FortnoxFileConnection:
  file_id: str
  name: str | None
  voucher: FortnoxBookingVoucher


@dataclass(frozen=True, slots=True)
class FortnoxSupplierInvoiceFileConnection:
  """A file Fortnox keeps on a supplier invoice rather than on its verifikat: the scanned invoice is stored on the supplier
  invoice itself (Leverantörsfakturor), so a voucher-only sweep never sees it. `given_number` is the invoice's löpnummer
  (GivenNumber), the key the connection names it by (`SupplierInvoiceNumber`)."""

  file_id: str
  name: str | None
  given_number: str


@dataclass(frozen=True, slots=True)
class FortnoxSupplierInvoiceBooking:
  """What the supplier-invoice register says about one invoice's booking.
  - `booked`: one booking voucher named exactly (`voucher`).
  - `unbooked`: cancelled, or never booked and never paid, so no verifikat exists to carry its file.
  - `unknown`: the list form named no single booking voucher; only the detail form can tell."""

  state: Literal["booked", "unbooked", "unknown"]
  voucher: FortnoxBookingVoucher | None = None


def _positive_integer(value: Any) -> int | None:
  if not isinstance(value, str | int | float):
    return None
  number = js_to_number(value) if isinstance(value, str) else float(value)
  return int(number) if number.is_integer() and number > 0 else None


def _text(value: Any) -> str:
  return js_trim(value) if isinstance(value, str) else ""


def _given_number(value: Any) -> str:
  return js_trim(js_str(value)) if isinstance(value, str | int | float) and not isinstance(value, bool) else ""


def _booking_voucher(series: Any, number: Any, year: Any) -> FortnoxBookingVoucher | None:
  series_text, voucher_number, financial_year_id = _text(series), _positive_integer(number), _positive_integer(year)
  if not series_text or voucher_number is None or financial_year_id is None:
    return None
  return FortnoxBookingVoucher(series_text, voucher_number, financial_year_id)


def _voucher_of(parts: FortnoxVoucherParts | None) -> FortnoxBookingVoucher | None:
  return _booking_voucher(*parts) if parts else None


async def fetch_fortnox_financial_years(client: FortnoxClient, access_token: str) -> list[FortnoxFinancialYear]:
  """Every financial year available to the consent."""
  years = []
  for raw in await client.get_paginated(access_token, "/financialyears", "FinancialYears", page_size=_PAGE_SIZE):
    year_id, from_date, to_date = _positive_integer(raw.get("Id")), _text(raw.get("FromDate")), _text(raw.get("ToDate"))
    if year_id is None or not from_date or not to_date:
      continue
    years.append(FortnoxFinancialYear(year_id, from_date, to_date, _ACCOUNTING_METHODS.get(_text(raw.get("AccountingMethod")).upper())))
  return years


async def fetch_fortnox_file_connections(client: FortnoxClient, access_token: str, financial_year_ids: list[int]) -> list[FortnoxFileConnection]:
  """The voucher file connections of each financial year, deduplicated.

  Fortnox is asked per financial year first. If it answers 400 to the `financialyear` filter (seen live 2026-08-20), one
  unfiltered listing is fetched instead and rows are selected on their own VoucherYear. A 400 that is really a missing
  scope or licence surfaces again on the unfiltered call and propagates to the caller's permission handling."""
  path, list_key = "/voucherfileconnections", "VoucherFileConnections"
  wanted = list(dict.fromkeys(financial_year_ids))
  connections: dict[tuple[str, FortnoxBookingVoucher], FortnoxFileConnection] = {}

  def collect(rows: list[dict[str, Any]]) -> None:
    for raw in rows:
      file_id, voucher = _text(raw.get("FileId")), _booking_voucher(raw.get("VoucherSeries"), raw.get("VoucherNumber"), raw.get("VoucherYear"))
      if file_id and voucher is not None and voucher.financial_year_id in wanted:
        connections.setdefault((file_id, voucher), FortnoxFileConnection(file_id, _text(raw.get("Name")) or None, voucher))

  for year_id in wanted:
    try:
      rows = await client.get_paginated(access_token, f"{path}?financialyear={year_id}", list_key, page_size=_PAGE_SIZE)
    except FortnoxApiError as error:
      if error.status_code != 400:
        raise
      collect(await client.get_paginated(access_token, path, list_key, page_size=_PAGE_SIZE))
      break
    collect(rows)
  return list(connections.values())


async def fetch_fortnox_supplier_invoice_file_connections(client: FortnoxClient, access_token: str) -> list[FortnoxSupplierInvoiceFileConnection]:
  """Every supplier-invoice file connection in the company. The register takes no year filter, so one paged listing
  covers all years. Scope: connectfile."""
  rows = await client.get_paginated(access_token, "/supplierinvoicefileconnections", "SupplierInvoiceFileConnections", page_size=_PAGE_SIZE)
  connections: dict[tuple[str, str], FortnoxSupplierInvoiceFileConnection] = {}
  for raw in rows:
    file_id, given_number = _text(raw.get("FileId")), _given_number(raw.get("SupplierInvoiceNumber"))
    if file_id and re.fullmatch(r"[0-9]+", given_number):
      connections.setdefault((file_id, given_number), FortnoxSupplierInvoiceFileConnection(file_id, _text(raw.get("Name")) or None, given_number))
  return list(connections.values())


async def fetch_fortnox_supplier_invoice_bookings(client: FortnoxClient, access_token: str) -> dict[str, FortnoxSupplierInvoiceBooking]:
  """The booking voucher of every supplier invoice, from the register's list form (paid invoices included).

  An invoice it names no single booking for is `unknown`, never a guess: the caller asks the detail form. So is an
  unbooked invoice Fortnox names a payment for: under kontantmetoden that payment booked it, and only the detail form
  carries the balance that tells (crm#2112). Scope: supplierinvoice."""
  bookings: dict[str, FortnoxSupplierInvoiceBooking] = {}
  for raw in await client.get_paginated(access_token, "/supplierinvoices", "SupplierInvoices", page_size=_SUPPLIER_INVOICE_PAGE_SIZE):
    given_number = _given_number(raw.get("GivenNumber"))
    if not given_number:
      continue
    # The list form spells cancellation `Cancel`, the detail form `Cancelled`.
    if raw.get("Cancel") is True or raw.get("Cancelled") is True:
      bookings[given_number] = FortnoxSupplierInvoiceBooking("unbooked")
    elif raw.get("Booked") is False:
      bookings[given_number] = FortnoxSupplierInvoiceBooking("unknown" if fortnox_supplier_invoice_payment_parts(raw) else "unbooked")
    else:
      voucher = _voucher_of(fortnox_supplier_invoice_booking_parts(raw))
      bookings[given_number] = FortnoxSupplierInvoiceBooking("booked" if voucher else "unknown", voucher)
  return bookings


async def _detail_form(client: FortnoxClient, access_token: str, path: str, key: str) -> dict[str, Any] | None:
  """One document's detail form; None for one the register no longer has."""
  try:
    response = await client.get(access_token, path)
  except FortnoxApiError as error:
    if error.status_code == 404:
      return None
    raise
  return (response or {}).get(key) or {}


async def fetch_fortnox_supplier_invoice_booking_voucher(
  client: FortnoxClient, access_token: str, given_number: str, cash_year_ids: Collection[int] = ()
) -> FortnoxBookingVoucher | None:
  """The booking voucher from one supplier invoice's detail form, or None when Fortnox names none (never booked,
  cancelled, or an invoice the register no longer has).

  An invoice with no booking reference that is paid in full by one payment in a kontantmetod year (`cash_year_ids`) was
  booked by that payment, which is returned. A payment in any other year, a part payment or part refund (a balance not
  zero), a balance Fortnox does not state, or an invoice Fortnox marks booked stays None."""
  invoice = await _detail_form(client, access_token, f"/supplierinvoices/{encode_uri_component(given_number)}", "SupplierInvoice")
  if invoice is None or invoice.get("Cancelled") is True or invoice.get("Cancel") is True:
    return None
  # Never booked at registration, as in the list form: only the kontantmetod payment below can carry the file.
  booking = None if invoice.get("Booked") is False else _voucher_of(fortnox_supplier_invoice_booking_parts(invoice))
  if booking:
    return booking
  payment = _voucher_of(fortnox_supplier_invoice_cash_booking_parts(invoice))
  # Marked booked yet naming no SUPPLIERINVOICE voucher: what booked it is unknown, and the payment may only have cleared
  # 2440.
  if payment is None or invoice.get("Booked") is True or payment.financial_year_id not in cash_year_ids:
    return None
  return payment if fortnox_supplier_invoice_settled(invoice) else None


async def fetch_fortnox_invoice_booking_voucher(client: FortnoxClient, access_token: str, document_number: str) -> FortnoxBookingVoucher | None:
  """The verifikat that booked one customer invoice, from its detail form. None when Fortnox names none: never booked
  (VoucherNumber 0 or absent), cancelled, or an invoice the register no longer has. Scope: invoice."""
  invoice = await _detail_form(client, access_token, f"/invoices/{encode_uri_component(document_number)}", "Invoice")
  if invoice is None or invoice.get("Cancelled") is True:
    return None
  return _booking_voucher(invoice.get("VoucherSeries"), invoice.get("VoucherNumber"), invoice.get("VoucherYear"))


async def fetch_fortnox_invoice_preview(client: FortnoxClient, access_token: str, document_number: str) -> BinaryResource:
  """A customer invoice rendered by Fortnox as PDF, through the preview action: unlike `/print` it does not mark the
  invoice sent. Scope: invoice."""
  return await client.get_binary(access_token, f"/invoices/{encode_uri_component(document_number)}/preview")


async def download_fortnox_archive_file(client: FortnoxClient, access_token: str, file_id: str) -> BinaryResource:
  """A Fortnox archive object, with the fallback an inbox file needs."""
  encoded = encode_uri_component(file_id)
  try:
    return await client.get_binary(access_token, f"/archive/{encoded}")
  except FortnoxApiError as error:
    if error.status_code != 404:
      raise
  return await client.get_binary(access_token, f"/archive/?fileid={encoded}")
