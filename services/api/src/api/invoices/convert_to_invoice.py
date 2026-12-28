"""src/lib/invoices/convert-to-invoice.ts (ported early by invoicing.api.01): convert a proforma or a quote (offert)
into a real invoice. One implementation for every caller (the dashboard route, the MCP staged commit, v1).

- proforma: the source is marked cancelled and its due_date is carried over.
- quote: the source stays, flips to quote_status = 'accepted', and the invoice links back via converted_from_id. The
  invoice gets invoice_date + the customer's payment terms (then company_settings.invoice_default_days, then 30). A
  quote can be invoiced in parts (crm#1196, quote_partial_invoice.py): `part` bills a percent or a net amount of it, and
  without `part` the conversion bills everything not yet invoiced (the whole quote, copied line for line, the first
  time). A conversion is refused once the live invoices from the quote cover it, or while a live kundorder was created
  from it; a declined quote must be re-accepted first.

Ordering: ensure_invoice_number is the LAST side effect, so a partial failure in any earlier step leaks no number
(ML 17 kap 24 §: gap-free löpnummer). The TS undid a failed step with compensating writes (delete the orphan
invoice, restore the source); here the writes run in one savepoint that is rolled back, which leaves the same state
and cannot itself fail halfway (DECISIONS).
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message, pg_row
from api.common.dates import invoice_due_date, today_iso_stockholm
from api.currency import riksbanken
from api.currency.currency_utils import sek_of_foreign
from api.customers.invoice_defaults import invoice_marking_for_new_invoice, your_reference_for_new_invoice
from api.events.bus import event_bus
from api.events.types import InvoiceCreated, event
from api.invoices import numbering
from api.invoices.consumer_credit import consumer_invoice_terms
from api.invoices.due_date import load_invoice_terms
from api.invoices.quote_partial_invoice import QuoteInvoicePart, build_quote_part_lines, quote_part_note, quote_part_totals, resolve_quote_part
from api.invoices.rows import ITEMS_JSON, select_invoice_with_customer_and_items, select_one
from api.money import from_double, to_double

type ConvertToInvoiceFailureCode = Literal[
  "INVOICE_NOT_FOUND",
  "INVOICE_CONVERT_NOT_CONVERTIBLE",
  "INVOICE_CONVERT_SOURCE_CANCELLED",
  "INVOICE_CONVERT_SOURCE_CHANGED",
  "INVOICE_CONVERT_QUOTE_DECLINED",
  "INVOICE_QUOTE_ALREADY_INVOICED",
  "INVOICE_QUOTE_ALREADY_ORDERED",
  "INVOICE_QUOTE_PART_OUT_OF_RANGE",
  "INVOICE_CONVERT_PART_QUOTE_ONLY",
  "INVOICE_NUMBER_SERIES_BEHIND",
  "INVOICE_CONVERT_FAILED",
]

# invoices_converted_source_guard's refusals of what a concurrent conversion made impossible.
_GUARD_CODES: tuple[ConvertToInvoiceFailureCode, ...] = (
  "INVOICE_QUOTE_ALREADY_ORDERED",
  "INVOICE_QUOTE_ALREADY_INVOICED",
  "INVOICE_QUOTE_PART_OUT_OF_RANGE",
  "INVOICE_CONVERT_SOURCE_CHANGED",
)


@dataclass(frozen=True, slots=True)
class ConvertToInvoiceResult:
  ok: bool
  invoice: dict[str, Any] | None = None
  code: ConvertToInvoiceFailureCode | None = None
  # INVOICE_CONVERT_FAILED: the underlying error (an exception, or a {message} dict as the TS built).
  cause: Any = None
  # The quote's progress when a part does not fit; the series' numbers when it is behind.
  details: dict[str, Any] | None = None
  message_sv: str | None = None
  message_en: str | None = None


class _Abort(Exception):
  """Rolls the conversion's savepoint back and answers `result`."""

  def __init__(self, result: ConvertToInvoiceResult) -> None:
    super().__init__(result.code)
    self.result = result


def _failed(cause: Any) -> ConvertToInvoiceResult:
  # A database error reached the TS as PostgREST's plain error object, not an Error: its message is not shown.
  if isinstance(cause, DBAPIError):
    cause = {"message": pg_error_message(cause), "code": pg_error_code(cause), "details": None, "hint": None}
  return ConvertToInvoiceResult(ok=False, code="INVOICE_CONVERT_FAILED", cause=cause)


def _refused(code: ConvertToInvoiceFailureCode, details: dict[str, Any] | None = None) -> ConvertToInvoiceResult:
  return ConvertToInvoiceResult(ok=False, code=code, details=details)


