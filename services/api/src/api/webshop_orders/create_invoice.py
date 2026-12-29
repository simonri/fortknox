"""POST /webshop-orders/{id}/create-invoice (src/app/api/webshop-orders/[id]/create-invoice/route.ts, webshops.api.01):
one webshop order into a pre-filled DRAFT kundfaktura.

Manual, per order, never automatic (invoice-of-record stays the user's decision): the user reviews the draft and sends it
through the normal invoice flow, which also books it. Numbering: none here. The F-number is allocated at finalize/send, so
an abandoned draft can be hard-deleted without an F-series gap (ML 17 kap 24§).
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError
from starlette.responses import Response

from api.accounts.ops import attempt, db_message
from api.auth.like_pattern import escape_like_pattern
from api.bookkeeping.rows import pg_error_code, pg_row
from api.common.dates import invoice_due_date, today_iso_stockholm
from api.common.errors import error_response, error_response_from_code
from api.common.route_context import RouteContext
from api.customers.default_payment_terms import resolve_default_payment_terms
from api.customers.invoice_defaults import customer_invoice_marking, customer_invoice_reference
from api.events.bus import event_bus
from api.events.types import CustomerCreated, InvoiceCreated, event
from api.invoices import build_invoice_write
from api.invoices.consumer_credit import consumer_invoice_terms
from api.invoices.drafts import insert_invoice_items
from api.invoices.due_date import load_invoice_terms
from api.invoices.insert_row import insert_returning, update_returning
from api.money import multiply_ore, round_ore
from api.vat.country_codes import normalize_country_code
from api.vat.eu_countries import is_eu_member_country
from api.webshop_orders.book_order import load_webshop_order, read_legacy_transaction
from api.webshop_orders.booking_lines import default_entry_date


def customer_type_from_order(company: str | None, order: Mapping[str, Any]) -> str:
  """customerTypeFromOrder: business orders classify by the order's billing country, so downstream VAT treatment (reverse
  charge for EU, export for non-EU) keys off the right customer_type from the start. A missing country defaults to
  domestic; the draft review and the customer card remain the gate where the user corrects it."""
  if not company:
    return "individual"
  country = (order["customer_country"] or "").upper()
  if country in ("", "SE"):
    return "swedish_business"
  return "eu_business" if is_eu_member_country(country) else "non_eu_business"


def _decimal(value: Any) -> Decimal:
  """A JSON number of the stored line snapshot, on the digits it was written with."""
  return value if isinstance(value, Decimal) else Decimal(str(value))


def invoice_items_from_order(order: Mapping[str, Any]) -> list[dict[str, Any]]:
  """The order's line snapshot (products + shipping + fees) as invoice lines. Where the net does not divide evenly by the
  quantity, the line collapses to quantity 1 at its exact total: the write path recomputes quantity * unit_price, and an
  öre of division drift would make the invoice diverge from what the customer actually paid. The rate falls back only when
  the order is unambiguous (a single VAT bucket): on mixed-rate orders a guess could stamp the wrong skattesats on a line
  (ML 17 kap 24 §); those lines take the customer-type default and the draft review is the gate."""
  buckets = order["vat_breakdown"]
  single_rate = buckets[0].get("rate") if len(buckets) == 1 else None

  def line(description: str, quantity: Any, unit_price: Decimal, rate: Any) -> dict[str, Any]:
    vat_rate = rate if rate is not None else single_rate
    item = {"description": description, "quantity": quantity, "unit": "st", "unit_price": unit_price}
    return item | ({"vat_rate": vat_rate} if vat_rate is not None else {})

  if not order["line_items"]:
    return [line(f"Order {order['order_number']}", 1, round_ore(order["total"] - order["total_tax"]), None)]

  items = []
  for sold in order["line_items"]:
    quantity, total = sold["quantity"], _decimal(sold["total"])
    if quantity > 0:
      unit_price = round_ore(total / _decimal(quantity))
      if multiply_ore(unit_price, quantity) == total:
        items.append(line(sold["name"], quantity, unit_price, sold.get("vat_rate")))
        continue
    description = f"{sold['name']} ({quantity} st)" if quantity > 1 else sold["name"]
    items.append(line(description, 1, total, sold.get("vat_rate")))
  return items


async def create_invoice_from_webshop_order(ctx: RouteContext, order_id: str, body: Mapping[str, Any]) -> Response:
  """Guard already-converted, resolve the customer, map the items, reuse the shared invoice write path, link back, and roll
  back the draft if the link-back fails. `body` is CreateInvoiceFromWebshopOrderSchema's output."""
  session, company, log = ctx.session, str(ctx.company_id), ctx.log

  def refuse(code: str, **details: Any) -> Response:
    return error_response_from_code(code, log, request_id=ctx.request_id, **({"details": details} if details else {}))

  customer_id = body.get("customer_id")
  # A kontantfaktura (crm#2322): only for a paid order, dated the day it was paid.
  for_cash_invoice = body.get("paid_at_issue") is True

  order = await load_webshop_order(session, company, order_id)
  if order is None:
    return refuse("WEBSHOP_ORDER_NOT_FOUND")
  if order["invoice_id"]:
    return refuse("WEBSHOP_ORDER_ALREADY_INVOICED", invoice_id=order["invoice_id"])
  if order["journal_entry_id"]:
    return refuse("WEBSHOP_ORDER_ALREADY_BOOKED", journal_entry_id=order["journal_entry_id"])
  # Marked as booked outside the integration: an invoice for the same sale would double-count the revenue. Voided: the
  # user said nothing is booked. Both marks are user-reversible.
  if order["manually_booked_at"]:
    code = "WEBSHOP_ORDER_VOIDED" if order["manually_voided"] else "WEBSHOP_ORDER_MANUALLY_BOOKED"
    return refuse(code, manually_booked_at=order["manually_booked_at"])
  # Refund rows never convert (the kreditfaktura is created from the invoice).
  if order["row_type"] == "refund":
    return refuse("WEBSHOP_ORDER_REFUND_NOT_CONVERTIBLE")
  if for_cash_invoice and not order["is_paid"]:
    return refuse("WEBSHOP_ORDER_NOT_PAID")
  # Same legacy double-booking lock as the book route. An ignored feed row unlocks the path.
  twin = await read_legacy_transaction(session, company, order)
  if twin and twin["journal_entry_id"]:
    return refuse("WEBSHOP_ORDER_LEGACY_TRANSACTION_BOOKED", transaction_id=str(twin["id"]))
  if twin and not twin["is_ignored"]:
    return refuse("WEBSHOP_ORDER_LEGACY_TRANSACTION_OPEN", transaction_id=str(twin["id"]))

  # The customer the user confirmed in the dialog (a Shopify order row carries no names, so the dialog fetches them from
  # the store on demand) replaces the row's billing snapshot, and only when this route creates the customer.
  confirmed = None if customer_id else body.get("customer")
  if confirmed is not None:
    billing = {"name": confirmed.get("name"), "company": confirmed.get("company"), "email": confirmed.get("email")}
  else:
    billing = {"name": order["customer_name"], "company": order["customer_company"], "email": order["customer_email"]}

  if customer_id:
    found = await attempt(session, "SELECT * FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": customer_id, "c": company})
    if found.first is None:
      return refuse("CUSTOMER_NOT_FOUND", customerId=customer_id)
    customer = pg_row(found.first)
  else:
    matched = await _customer_by_email(ctx, billing["email"]) if billing["email"] else None
    if matched is None:
      if not (billing["company"] or billing["name"]):
        return refuse("WEBSHOP_ORDER_CREATE_INVOICE_MISSING_CUSTOMER")
      try:
        matched = await _create_customer(ctx, order, billing)
      except DBAPIError as error:
        log.error("failed to create customer from webshop order", error=db_message(error), orderId=order["id"])  # noqa: TRY400
        return refuse("WEBSHOP_ORDER_CREATE_INVOICE_CUSTOMER_FAILED")
    customer = matched

  # A kontantfaktura is dated the day the order was paid, the day Bokför books the same order, so a receipt made later
  # still lands on the day the customer paid (founder decision 2026-11-27).
  invoice_date = default_entry_date(order) if for_cash_invoice else today_iso_stockholm()
  terms = await load_invoice_terms(session, company, customer.get("default_payment_terms"))
  input_: dict[str, Any] = {
    "customer_id": customer["id"],
    "invoice_date": invoice_date,
    "due_date": invoice_due_date(invoice_date, consumer_invoice_terms(terms, customer["customer_type"], invoice_date)),
    "currency": order["currency"].upper(),
    "notes": f"Webshoporder {order['order_number']} ({order['store_label'] or order['store_scope']})",
    "items": invoice_items_from_order(order),
  }
  # The card's Fakturareferens (crm#1200) wins over the buyer's name; its Märkning (crm#1477).
  reference = customer_invoice_reference(customer)
  if reference is None:
    reference = billing["name"]
  if reference is not None:
    input_["your_reference"] = reference
  marking = customer_invoice_marking(customer)
  if marking is not None:
    input_["invoice_marking"] = marking

  build = await build_invoice_write.build_invoice_write_data(session, company_id=ctx.company_id, customer=customer, document_type="invoice", input_=input_)
  if not build.ok:
    if build.db_error is not None:
      log.error("invoice write build failed on a DB lookup", error=repr(build.db_error))
      return error_response(build.db_error, log, request_id=ctx.request_id)
    return error_response_from_code(build.code or "INVOICE_CREATE_INSERT_FAILED", log, request_id=ctx.request_id, details=build.details)

  try:
    async with session.begin_nested():
      invoice = await insert_returning(
        session, "invoices", {"user_id": str(ctx.user.id), "company_id": company, "invoice_number": None, **build.invoice_fields}
      )
  except DBAPIError as error:
    log.error("invoice insert from webshop order failed", error=db_message(error))  # noqa: TRY400
    return refuse("INVOICE_CREATE_INSERT_FAILED", pgCode=pg_error_code(error))

  try:
    async with session.begin_nested():
      await insert_invoice_items(session, invoice["id"], build.items)
  except DBAPIError as error:
    await _delete_draft(ctx, invoice["id"])
    log.error("invoice items insert failed; rolled back draft", error=db_message(error), invoiceId=invoice["id"])  # noqa: TRY400
    return refuse("INVOICE_CREATE_ITEMS_FAILED", pgCode=pg_error_code(error))

  # Link back. Guards BOTH links (mutual exclusivity with a concurrent booking) and treats zero matched rows as the
  # conflict it is: answering success would leave a duplicate sendable draft.
  link_error: DBAPIError | None = None
  linked: list[dict[str, Any]] = []
  try:
    async with session.begin_nested():
      linked = await update_returning(
        session,
        "webshop_orders",
        {"invoice_id": invoice["id"]},
        {"id": order["id"], "company_id": company},
        "id",
        where_null=("invoice_id", "journal_entry_id", "manually_booked_at"),
      )
  except DBAPIError as error:
    link_error = error
  if not linked:
    await _delete_draft(ctx, invoice["id"])
    log.error(
      "order link-back failed; rolled back draft invoice",
      error=db_message(link_error) if link_error is not None else None,
      orderId=order["id"],
      invoiceId=invoice["id"],
    )
    if link_error is not None:
      return error_response(link_error, log, request_id=ctx.request_id)
    return refuse("WEBSHOP_ORDER_ALREADY_INVOICED")

  await _emit(ctx, InvoiceCreated(invoice=invoice, company_id=company, user_id=str(ctx.user.id)))
  return JSONResponse(jsonable_encoder({"data": invoice, "invoice_id": invoice["id"], "success": True}))


