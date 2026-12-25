"""Tell whoever registered supplier invoices what the attester decided: port of
src/lib/supplier-invoices/attest-decision-notify.ts (ported early by purchasing.delta.02).

Every invoice one attester decided in one go becomes one mail per recipient. The registrant is told; when they have
left the company or have no address, the company's owners and admins are told instead: those on the byrå team when the
company has a byrå, else all of them. Nobody is told about their own decision, and an invoice the policy does not
govern tells nobody. An approval is told only once it completed the attest (approved_at is set). A failed read sends
nothing: notify_attest_decisions raises, and the doors call the `safely` variant, which logs it.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.mailer.attest_decision_templates import AttestDecisionEmailData, AttestDecisionEmailInvoice
from api.mailer.brand_sender import get_base_url_for_company
from api.mailer.send_attest_decision import send_attest_decision_mail
from api.supplier_invoices.attest_audience import load_attest_audience
from api.supplier_invoices.attest_policy import invoice_needs_attest
from api.supplier_invoices.attest_policy_read import invoice_facts, load_accounting_method, load_attest_policy, read_rows

log = structlog.get_logger("supplier-invoices/attest-decision-notify")


@dataclass(frozen=True, slots=True)
class AttestDecisionNotice:
  """`comment` is a rejection's; None for an approval or a rejection without one."""

  invoice_id: str
  decision: Literal["approved", "rejected"]
  comment: str | None = None


@dataclass(slots=True)
class AttestDecisionNotifyResult:
  """`skipped_no_recipient`: invoices nobody could be told about (no registrant to reach and no owner or admin with an
  address)."""

  mailed: int = 0
  skipped_no_recipient: int = 0


def decision_recipients(
  *, registrant_id: str, attester_id: str, writers: Mapping[str, str], reachable: Collection[str], byra_team: Collection[str]
) -> tuple[list[str], Literal["registrant", "fallback"]]:
  """Who hears about an invoice: its registrant while they are a member who keeps the books and has an address, else
  the fallback; never the attester."""
  if registrant_id == attester_id:
    return [], "registrant"
  if registrant_id in writers and registrant_id in reachable:
    return [registrant_id], "registrant"
  keepers = [user_id for user_id, role in writers.items() if role in ("owner", "admin") and user_id != attester_id and user_id in reachable]
  return [user_id for user_id in keepers if user_id in byra_team] or keepers, "fallback"


async def notify_attest_decisions(
  session: AsyncSession, company_id: UUID | str, attester_id: str, decisions: Sequence[AttestDecisionNotice], logger: Any = log
) -> AttestDecisionNotifyResult:
  result = AttestDecisionNotifyResult()
  if not decisions:
    return result
  policy = await load_attest_policy(session, company_id)
  if not policy["enabled"]:
    return result

  accounting_method = await load_accounting_method(session, company_id)
  rows = await read_rows(
    session,
    """SELECT si.id, si.user_id, si.approved_at, si.is_credit_note, si.currency, si.total, si.total_sek, si.exchange_rate, si.supplier_invoice_number,
              si.arrival_number, si.due_date,
              (SELECT s.name FROM suppliers s WHERE s.id = si.supplier_id AND s.company_id = si.company_id) AS supplier_name
         FROM supplier_invoices si WHERE si.company_id = CAST(:c AS uuid) AND si.id = ANY(CAST(:ids AS uuid[]))""",
    {"c": str(company_id), "ids": list({d.invoice_id for d in decisions})},
  )
  invoices = {str(row["id"]): facts for row in rows if invoice_needs_attest(policy, accounting_method, facts := invoice_facts(row))}
  # An approval that did not complete the attest (the first of two attesters) is no answer yet.
  told = [d for d in decisions if d.invoice_id in invoices and (d.decision != "approved" or invoices[d.invoice_id]["approved_at"])]
  if not told:
    return result

  audience = await load_attest_audience(session, company_id, [attester_id, *(invoice["user_id"] for invoice in invoices.values())])

  # One mail per recipient, carrying every invoice of theirs in this answer.
  mails: dict[str, list[AttestDecisionEmailInvoice]] = {}
  reasons: dict[str, Literal["registrant", "fallback"]] = {}
  for decision in told:
    invoice = invoices[decision.invoice_id]
    recipient_ids, reason = decision_recipients(
      registrant_id=invoice["user_id"], attester_id=attester_id, writers=audience.writers, reachable=audience.reachable, byra_team=audience.byra_team
    )
    if not recipient_ids and invoice["user_id"] != attester_id:
      result.skipped_no_recipient += 1
    for recipient_id in recipient_ids:
      if reason == "registrant" or recipient_id not in reasons:
        reasons[recipient_id] = reason
      mails.setdefault(recipient_id, []).append(
        AttestDecisionEmailInvoice(
          supplier_name=(invoice["supplier_name"] or "").strip() or "Leverantören",
          invoice_number=invoice["supplier_invoice_number"],
          arrival_number=invoice["arrival_number"],
          total=invoice["total"],
          currency=invoice["currency"],
          due_date=invoice["due_date"],
          decision=decision.decision,
          comment=decision.comment if decision.decision == "rejected" else None,
        )
      )
  if not mails:
    return result

  base_url = (await get_base_url_for_company(company_id)).rstrip("/")
  attester = audience.people.get(attester_id)
  attester_name = (attester.name or attester.email if attester else None) or "Attestanten"
  for recipient_id, invoices_told in mails.items():
    email = audience.people[recipient_id].email
    if not email:
      continue
    any_approved = any(invoice.decision == "approved" for invoice in invoices_told)
    sent = await send_attest_decision_mail(
      company_id=company_id,
      email=email,
      log=logger,
      data=AttestDecisionEmailData(
        company_name=audience.company_name,
        attester_name=attester_name,
        invoices=invoices_told,
        list_url=f"{base_url}/supplier-invoices?tab={'to_pay' if any_approved else 'registered'}",
        reason=reasons[recipient_id],
      ),
    )
    if sent:
      result.mailed += 1
  return result


async def notify_attest_decisions_safely(session: AsyncSession, company_id: UUID | str, attester_id: str, decisions: Sequence[AttestDecisionNotice]) -> None:
  """A door's call: tell the registrants about decisions already stored, and never let a failure reach them."""
  try:
    await notify_attest_decisions(session, company_id, attester_id, decisions)
  except Exception as error:
    log.warning("attest decision mail not sent", companyId=str(company_id), invoiceIds=[d.invoice_id for d in decisions], message=str(error))


class AttestDecisionBatch:
  """Decisions a door makes one at a time but the people behind them answered in one go, such as a bulk approval of
  staged attests: the door passes the batch to every attest call, the service adds each answer the moment it is stored
  instead of mailing, and the door flushes once, in a finally: one mail per company and attester."""

  def __init__(self) -> None:
    self._groups: dict[tuple[str, str], list[AttestDecisionNotice]] = {}

  def add(self, company_id: UUID | str, attester_id: str, notice: AttestDecisionNotice) -> None:
    self._groups.setdefault((str(company_id), attester_id), []).append(notice)

  @property
  def size(self) -> int:
    """How many decisions wait to be told."""
    return sum(len(notices) for notices in self._groups.values())

  async def flush(self, session: AsyncSession) -> None:
    """Tell every registrant; never raises."""
    pending, self._groups = self._groups, {}
    for (company_id, attester_id), notices in pending.items():
      await notify_attest_decisions_safely(session, company_id, attester_id, notices)