async def _load_source(session: AsyncSession, company_id: UUID | str, source_id: str) -> dict[str, Any] | None:
  """`select('*, items:invoice_items(*), customer:customers(customer_type, default_payment_terms, language,
  invoice_reference, invoice_marking)')`."""
  try:
    async with session.begin_nested():
      return await select_one(
        session,
        f"""
          SELECT i.*, {ITEMS_JSON} AS items,
                 (SELECT json_build_object('customer_type', cu.customer_type, 'default_payment_terms', cu.default_payment_terms, 'language', cu.language,
                                           'invoice_reference', cu.invoice_reference, 'invoice_marking', cu.invoice_marking)
                    FROM customers cu WHERE cu.id = i.customer_id) AS customer
          FROM invoices i WHERE i.id = CAST(:id AS uuid) AND i.company_id = CAST(:c AS uuid)
        """,
        {"id": source_id, "c": str(company_id)},
      )
  except DBAPIError:
    return None


async def insert_items(session: AsyncSession, invoice_id: UUID, items: list[dict[str, Any]]) -> None:
  for item in items:
    await session.execute(
      text("""
        INSERT INTO invoice_items (invoice_id, sort_order, line_type, description, quantity, unit, unit_price, discount_percent, line_total,
                                   vat_rate, vat_amount, revenue_account, article_id, article_number, sales_order_item_id, dimensions)
        VALUES (:invoice_id, :sort_order, :line_type, :description, :quantity, :unit, :unit_price, :discount_percent, :line_total,
                :vat_rate, :vat_amount, :revenue_account, CAST(:article_id AS uuid), :article_number, CAST(:sales_order_item_id AS uuid),
                CAST(:dimensions AS jsonb))
      """),
      item,
    )


async def update_source(session: AsyncSession, source: dict[str, Any], is_quote: bool) -> list[Any]:
  """Compare-and-set on the state read: a concurrent cancel, a concurrent proforma-to-order conversion or a concurrent
  decision on the quote turns this into a 0-row update."""
  if is_quote:
    rows = await session.execute(
      text("""
        UPDATE invoices SET quote_status = 'accepted', quote_decided_at = CAST(CAST(:decided AS text) AS timestamptz)
        WHERE id = CAST(:id AS uuid) AND quote_status = :prev AND status <> 'cancelled' RETURNING id
      """),
      {"id": source["id"], "prev": source.get("quote_status"), "decided": source.get("quote_decided_at") or datetime.now(UTC).isoformat()},
    )
  else:
    rows = await session.execute(
      text("UPDATE invoices SET status = 'cancelled' WHERE id = CAST(:id AS uuid) AND status <> 'cancelled' RETURNING id"), {"id": source["id"]}
    )
  return list(rows)


def _jsonb(value: Any) -> str:
  return json.dumps(value if value is not None else {})


def _num(value: Any) -> Any:
  return None if value is None else from_double(to_double(value))


async def _live_conversions(session: AsyncSession, company_id: UUID, source_id: str) -> list[dict[str, Any]]:
  """What the live invoices from the quote already bill (crm#1196); a cancelled one frees its part."""
  rows = await session.execute(
    text(f"""
      SELECT i.id, i.status, i.subtotal, {ITEMS_JSON} AS items FROM invoices i
      WHERE i.company_id = :c AND i.converted_from_id = CAST(:id AS uuid) AND i.status <> 'cancelled'
    """),
    {"c": company_id, "id": source_id},
  )
  return [pg_row(row) for row in rows.mappings()]


