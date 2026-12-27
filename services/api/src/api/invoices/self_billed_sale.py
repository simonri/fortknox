# ruff: noqa: TRY400 (failures are logged at error with the error attached, as the TS log.error did)
"""Received self-billing invoice, mottagen självfaktura (ML 17 kap 15§): src/lib/invoices/self-billed-sale.ts, ported
early by invoicing.api.02.

A self-billing invoice we RECEIVE is a SALE for us: the customer issued the document on our behalf, so for our books it
is an ordinary customer invoice (Debit 1510, Credit 30xx + 26xx) and the output VAT lands in our momsdeklaration. It
differs from a normal customer invoice in two ways:
  - We never assign a number from our own series (BFL 5 kap 6§): the counterparty's number lives in
    external_invoice_number and invoice_number stays null (invoices_self_billed_numbering).
  - There is no send step: under faktureringsmetoden it is booked on registration; under kontantmetoden it stays
    unbooked until payment.

The single implementation behind the dashboard route and the public v1 create (is_self_billed=true). Amounts are the
TS's doubles; the rows are written as their Decimals.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.invoice_entries import create_invoice_journal_entry
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.companies.accounting_method import SettingsRead, check_accounting_method
from api.companies.entity_type import resolve_company_entity_type
from api.currency import riksbanken
from api.currency.currency_utils import sek_of_foreign
from api.events.bus import event_bus
from api.events.types import InvoiceCreated, event
from api.invoices.insert_row import insert_returning
from api.invoices.rows import select_invoice_with_customer_and_items, select_one
from api.invoices.self_billed_amounts import self_billed_sale_amounts
from api.invoices.vat_rules import get_permitted_vat_rates, get_vat_rules

log = structlog.get_logger("self-billed-sale")


@dataclass(slots=True)
class SelfBilledSaleDraft:
  customer: dict[str, Any]
  items: list[dict[str, Any]]
  subtotal: float
  vat_amount: float
  total: float
  subtotal_sek: Any
  vat_amount_sek: Any
  total_sek: Any
  exchange_rate: Any
  exchange_rate_date: str | None
  currency: str
  vat_treatment: str
  moms_ruta: str | None
  reverse_charge_text: str | None
  vat_rate: float | None


@dataclass(slots=True)
class SelfBilledResult:
  ok: bool
  draft: SelfBilledSaleDraft | None = None
  invoice: dict[str, Any] | None = None
  failure: dict[str, Any] | None = None


def _failure(code: str, **fields: Any) -> SelfBilledResult:
  return SelfBilledResult(ok=False, failure={"code": code, **fields})


async def resolve_self_billed_sale_draft(session: AsyncSession, company_id: Any, input_: Mapping[str, Any]) -> SelfBilledResult:
  """Validate and cost a received self-billing invoice. No writes, no number consumption."""
  try:
    async with session.begin_nested():
      customer = await select_one(
        session,
        "SELECT id, name, customer_type, vat_number_validated, country FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": input_["customer_id"], "c": str(company_id)},
      )
  except DBAPIError:
    customer = None
  if customer is None:
    return _failure("customer_not_found", customerId=input_["customer_id"])

  validated = bool(customer.get("vat_number_validated")) if customer.get("vat_number_validated") is not None else False
  vat_rules = get_vat_rules(customer["customer_type"], validated, customer.get("country"))
  # Gate on the PERMITTED set, not the picker default, exactly like build_invoice_write_data: a self-bill transcribes
  # what the customer actually invoiced in our name, Swedish rates for supplies taxed where performed included.
  permitted = get_permitted_vat_rates(customer["customer_type"], validated, customer.get("country"))
  allowed_rates = list(dict.fromkeys(r.rate for r in permitted))

  for item in input_["items"]:
    item_rate = item["vat_rate"] if item.get("vat_rate") is not None else vat_rules.rate
    if item_rate not in allowed_rates:
      return _failure("vat_rule_violation", attemptedRate=item_rate, allowedRates=allowed_rates, customerType=customer["customer_type"])

  # Whole-öre line nets, and the customer's document's VAT per rate: on the summed base, or the figure the document states
  # (vat_breakdown), spread over the lines (crm#1367).
  amounts = self_billed_sale_amounts(input_["items"], vat_rules.rate, input_.get("vat_breakdown"))
  if not amounts.ok:
    return _failure("vat_breakdown_mismatch", details=amounts.details)
  items = [
    {
      "sort_order": i,
      "description": item["description"],
      "quantity": item["quantity"],
      "unit": item["unit"],
      "unit_price": item["unit_price"],
      **amounts.lines[i],
    }
    for i, item in enumerate(input_["items"])
  ]
  subtotal, vat_amount, total = amounts.subtotal, amounts.vat_amount, amounts.total

  unique_rates = list(dict.fromkeys(item["vat_rate"] if item.get("vat_rate") is not None else vat_rules.rate for item in input_["items"]))
  vat_rate = None if len(unique_rates) > 1 else (unique_rates[0] if unique_rates else vat_rules.rate)

  # Foreign currency: the rate on the INVOICE date (ML 7 kap 7§). Refuse rather than a silent 1:1 booking.
  exchange_rate: Any = None
  exchange_rate_date: str | None = None
  subtotal_sek: Any = None
  vat_amount_sek: Any = None
  total_sek: Any = None
  if input_["currency"] != "SEK":
    rate_data = await riksbanken.fetch_exchange_rate(input_["currency"], input_["invoice_date"], session)
    if not rate_data:
      return _failure("fx_rate_unavailable", currency=input_["currency"], invoiceDate=input_["invoice_date"])
    exchange_rate = rate_data["rate"]
    exchange_rate_date = rate_data["date"]
    subtotal_sek = sek_of_foreign(subtotal, exchange_rate)
    vat_amount_sek = sek_of_foreign(vat_amount, exchange_rate)
    total_sek = sek_of_foreign(total, exchange_rate)

  return SelfBilledResult(
    ok=True,
    draft=SelfBilledSaleDraft(
      customer=customer,
      items=items,
      subtotal=subtotal,
      vat_amount=vat_amount,
      total=total,
      subtotal_sek=subtotal_sek,
      vat_amount_sek=vat_amount_sek,
      total_sek=total_sek,
      exchange_rate=exchange_rate,
      exchange_rate_date=exchange_rate_date,
      currency=input_["currency"],
      vat_treatment=vat_rules.treatment,
      moms_ruta=vat_rules.moms_ruta,
      reverse_charge_text=vat_rules.reverse_charge_text or None,
      vat_rate=vat_rate,
    ),
  )


async def _delete_invoice(session: AsyncSession, invoice_id: Any) -> None:
  try:
    async with session.begin_nested():
      await session.execute(text("DELETE FROM invoices WHERE id = CAST(:id AS uuid)"), {"id": str(invoice_id)})
  except DBAPIError:
    pass


async def create_self_billed_sale_invoice(session: AsyncSession, company_id: Any, user_id: Any, input_: Mapping[str, Any]) -> SelfBilledResult:
  """Insert the row, its items and (under faktureringsmetoden) book the registration entry. Rolls back on any failure;
  re-raises an unexpected booking error (e.g. a period-lock trigger) after rolling back."""
  resolved = await resolve_self_billed_sale_draft(session, company_id, input_)
  if not resolved.ok:
    return resolved
  draft = resolved.draft
  assert draft is not None

  try:
    async with session.begin_nested():
      invoice = await insert_returning(
        session,
        "invoices",
        {
          "user_id": str(user_id),
          "company_id": str(company_id),
          "customer_id": input_["customer_id"],
          "invoice_number": None,
          "is_self_billed": True,
          "external_invoice_number": input_["external_invoice_number"],
          "self_billing_agreement_ref": input_.get("self_billing_agreement_ref"),
          "received_date": input_["received_date"],
          "invoice_date": input_["invoice_date"],
          "due_date": input_["due_date"],
          # Booked + awaiting/with payment: never a draft.
          "status": "sent",
          "currency": input_["currency"],
          "exchange_rate": draft.exchange_rate,
          "exchange_rate_date": draft.exchange_rate_date,
          "subtotal": draft.subtotal,
          "subtotal_sek": draft.subtotal_sek,
          "vat_amount": draft.vat_amount,
          "vat_amount_sek": draft.vat_amount_sek,
          "total": draft.total,
          "total_sek": draft.total_sek,
          "remaining_amount": draft.total,
          "vat_treatment": draft.vat_treatment,
          "vat_rate": draft.vat_rate,
          "moms_ruta": draft.moms_ruta,
          "reverse_charge_text": draft.reverse_charge_text,
          "notes": input_.get("notes"),
          "document_type": "invoice",
        },
      )
  except DBAPIError as e:
    log.error("self-billed invoice insert failed", error=repr(e))
    return _failure("insert_failed", pgCode=pg_error_code(e), pgMessage=pg_error_message(e))

  try:
    async with session.begin_nested():
      for item in draft.items:
        await insert_returning(session, "invoice_items", {"invoice_id": invoice["id"], **item})
  except DBAPIError as e:
    # Items insert failed: remove the orphaned invoice header.
    await _delete_invoice(session, invoice["id"])
    log.error("self-billed invoice items insert failed; rolled back", error=repr(e), invoiceId=invoice["id"])
    return _failure("items_failed", pgCode=pg_error_code(e), pgMessage=pg_error_message(e))

  try:
    async with session.begin_nested():
      settings = await select_one(
        session, "SELECT accounting_method, entity_type FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)}
      )
    settings_read = SettingsRead(data=settings)
  except DBAPIError as e:
    settings, settings_read = None, SettingsRead(data=None, error=e)
  # Fail closed (accounted#58): whether the sale is booked now or at payment follows the method, so an unreadable one rolls
  # the header back instead of guessing faktureringsmetoden.
  method = check_accounting_method(settings_read)
  if not method.ok:
    assert method.error is not None
    await _delete_invoice(session, invoice["id"])
    log.error("self-billed invoice refused: accounting method unavailable; rolled back", error=repr(method.error), invoiceId=invoice["id"])
    raise method.error
  entity_type = await resolve_company_entity_type(session, company_id, (settings or {}).get("entity_type"))

  try:
    async with session.begin_nested():
      complete = await select_invoice_with_customer_and_items(session, invoice["id"])
  except DBAPIError:
    complete = None

  # Faktureringsmetoden: book the registration entry now. Kontantmetoden: leave unbooked until payment.
  if method.accounting_method == "accrual":
    if complete is None:
      await _delete_invoice(session, invoice["id"])
      log.error("self-billed invoice re-fetch returned no row before booking; rolled back", invoiceId=invoice["id"])
      return _failure("insert_failed", stage="refetch_before_booking")
    try:
      async with session.begin_nested():
        journal_entry = await create_invoice_journal_entry(
          session,
          company_id,
          user_id,
          complete,
          entity_type,
          draft.customer["name"],
          {
            "descriptionPrefix": "Självfaktura",
            "numberOverride": input_["external_invoice_number"],
            # The person (or the API client) registered the received självfaktura.
            "posting": lambda: {"link_basis": link_basis_columns("user_created")},
          },
        )
    except Exception as err:
      await _delete_invoice(session, invoice["id"])
      log.error("failed to book self-billed invoice; rolled back", error=repr(err), invoiceId=invoice["id"])
      raise
    if not journal_entry:
      # No open fiscal period: roll back so we never leave an unbooked sale.
      await _delete_invoice(session, invoice["id"])
      return _failure("no_fiscal_period")
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE invoices SET journal_entry_id = CAST(:j AS uuid) WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"j": str(journal_entry["id"]), "id": str(invoice["id"]), "c": str(company_id)},
        )
    except DBAPIError as e:
      # The verifikat is committed (immutable): never rolled back over a failed convenience link.
      log.error("self-billed invoice booked but journal_entry_id link failed", error=repr(e), invoiceId=invoice["id"], journalEntryId=journal_entry["id"])

  try:
    async with session.begin_nested():
      final = await select_invoice_with_customer_and_items(session, invoice["id"])
  except DBAPIError:
    final = None
  response_invoice = final or complete or invoice

  await event_bus.emit(event(InvoiceCreated(invoice=response_invoice, company_id=str(company_id), user_id=str(user_id))), session=session)
  return SelfBilledResult(ok=True, invoice=response_invoice)