async def _customer_by_email(ctx: RouteContext, email: str) -> dict[str, Any] | None:
  """A case-insensitive exact match. ILIKE reads `_` and `%` as wildcards, so they are escaped: unescaped, a_b@x.se matched
  axb@x.se and put this order on another person's customer. The needle is capped at 200 characters, so the address is
  compared again."""
  found = await attempt(
    ctx.session,
    "SELECT * FROM customers WHERE company_id = CAST(:c AS uuid) AND email ILIKE :e LIMIT 1",
    {"c": str(ctx.company_id), "e": escape_like_pattern(email)},
  )
  if found.first is None or (found.first["email"] or "").lower() != email.lower():
    return None
  return pg_row(found.first)


async def _create_customer(ctx: RouteContext, order: Mapping[str, Any], billing: Mapping[str, str | None]) -> dict[str, Any]:
  """The billing snapshot as a customer. The scraped orgnr is deliberately NOT written: it is best-effort store data and
  must be user-confirmed on the customer card before it lands anywhere legal; the dialog shows it as a review hint."""
  country = order["customer_country"]
  values = {
    "company_id": str(ctx.company_id),
    "user_id": str(ctx.user.id),
    "name": billing["company"] or billing["name"],
    "customer_type": customer_type_from_order(billing["company"], order),
    # The billing country the type was classified from; the column default SE would contradict an EU or non-EU type.
    "country": normalize_country_code(country) or (country.upper() if country else "SE"),
    "contact_person": billing["name"] if billing["company"] else None,
    "email": billing["email"],
    # The billing address the store sent with the order (WooCommerce rows; the other platforms send none).
    "address_line1": order["customer_address_line1"],
    "address_line2": order["customer_address_line2"],
    "postal_code": order["customer_postal_code"],
    "city": order["customer_city"],
    "default_payment_terms": await resolve_default_payment_terms(ctx.session, ctx.company_id, None),
  }
  async with ctx.session.begin_nested():
    customer = await insert_returning(ctx.session, "customers", values)
  await _emit(ctx, CustomerCreated(customer=customer, company_id=str(ctx.company_id), user_id=str(ctx.user.id)))
  return customer


async def _delete_draft(ctx: RouteContext, invoice_id: str) -> None:
  """An unnumbered draft: a hard delete leaves no F-series gap."""
  for table, column in (("invoice_items", "invoice_id"), ("invoices", "id")):
    await attempt(ctx.session, f"DELETE FROM {table} WHERE {column} = CAST(:id AS uuid)", {"id": invoice_id})


async def _emit(ctx: RouteContext, payload: CustomerCreated | InvoiceCreated) -> None:
  """A subscriber's failure is not critical: the row is written either way."""
  try:
    await event_bus.emit(event(payload), session=ctx.session)
  except Exception as err:
    ctx.log.warning("webshop order event failed", error=repr(err))