async def convert_to_invoice(
  session: AsyncSession, *, user_id: UUID, company_id: UUID, source_id: str, part: QuoteInvoicePart | None = None
) -> ConvertToInvoiceResult:
  """`part` (quotes only): the part to invoice; None bills everything not yet invoiced."""
  source = await _load_source(session, company_id, source_id)
  if source is None:
    return _refused("INVOICE_NOT_FOUND")
  is_quote = source["document_type"] == "quote"
  if source["document_type"] != "proforma" and not is_quote:
    return _refused("INVOICE_CONVERT_NOT_CONVERTIBLE")
  # A proforma is the invoice-to-be for the whole sale and is cancelled by its conversion.
  if part is not None and not is_quote:
    return _refused("INVOICE_CONVERT_PART_QUOTE_ONLY")
  if source["status"] == "cancelled":
    return _refused("INVOICE_CONVERT_SOURCE_CANCELLED")

  customer = source.get("customer") or {}
  # The invoice date is the Swedish calendar day, and the due date counts from it.
  today = today_iso_stockholm()
  due_date = source["due_date"]
  part_lines: list[dict[str, Any]] | None = None
  invoiced_before = 0.0

  if is_quote:
    if source.get("quote_status") == "declined":
      return _refused("INVOICE_CONVERT_QUOTE_DECLINED")
    try:
      async with session.begin_nested():
        conversions = await _live_conversions(session, company_id, source_id)
    except DBAPIError as e:
      return _failed(e)
    resolved = resolve_quote_part(source, conversions, part)
    progress = resolved.progress
    if not resolved.ok:
      assert resolved.code is not None
      details = {"quote_subtotal": progress.quote_subtotal, "invoiced": progress.invoiced, "remaining": progress.remaining}
      if resolved.code == "INVOICE_QUOTE_PART_OUT_OF_RANGE":
        details["requested"] = resolved.requested or 0.0
      return _refused(resolved.code, details)
    # The first conversion of the whole quote copies it line for line; anything else is a part invoice, its lines each
    # billing their share.
    if not (resolved.rest and progress.invoice_count == 0):
      invoiced_before = progress.invoiced
      part_lines = build_quote_part_lines(lines=source.get("items") or [], amount=resolved.amount, rest=resolved.rest, conversions=conversions)
    # A quote that became a kundorder is invoiced from the order, never a second time from the quote.
    try:
      async with session.begin_nested():
        live_orders = (
          await session.execute(
            text("SELECT count(*) FROM sales_orders WHERE company_id = :c AND source_invoice_id = CAST(:id AS uuid) AND status <> 'cancelled'"),
            {"c": company_id, "id": source_id},
          )
        ).scalar_one()
    except DBAPIError as e:
      return _failed(e)
    if live_orders > 0:
      return _refused("INVOICE_QUOTE_ALREADY_ORDERED")

    try:
      terms = await load_invoice_terms(session, company_id, customer.get("default_payment_terms"))
    except DBAPIError as e:
      # A failed read must not silently become "30 days".
      return _failed(e)
    due_date = invoice_due_date(today, consumer_invoice_terms(terms, customer.get("customer_type"), today))

  amounts: dict[str, Any] = quote_part_totals(part_lines) if part_lines is not None else {k: source[k] for k in ("subtotal", "vat_amount", "total")}
  notes = source.get("notes")
  if part_lines is not None:
    # Which quote and how much of it, on the PDF and in Peppol alike.
    note = quote_part_note(
      language="en" if customer.get("language") == "en" else "sv",
      quote_number=source.get("invoice_number"),
      quote_subtotal=source["subtotal"],
      amount=amounts["subtotal"],
      invoiced_before=invoiced_before,
      currency=source["currency"],
    )
    notes = "\n\n".join(n for n in (note, notes) if n)

  # The invoice is a new taxable event dated today (ML 8 kap 21-23 §): the SEK twins use today's rate. Fail closed
  # if no rate can be had.
  exchange_rate = source.get("exchange_rate")
  exchange_rate_date = source.get("exchange_rate_date")
  # A SEK part carries its own amounts as the SEK twins, as the invoice builder stores them; a whole copy keeps the source's.
  if part_lines is not None:
    subtotal_sek, vat_amount_sek, total_sek = amounts["subtotal"], amounts["vat_amount"], amounts["total"]
  else:
    subtotal_sek, vat_amount_sek, total_sek = source.get("subtotal_sek"), source.get("vat_amount_sek"), source.get("total_sek")
  if source["currency"] != "SEK":
    rate = await riksbanken.fetch_exchange_rate(source["currency"], today, session)
    if not rate:
      return _failed({"message": f"Exchange rate for {source['currency']} unavailable; try again later"})
    exchange_rate = rate["rate"]
    exchange_rate_date = rate["date"]
    subtotal_sek = sek_of_foreign(amounts["subtotal"], rate["rate"])
    vat_amount_sek = sek_of_foreign(amounts["vat_amount"], rate["rate"])
    total_sek = sek_of_foreign(amounts["total"], rate["rate"])

  invoice_id = uuid4()
  new_invoice: dict[str, Any] = {
    "id": invoice_id,
    "user_id": user_id,
    "company_id": company_id,
    "customer_id": source["customer_id"],
    "invoice_number": None,
    "invoice_date": today,
    "due_date": due_date,
    "currency": source["currency"],
    "exchange_rate": _num(exchange_rate),
    "exchange_rate_date": exchange_rate_date,
    "subtotal": _num(amounts["subtotal"]),
    "subtotal_sek": _num(subtotal_sek),
    "vat_amount": _num(amounts["vat_amount"]),
    "vat_amount_sek": _num(vat_amount_sek),
    "total": _num(amounts["total"]),
    "total_sek": _num(total_sek),
    # The converted invoice is a fresh unpaid receivable: the customer owes the full total.
    "remaining_amount": _num(amounts["total"]),
    "paid_amount": 0,
    "vat_treatment": source.get("vat_treatment"),
    "vat_rate": _num(source.get("vat_rate")),
    "moms_ruta": source.get("moms_ruta"),
    "reverse_charge_text": source.get("reverse_charge_text"),
    "vat_treatment_override": source.get("vat_treatment_override"),
    "delivery_country": source.get("delivery_country"),
    # The source's own Er referens and Märkning, else the customer card's (crm#1200, crm#1477).
    "your_reference": your_reference_for_new_invoice(source.get("your_reference"), customer),
    "our_reference": source.get("our_reference"),
    "invoice_marking": invoice_marking_for_new_invoice(source.get("invoice_marking"), customer),
    "notes": notes,
    "document_type": "invoice",
    "converted_from_id": source_id,
    # Quote-only columns must not travel: the CHECK pairs quote_status with document_type = 'quote'.
    "valid_until": None,
    "quote_status": None,
    "quote_decided_at": None,
    "default_dimensions": _jsonb(source.get("default_dimensions")),
  }
  items = [
    {
      "invoice_id": invoice_id,
      "sort_order": item["sort_order"],
      "line_type": item.get("line_type") or "product",
      "description": item["description"],
      "quantity": _num(item["quantity"]),
      "unit": item["unit"],
      "unit_price": _num(item["unit_price"]),
      "discount_percent": _num(item.get("discount_percent") or 0),
      "line_total": _num(item["line_total"]),
      "vat_rate": _num(item.get("vat_rate") or 0),
      "vat_amount": _num(item.get("vat_amount") or 0),
      "revenue_account": item.get("revenue_account"),
      "article_id": item.get("article_id"),
      # The article number the source printed, frozen on its line (crm#1084).
      "article_number": item.get("article_number"),
      "sales_order_item_id": item.get("sales_order_item_id"),
      "dimensions": _jsonb(item.get("dimensions")),
    }
    for item in (part_lines if part_lines is not None else source.get("items") or [])
  ]

  try:
    async with session.begin_nested():
      try:
        async with session.begin_nested():
          cols = ", ".join(new_invoice)
          casts = {"exchange_rate_date": "CAST(CAST(:exchange_rate_date AS text) AS date)", "invoice_date": "CAST(CAST(:invoice_date AS text) AS date)"}
          casts |= {"due_date": "CAST(CAST(:due_date AS text) AS date)", "default_dimensions": "CAST(:default_dimensions AS jsonb)"}
          casts |= {"converted_from_id": "CAST(:converted_from_id AS uuid)", "customer_id": "CAST(CAST(:customer_id AS text) AS uuid)"}
          values = ", ".join(casts.get(k, f":{k}") for k in new_invoice)
          await session.execute(text(f"INSERT INTO invoices ({cols}) VALUES ({values})"), new_invoice)
      except DBAPIError as e:
        message = pg_error_message(e)
        for code in _GUARD_CODES:
          if code in message:
            raise _Abort(_refused(code)) from e
        # The unique index the guard replaced, for a deploy that runs ahead of the migration.
        if pg_error_code(e) == "23505":
          raise _Abort(_refused("INVOICE_QUOTE_ALREADY_INVOICED" if is_quote else "INVOICE_CONVERT_SOURCE_CHANGED")) from e
        raise _Abort(_failed(e)) from e

      if items:
        try:
          async with session.begin_nested():
            await insert_items(session, invoice_id, items)
        except DBAPIError as e:
          raise _Abort(_failed(e)) from e

      try:
        async with session.begin_nested():
          source_rows = await update_source(session, source, is_quote)
      except DBAPIError as e:
        raise _Abort(_failed(e)) from e
      if not source_rows:
        raise _Abort(_refused("INVOICE_CONVERT_SOURCE_CHANGED"))

      # Allocate the F-series number last; a failure rolls the source and the orphan invoice back.
      try:
        await numbering.ensure_invoice_number(session, company_id, {"id": invoice_id, "invoice_number": None, "document_type": "invoice"})
      except numbering.InvoiceNumberSeriesBehindError as e:
        raise _Abort(ConvertToInvoiceResult(ok=False, code=e.code, message_sv=e.message, message_en=e.message_en, details=dict(e.details))) from e
      except Exception as e:
        raise _Abort(_failed(e)) from e
  except _Abort as abort:
    return abort.result

  try:
    async with session.begin_nested():
      complete = await select_invoice_with_customer_and_items(session, str(invoice_id))
  except DBAPIError:
    complete = None
  if complete is None:
    plain = await select_one(session, "SELECT * FROM invoices WHERE id = :id", {"id": invoice_id})
    return ConvertToInvoiceResult(ok=True, invoice=plain)

  await event_bus.emit(event(InvoiceCreated(invoice=complete, company_id=str(company_id), user_id=str(user_id))), session=session)
  return ConvertToInvoiceResult(ok=True, invoice=complete)
