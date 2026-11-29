"""src/lib/invoices/convert-to-invoice.ts (ported early by invoicing.api.01): convert a proforma or a quote (offert)
into a real invoice. One implementation for every caller (the dashboard route, the MCP staged commit, v1).

- proforma: the source is marked cancelled and its due_date is carried over.
- quote: the source stays, flips to quote_status = 'accepted', and the invoice links back via converted_from_id. The
  invoice gets invoice_date + the customer's payment terms (then company_settings.invoice_default_days, then 30). A
  second conversion is refused while an active converted invoice or a live kundorder from the quote exists; a
  declined quote must be re-accepted first.

Ordering: ensure_invoice_number is the LAST side effect, so a partial failure in any earlier step leaks no number
(ML 17 kap 24 §: gap-free löpnummer). The TS undid a failed step with compensating writes (delete the orphan
invoice, restore the source); here the writes run in one savepoint that is rolled back, which leaves the same state
and cannot itself fail halfway (DECISIONS).
"""

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.currency import riksbanken
from api.events.bus import event_bus
from api.events.types import InvoiceCreated, event
from api.invoices import numbering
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
  "INVOICE_CONVERT_FAILED",
]

DEFAULT_PAYMENT_TERMS_DAYS = 30


@dataclass(frozen=True, slots=True)
class ConvertToInvoiceResult:
  ok: bool
  invoice: dict[str, Any] | None = None
  code: ConvertToInvoiceFailureCode | None = None
  # INVOICE_CONVERT_FAILED: the underlying error (an exception, or a {message} dict as the TS built).
  cause: Any = None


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


def _refused(code: ConvertToInvoiceFailureCode) -> ConvertToInvoiceResult:
  return ConvertToInvoiceResult(ok=False, code=code)


def _today() -> str:
  return datetime.now(UTC).date().isoformat()


def _add_days(iso: str, days: int) -> str:
  return (date.fromisoformat(iso) + timedelta(days=days)).isoformat()


async def _load_source(session: AsyncSession, company_id: UUID | str, source_id: str) -> dict[str, Any] | None:
  """`select('*, items:invoice_items(*), customer:customers(default_payment_terms)')`."""
  try:
    async with session.begin_nested():
      return await select_one(
        session,
        f"""
          SELECT i.*, {ITEMS_JSON} AS items,
                 (SELECT json_build_object('default_payment_terms', cu.default_payment_terms) FROM customers cu WHERE cu.id = i.customer_id) AS customer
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
                                   vat_rate, vat_amount, revenue_account, article_id, sales_order_item_id, dimensions)
        VALUES (:invoice_id, :sort_order, :line_type, :description, :quantity, :unit, :unit_price, :discount_percent, :line_total,
                :vat_rate, :vat_amount, :revenue_account, CAST(:article_id AS uuid), CAST(:sales_order_item_id AS uuid), CAST(:dimensions AS jsonb))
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


async def convert_to_invoice(session: AsyncSession, *, user_id: UUID, company_id: UUID, source_id: str) -> ConvertToInvoiceResult:
  source = await _load_source(session, company_id, source_id)
  if source is None:
    return _refused("INVOICE_NOT_FOUND")
  is_quote = source["document_type"] == "quote"
  if source["document_type"] != "proforma" and not is_quote:
    return _refused("INVOICE_CONVERT_NOT_CONVERTIBLE")
  if source["status"] == "cancelled":
    return _refused("INVOICE_CONVERT_SOURCE_CANCELLED")

  today = _today()
  due_date = source["due_date"]

  if is_quote:
    if source.get("quote_status") == "declined":
      return _refused("INVOICE_CONVERT_QUOTE_DECLINED")
    # One invoice per quote while that invoice lives. A cancelled converted invoice frees the quote.
    try:
      async with session.begin_nested():
        existing = await select_one(
          session,
          "SELECT id FROM invoices WHERE company_id = :c AND converted_from_id = CAST(:id AS uuid) AND status <> 'cancelled' LIMIT 1",
          {"c": company_id, "id": source_id},
        )
    except DBAPIError as e:
      return _failed(e)
    if existing is not None:
      return _refused("INVOICE_QUOTE_ALREADY_INVOICED")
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

    # 0 days is a real term (due on receipt); only a missing value falls through to the company default, then 30.
    terms_days = (source.get("customer") or {}).get("default_payment_terms")
    if terms_days is None:
      try:
        async with session.begin_nested():
          settings = await select_one(session, "SELECT invoice_default_days FROM company_settings WHERE company_id = :c", {"c": company_id})
      except DBAPIError as e:
        # A failed read must not silently become "30 days".
        return _failed(e)
      terms_days = settings.get("invoice_default_days") if settings else None
    due_date = _add_days(today, terms_days if terms_days is not None else DEFAULT_PAYMENT_TERMS_DAYS)

  # The invoice is a new taxable event dated today (ML 8 kap 21-23 §): the SEK twins use today's rate. Fail closed
  # if no rate can be had.
  exchange_rate = source.get("exchange_rate")
  exchange_rate_date = source.get("exchange_rate_date")
  subtotal_sek, vat_amount_sek, total_sek = source.get("subtotal_sek"), source.get("vat_amount_sek"), source.get("total_sek")
  if source["currency"] != "SEK":
    rate = await riksbanken.fetch_exchange_rate(source["currency"], today, session)
    if not rate:
      return _failed({"message": f"Exchange rate for {source['currency']} unavailable; try again later"})
    exchange_rate = rate["rate"]
    exchange_rate_date = rate["date"]
    subtotal_sek = riksbanken.convert_to_sek(source["subtotal"], rate["rate"])
    vat_amount_sek = riksbanken.convert_to_sek(source["vat_amount"], rate["rate"])
    total_sek = riksbanken.convert_to_sek(source["total"], rate["rate"])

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
    "subtotal": _num(source["subtotal"]),
    "subtotal_sek": _num(subtotal_sek),
    "vat_amount": _num(source["vat_amount"]),
    "vat_amount_sek": _num(vat_amount_sek),
    "total": _num(source["total"]),
    "total_sek": _num(total_sek),
    # The converted invoice is a fresh unpaid receivable: the customer owes the full total.
    "remaining_amount": _num(source["total"]),
    "paid_amount": 0,
    "vat_treatment": source.get("vat_treatment"),
    "vat_rate": _num(source.get("vat_rate")),
    "moms_ruta": source.get("moms_ruta"),
    "reverse_charge_text": source.get("reverse_charge_text"),
    "vat_treatment_override": source.get("vat_treatment_override"),
    "delivery_country": source.get("delivery_country"),
    "your_reference": source.get("your_reference"),
    "our_reference": source.get("our_reference"),
    # Buyer routing survives conversion (Peppol BT-10 may rely on it alone).
    "invoice_marking": source.get("invoice_marking"),
    "notes": source.get("notes"),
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
      "sales_order_item_id": item.get("sales_order_item_id"),
      "dimensions": _jsonb(item.get("dimensions")),
    }
    for item in source.get("items") or []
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
        # idx_invoices_one_live_conversion: a concurrent conversion won the race.
        if pg_error_code(e) == "23505":
          raise _Abort(_refused("INVOICE_QUOTE_ALREADY_INVOICED" if is_quote else "INVOICE_CONVERT_SOURCE_CHANGED")) from e
        # invoices_converted_source_guard: a kundorder from the quote became live between the pre-check and the insert.
        if "INVOICE_QUOTE_ALREADY_ORDERED" in pg_error_message(e):
          raise _Abort(_refused("INVOICE_QUOTE_ALREADY_ORDERED")) from e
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
