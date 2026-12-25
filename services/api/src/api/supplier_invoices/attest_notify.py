"""Tell the attesters when an invoice that needs their attest is registered: port of
src/lib/supplier-invoices/attest-notify.ts.

Two surfaces. The worklist row ("Attestera {leverantör} {belopp}" on Hem) is derived from the policy and the trail on
every read, so it needs nothing written here. The mail goes to each attester whose approval would count
(attest_askees: with limits, only those whose limit covers the invoice unless it needs two attesters) and who has not
switched the mail off (notification_settings.attest_request_email_enabled, default on).

Batched (crm#1569): a registration only queues the invoice (queue_attest_request); the request job (attest_mail_run.py)
sends each attester one mail per company and round, once the company has registered nothing new for 15 minutes. The TS
mailed at once, one invoice per mail (notifyAttestersOfInvoice), while the queue's table had not reached the database.
Here the table ships with the schema, so nothing calls notify_attesters_of_invoice; it is ported as the one sender of
the single-invoice links the /attest/{token} door still opens.

Bound to supplier_invoice.registered through ATTEST_NOTIFY_CONSUMER (api.events.registry).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt
from api.common.zod import js_trim
from api.events.consumers import ConsumerEvent, EventConsumer, EventConsumerContext, event_consumer
from api.events.types import SupplierInvoiceRegistered
from api.logging import Logger
from api.mailer.attest_request_templates import AttestRequestEmailData
from api.mailer.brand_sender import get_base_url_for_company
from api.mailer.send_attest_request import send_attest_request_mail
from api.supplier_invoices.attest_batches import queue_attest_request
from api.supplier_invoices.attest_links import attest_link_url, mark_attest_link_mailed, mint_attest_link
from api.supplier_invoices.attest_policy import attest_askees, attest_progress, invoice_needs_attest
from api.supplier_invoices.attest_policy_read import (
  invoice_facts,
  load_accounting_method,
  load_attest_limits,
  load_attest_policy,
  load_invoice_projects,
  read_rows,
  with_projects,
)
from api.supplier_invoices.attest_service import load_attest_members, load_attest_people

_log: Logger = structlog.get_logger("supplier-invoices/attest-notify")


@dataclass(slots=True)
class AttestNotifyResult:
  mailed: int = 0
  skipped_opted_out: int = 0
  skipped_no_email: int = 0


@dataclass(frozen=True, slots=True)
class _WaitingInvoice:
  policy: Mapping[str, Any]
  accounting_method: str | None
  invoice: dict[str, Any]


async def _waiting_invoice(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> _WaitingInvoice | None:
  """The invoice when the policy governs it and it waits for attest, else None."""
  policy = await load_attest_policy(session, company_id)
  if not policy["enabled"]:
    return None
  rows = await read_rows(
    session,
    """SELECT si.id, si.user_id, si.status, si.approved_at, si.is_credit_note, si.currency, si.total, si.total_sek, si.exchange_rate,
              si.supplier_invoice_number, si.arrival_number, si.due_date,
              (SELECT s.name FROM suppliers s WHERE s.id = si.supplier_id AND s.company_id = si.company_id) AS supplier_name
         FROM supplier_invoices si WHERE si.company_id = CAST(:c AS uuid) AND si.id = CAST(:id AS uuid)""",
    {"c": str(company_id), "id": invoice_id},
  )
  accounting_method = await load_accounting_method(session, company_id)
  if not rows:
    return None
  invoice = invoice_facts(rows[0])
  if invoice["approved_at"] or invoice["status"] not in ("registered", "overdue") or not invoice_needs_attest(policy, accounting_method, invoice):
    return None
  return _WaitingInvoice(policy=policy, accounting_method=accounting_method, invoice=invoice)


async def notify_attesters_of_invoice(session: AsyncSession, company_id: UUID | str, invoice_id: str, log: Logger = _log) -> AttestNotifyResult:
  """Mail every attester who may attest the invoice. Returns what was sent; does nothing when the policy does not govern
  it."""
  result = AttestNotifyResult()
  waiting = await _waiting_invoice(session, company_id, invoice_id)
  if waiting is None:
    return result
  policy, invoice = waiting.policy, waiting.invoice

  members = await load_attest_members(session, company_id)
  limits = await load_attest_limits(session, company_id)
  projects = await load_invoice_projects(session, company_id, policy, [invoice["id"]])
  # The step the invoice is at (the förattestants first, #192), and the substitutes standing in for them.
  progress = attest_progress(policy, waiting.accounting_method, with_projects(invoice, projects), [], members.attesters, limits)
  recipients = attest_askees(progress)
  if not recipients:
    return result

  people = await load_attest_people(session, [*recipients, invoice["user_id"]])
  # Unread preferences or an unread company name stop no mail, as in the TS.
  prefs = await attempt(
    session,
    "SELECT user_id FROM notification_settings WHERE user_id = ANY(CAST(:ids AS uuid[])) AND attest_request_email_enabled IS FALSE",
    {"ids": recipients},
  )
  opted_out = {str(row["user_id"]) for row in prefs.rows}
  company = await attempt(session, "SELECT name FROM companies WHERE id = CAST(:c AS uuid)", {"c": str(company_id)})
  company_name = js_trim((company.rows[0]["name"] if company.rows else None) or "") or "Företaget"
  base_url = await get_base_url_for_company(company_id)
  registrant = people[invoice["user_id"]]

  for attester_id in recipients:
    if attester_id in opted_out:
      result.skipped_opted_out += 1
      continue
    email = js_trim(people[attester_id]["email"] or "")
    if not email:
      result.skipped_no_email += 1
      continue
    link = await mint_attest_link(session, company_id, invoice["id"], attester_id)
    sent = await send_attest_request_mail(
      company_id=company_id,
      email=email,
      log=log,
      data=AttestRequestEmailData(
        company_name=company_name,
        supplier_name=js_trim(invoice["supplier_name"] or "") or "Leverantören",
        invoice_number=invoice["supplier_invoice_number"],
        arrival_number=invoice["arrival_number"],
        total=invoice["total"],
        currency=invoice["currency"],
        due_date=invoice["due_date"],
        registered_by=registrant["name"] if registrant["name"] is not None else registrant["email"],
        approve_url=attest_link_url(base_url, link.token, "approve"),
        reject_url=attest_link_url(base_url, link.token, "reject"),
        expires_at=link.expires_at.isoformat(),
      ),
    )
    if sent:
      result.mailed += 1
      try:
        await mark_attest_link_mailed(session, link.link_id)
      except Exception as error:
        log.warning("attest link mail not logged on the row", message=str(error))
  return result


async def ask_attesters_of_invoice(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> Literal["not_needed", "queued"]:
  """A registration: when the policy governs the invoice and it waits for attest, queue it for the batched request."""
  if await _waiting_invoice(session, company_id, invoice_id) is None:
    return "not_needed"
  await queue_attest_request(session, company_id, invoice_id)
  return "queued"


async def handle_supplier_invoice_registered(payload: SupplierInvoiceRegistered, session: AsyncSession | None) -> None:
  """The supplier_invoice.registered handler. A failure raises to the event bus, which logs it as an error with the event
  type and this consumer's name and keeps it from the registration and the other consumers: an invoice that was not
  queued is never asked again, so it must reach error tracking."""
  invoice_id = str(payload.supplier_invoice["id"])
  if session is not None:
    await ask_attesters_of_invoice(session, payload.company_id, invoice_id)
    return
  from api.worker import AsyncSessionMaker

  async with AsyncSessionMaker() as own:
    await ask_attesters_of_invoice(own, payload.company_id, invoice_id)
    await own.commit()


async def _handle(event: ConsumerEvent, _ctx: EventConsumerContext, session: AsyncSession | None) -> None:
  await handle_supplier_invoice_registered(cast(SupplierInvoiceRegistered, event.payload), session)


ATTEST_NOTIFY_CONSUMER: EventConsumer = event_consumer(
  id="attest-notify", owner="supplier-invoices", event_types=["supplier_invoice.registered"], handle=_handle
)
"""The attest mail to each attester when an invoice that needs attest is registered."""
