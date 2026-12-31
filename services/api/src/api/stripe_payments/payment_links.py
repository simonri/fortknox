"""Stripe Payment Links for sent invoices (port of src/extensions/general/stripe/lib/payment-links.ts).

`create_invoice_payment_link` is the registry service core's send routes reach through api.integrations.payment_links; the two
event handlers stop a settled or credited invoice's link from taking money. The platform client is synchronous, so its calls
run in a thread."""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import anyio
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message
from api.billing import service as billing
from api.common.db.postgres import AsyncSessionMaker
from api.common.js_error import error_message
from api.companies import capabilities
from api.companies.entitlement_keys import CAPABILITY
from api.events.types import CreditNoteCreated, InvoicePaid
from api.integrations.types import ExtensionContext
from api.invoices.amount_due import invoice_amount_due
from api.invoices.amount_to_pay_fields import company_ore_rounding_for
from api.logging import Logger
from api.money import js_math_round
from api.onboarding import service as onboarding_service
from api.stripe_payments.connect import connected_account_options, is_live_mode, is_stripe_connect_configured
from api.stripe_payments.repository import StripeRepository

log: Logger = structlog.get_logger("stripe/payment-links")

_LEFT_ALONE = "payment link left as it is: no active Stripe connection"


async def create_invoice_payment_link(session: AsyncSession, company_id: str, _user_id: str, invoice: Mapping[str, Any]) -> dict[str, str] | None:
  """The registry service `services["createInvoicePaymentLink"]`: a single-use Stripe Payment Link for an invoice on the
  company's connected account.

  None when this company or invoice is not eligible (no connection, no capability, sandbox, live/test-mode drift, nothing to
  pay): the caller then sends the invoice without a link. Raises on actual Stripe API failures so the caller can surface a
  warning.

  The link amount is what the invoice asks for (invoice_amount_due, the figure its PDF and every payment QR print): "Att betala"
  after öresavrundning and any ROT/RUT deduction, the remainder once partly paid, in the invoice currency (crm#1568). The
  company's öresavrundning is read only for an invoice without its own choice (a draft at send); a failed read raises, so no
  link is priced on a guessed setting.

  Stripe idempotency keys are derived from the invoice id plus the payable amount in minor units: a retried send of the same
  amount reuses the same Price and Payment Link, while a resend after the amount changed mints fresh objects instead of tripping
  Stripe's idempotency conflict (a reused key with different parameters is rejected)."""
  if not is_stripe_connect_configured():
    return None
  # The sandbox never talks to external services.
  if await onboarding_service.is_sandbox_company(session, UUID(company_id)):
    return None
  if not await capabilities.has_capability(session, company_id, CAPABILITY.stripe_payments):
    return None

  connection = await StripeRepository(session, company_id).active_connection()
  if connection is None:
    return None

  # A connection made in one mode must not create links in the other: a platform key swap (test <-> live) would otherwise
  # silently mint links against the wrong account universe.
  if connection["livemode"] != is_live_mode():
    log.warning("live/test mode drift between connection and platform key; skipping link", companyId=company_id, connectionLivemode=connection["livemode"])
    return None

  # In a savepoint: the caller goes on with the transaction after a failure here.
  async with session.begin_nested():
    company = await company_ore_rounding_for(session, company_id, [invoice])
  payable = invoice_amount_due(invoice, company)
  if not payable > 0:
    return None

  stripe = billing.get_stripe()
  opts = connected_account_options(connection["stripe_account_id"])
  invoice_id, invoice_number = str(invoice["id"]), invoice.get("invoice_number")
  unit_amount = int(js_math_round(payable * 100))

  price_params = {
    "currency": invoice["currency"].lower(),
    "unit_amount": unit_amount,
    "product_data": {"name": f"Faktura {invoice_number}" if invoice_number else "Faktura"},
  }
  price_options = {**opts, "idempotency_key": f"acc_inv_price_{invoice_id}_{unit_amount}"}
  price = await anyio.to_thread.run_sync(lambda: stripe.v1.prices.create(price_params, price_options))

  link_params = {
    "line_items": [{"price": price.id, "quantity": 1}],
    # One invoice, one payment: a completed session deactivates the link, so a customer can never pay the same invoice twice
    # through it.
    "restrictions": {"completed_sessions": {"limit": 1}},
    "metadata": {"invoice_id": invoice_id, "company_id": company_id, "invoice_number": "" if invoice_number is None else invoice_number},
  }
  link_options = {**opts, "idempotency_key": f"acc_inv_plink_{invoice_id}_{unit_amount}"}
  link = await anyio.to_thread.run_sync(lambda: stripe.v1.payment_links.create(link_params, link_options))

  log.info("created payment link for invoice", companyId=company_id, invoiceId=invoice_id, paymentLinkId=link.id)
  return {"url": link.url, "externalId": link.id}


async def deactivate_payment_link(session: AsyncSession, company_id: str, payment_link_id: str) -> bool:
  """Deactivate a payment link on the company's connected account."""
  if not is_stripe_connect_configured():
    return False
  connection = await StripeRepository(session, company_id).active_connection()
  if connection is None:
    return False
  stripe = billing.get_stripe()
  opts = connected_account_options(connection["stripe_account_id"])
  await anyio.to_thread.run_sync(lambda: stripe.v1.payment_links.update(payment_link_id, {"active": False}, opts))
  return True


@asynccontextmanager
async def _handler_session(ctx: ExtensionContext | None) -> AsyncIterator[AsyncSession]:
  """The emitter's session, or one of its own when the event was emitted without one."""
  if ctx is not None:
    yield ctx.session
    return
  async with AsyncSessionMaker() as session:
    yield session


async def handle_invoice_paid(payload: InvoicePaid, ctx: ExtensionContext | None = None) -> None:
  """invoice.paid: once an invoice is settled (through Stripe or any other channel), its payment link must stop accepting money.
  Belt to the single-use restriction's suspenders. Best effort: a failure is logged, never surfaced to the flow that emitted the
  event, and it is an error: nothing retries it, and the link keeps taking money for a settled claim."""
  link_id = payload.invoice.get("stripe_payment_link_id")
  if not link_id:
    return
  invoice_id = payload.invoice.get("id")
  try:
    async with _handler_session(ctx) as session:
      deactivated = await deactivate_payment_link(session, payload.company_id, link_id)
    log.info("deactivated payment link after invoice paid" if deactivated else _LEFT_ALONE, invoiceId=invoice_id, paymentLinkId=link_id)
  except Exception as error:
    log.error(  # noqa: TRY400 - the TS log.error
      "failed to deactivate payment link after invoice paid",
      companyId=payload.company_id,
      invoiceId=invoice_id,
      paymentLinkId=link_id,
      reason=error_message(error),
    )


async def handle_credit_note_created(payload: CreditNoteCreated, ctx: ExtensionContext | None = None) -> None:
  """credit_note.created: crediting an invoice voids the claim, so the ORIGINAL invoice's payment link must be deactivated (the
  credit note itself never carries one; derived documents don't copy the column)."""
  original_id = payload.credit_note.get("credited_invoice_id")
  if not original_id:
    return
  original_id = str(original_id)
  try:
    async with _handler_session(ctx) as session:
      original = await StripeRepository(session, payload.company_id).invoice_payment_link(original_id)
      # A failed read must not read as "no link": the credited claim's link would keep taking money.
      if original.error is not None:
        raise RuntimeError(f"credited invoice read failed: {db_message(original.error)}")
      link_id = original.rows[0]["stripe_payment_link_id"] if original.rows else None
      if not link_id:
        return
      deactivated = await deactivate_payment_link(session, payload.company_id, link_id)
    log.info("deactivated payment link after credit note" if deactivated else _LEFT_ALONE, invoiceId=original_id, paymentLinkId=link_id)
  except Exception as error:
    log.error(  # noqa: TRY400 - the TS log.error
      "failed to deactivate payment link after credit note", companyId=payload.company_id, invoiceId=original_id, reason=error_message(error)
    )
