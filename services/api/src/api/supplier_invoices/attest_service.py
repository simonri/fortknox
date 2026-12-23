"""Attesting a supplier invoice: port of approveSupplierInvoice of src/lib/supplier-invoices/attest-service.ts and of the
function attest_supplier_invoice it calls (with supplier_invoice_attest_ruling and its helpers), ported early by
purchasing.delta.02. The rest of the file (reject, the invoice's attest status, the policy and substitute writers) is
purchasing.api.09's.

Every door (the dashboard, v1, the approved agent operation, the mail's links) attests here and names the attester and
the source. Without a policy that governs the invoice this is the approval it has always been, with a row in the trail.
Under the policy the decision is refused for anyone who may not attest (ATTEST_NOT_ALLOWED), already did in this round
(ATTEST_ALREADY_GIVEN) or whose limit cannot count toward the invoice (ATTEST_LIMIT_EXCEEDED); an allowed one is
recorded, and approved_at is set once the policy is satisfied.

The TS kept the rules twice, in attest-policy.ts for the dry run and in SQL under the invoice lock. Here both go
through `_rule`, the decision after `SELECT ... FOR UPDATE`, so approvals of one invoice still take turns.
"""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message
from api.auth.invoicer_role import is_attest_role, is_bookkeeping_writer_role
from api.bookkeeping.actor_context import get_actor
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_row, pg_value
from api.bookkeeping.unattended_ceiling import actor_unattended_ceiling
from api.common.dates import today_iso_stockholm
from api.common.db.context import DBContext, current_db_context, set_session_context
from api.events.bus import event_bus
from api.events.types import SupplierInvoiceApproved, event
from api.supplier_invoices.attest_batches import requeue_attest_request
from api.supplier_invoices.attest_decision_notify import AttestDecisionBatch, AttestDecisionNotice, notify_attest_decisions_safely
from api.supplier_invoices.attest_policy import attest_progress, invoice_total_sek, rule_on_approval
from api.supplier_invoices.attest_policy_read import (
  invoice_facts,
  load_accounting_method,
  load_attest_limits,
  load_attest_policy,
  load_attest_trails,
  load_invoice_projects,
  read_rows,
  with_projects,
)
from api.supplier_invoices.lifecycle import can_approve_supplier_invoice, resolve_unsettled_status

type AttestSource = Literal["app", "email_link", "api", "mcp"]

_INVOICE = """
  SELECT id, company_id, user_id, status, approved_at, approved_by, due_date, remaining_amount, currency, total, total_sek, exchange_rate, is_credit_note
    FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)
"""

_READ_ONLY_SV = "Med läsbehörighet kan du bara attestera fakturor som attestreglerna ber dig attestera."
_NOT_MEMBER_SV = "Bara den som för företagets bokföring, eller som attestreglerna gör till attestant, kan attestera leverantörsfakturor."
_OTHER_STEP_SV = "Fakturan väntar på ett annat atteststeg: förattesten först, sedan attesten."


@dataclass(frozen=True, slots=True)
class AttestMembers:
  """The company's members whose attest can count (`attesters`: owner, admin, member, viewer) and those of them who keep
  the books (`writers`): an invoice no policy governs is attested or rejected only by the latter."""

  attesters: frozenset[str]
  writers: frozenset[str]


async def load_attest_members(session: AsyncSession, company_id: UUID | str) -> AttestMembers:
  rows = await read_rows(session, "SELECT user_id, role FROM company_members WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})
  return AttestMembers(
    attesters=frozenset(str(row["user_id"]) for row in rows if is_attest_role(row["role"])),
    writers=frozenset(str(row["user_id"]) for row in rows if is_bookkeeping_writer_role(row["role"])),
  )


def decider_refusal(members: AttestMembers, user_id: str, *, unrestricted: bool) -> Literal["not_member", "read_only"] | None:
  """Who may decide an invoice before the rules do: someone whose attest can count, and for an invoice no policy governs
  only someone who keeps the books. A viewer decides only where the policy names them (crm#1569)."""
  if user_id not in members.attesters:
    return "not_member"
  if unrestricted and user_id not in members.writers:
    return "read_only"
  return None


@dataclass(frozen=True, slots=True)
class _AttestFacts:
  """What the rules read about one invoice, in one snapshot."""

  policy: Mapping[str, Any]
  accounting_method: str | None
  invoice: Mapping[str, Any]
  attestations: list[dict[str, Any]]
  members: AttestMembers
  limits: Mapping[str, Decimal | None]

  @property
  def active_members(self) -> frozenset[str] | None:
    return self.members.attesters if self.policy["enabled"] else None

  def progress(self) -> dict[str, Any]:
    return attest_progress(self.policy, self.accounting_method, self.invoice, self.attestations, self.active_members, self.limits)


async def _load_facts(session: AsyncSession, company_id: UUID | str, invoice: Mapping[str, Any]) -> _AttestFacts:
  policy = await load_attest_policy(session, company_id)
  projects = await load_invoice_projects(session, company_id, policy, [invoice["id"]])
  trails = await load_attest_trails(session, company_id, [invoice["id"]])
  return _AttestFacts(
    policy=policy,
    accounting_method=await load_accounting_method(session, company_id),
    invoice=with_projects(invoice, projects),
    attestations=trails.get(invoice["id"], []),
    members=await load_attest_members(session, company_id),
    limits=await load_attest_limits(session, company_id),
  )


def _rule(facts: _AttestFacts, user_id: str) -> dict[str, Any]:
  """supplier_invoice_attest_ruling: a member whose attest can count, the rules, then keeping the books where no policy
  governs. The key an attest comes through is read off the request's commit actor; a person in the app or the mail's
  link is no key."""
  if decider_refusal(facts.members, user_id, unrestricted=False):
    return {"kind": "refused", "code": "FORBIDDEN", "reason": "not_member"}
  actor = get_actor()
  ruling = rule_on_approval(
    facts.policy,
    facts.accounting_method,
    facts.invoice,
    facts.attestations,
    user_id,
    facts.active_members,
    limits=facts.limits,
    via_key=actor is not None and actor.type in ("api_key", "mcp_oauth", "service_account"),
    key_ceiling=actor_unattended_ceiling(actor),
  )
  if ruling["kind"] == "unrestricted" and (reason := decider_refusal(facts.members, user_id, unrestricted=True)):
    return {"kind": "refused", "code": "FORBIDDEN", "reason": reason}
  return ruling


def _refusal_outcome(refusal: Mapping[str, Any]) -> OperationOutcome:
  """A refusal of the rules as the doors answer it."""
  code, reason = refusal["code"], refusal.get("reason")
  if code == "FORBIDDEN":
    return OperationOutcome(ok=False, code=code, message_sv=_READ_ONLY_SV if reason == "read_only" else _NOT_MEMBER_SV, details={"reason": reason})
  if code == "ATTEST_NOT_ALLOWED":
    return OperationOutcome(ok=False, code=code, message_sv=_OTHER_STEP_SV if reason == "other_step" else None, details={"reason": reason})
  if code == "ATTEST_LIMIT_EXCEEDED":
    details = pg_value({"reason": reason, "limit_sek": refusal["limit_sek"], "amount_sek": refusal["amount_sek"]})
    return OperationOutcome(ok=False, code=code, details=details)
  return OperationOutcome(ok=False, code=code)


async def _load_invoice(session: AsyncSession, company_id: UUID | str, invoice_id: str, *, lock: bool = False) -> dict[str, Any] | None:
  rows = await read_rows(session, _INVOICE + (" FOR UPDATE" if lock else ""), {"c": str(company_id), "id": invoice_id})
  return invoice_facts(rows[0]) if rows else None


@asynccontextmanager
async def _database_owned_write(session: AsyncSession, user_id: UUID) -> AsyncIterator[None]:
  """The attest's writes, a savepoint without a session user: the TS ran the function as the service role, since a
  viewer the policy names may attest while enforce_company_writer_role refuses a viewer's own session (crm#1569). The
  audit log still names the attester, as the TS's actor header made it. The request's own context is set again after
  it."""
  own = current_db_context(session) or DBContext()
  try:
    async with session.begin_nested():
      await set_session_context(session, replace(own, user_id=None, acting_user_id=user_id))
      yield
  finally:
    await set_session_context(session, own)


async def attest_supplier_invoice(session: AsyncSession, company_id: UUID | str, invoice_id: str, user_id: str, source: AttestSource) -> dict[str, Any]:
  """The function attest_supplier_invoice: lock the invoice, apply the rules, record the approval and set the marker.
  Answers `ok` with `approved`, `attestation_id`, `status`, `approved_at` and `stage`, or the refusal's `code`. Raises
  when a statement fails; the caller runs it in a savepoint."""
  # A company the attester is no member of has no invoices to them, as under RLS; a member whose role cannot attest gets
  # the ruling's answer.
  membership = "SELECT 1 FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)"
  if not await read_rows(session, membership, {"c": str(company_id), "u": user_id}):
    return {"ok": False, "code": "SI_NOT_FOUND"}
  invoice = await _load_invoice(session, company_id, invoice_id, lock=True)
  if invoice is None:
    return {"ok": False, "code": "SI_NOT_FOUND"}
  if not can_approve_supplier_invoice(invoice):
    return {"ok": False, "code": "SI_APPROVE_NOT_REGISTERED", "current_status": invoice["status"]}

  facts = await _load_facts(session, company_id, invoice)
  ruling = _rule(facts, user_id)
  if ruling["kind"] == "refused":
    return {**ruling, "ok": False}
  recorded = ruling["kind"] == "record"
  sets_marker = not recorded or ruling["satisfies"]
  stage = ruling.get("stage", "final") if recorded else None

  attestation_id = (
    await session.execute(
      # Dated after the lock, not at the transaction's start: a rejection that committed while this call waited is older
      # than this approval, as the ruling counted it.
      text("""
        INSERT INTO supplier_invoice_attestations
          (company_id, supplier_invoice_id, user_id, decision, source, step, limit_sek, amount_sek, stage, on_behalf_of, decided_at)
        VALUES (CAST(:c AS uuid), CAST(:id AS uuid), CAST(:u AS uuid), 'approved', :source, :step, round(CAST(:limit AS numeric), 2),
                CAST(:amount AS numeric), :stage, CAST(CAST(:on_behalf_of AS text) AS uuid), clock_timestamp())
        RETURNING id
      """),
      {
        "c": str(company_id),
        "id": invoice_id,
        "u": user_id,
        "source": source,
        "step": ruling.get("step"),
        "limit": ruling.get("limit_sek"),
        "amount": invoice_total_sek(invoice),
        "stage": stage,
        "on_behalf_of": ruling.get("on_behalf_of"),
      },
    )
  ).scalar_one()

  status, approved_at = invoice["status"], None
  if sets_marker:
    # An attested payable past its due date stays 'overdue'.
    status = resolve_unsettled_status({**invoice, "approved_at": "now"}, today_iso_stockholm())
    approved_at = (
      await session.execute(
        text("""
          UPDATE supplier_invoices SET status = :status, approved_at = now(), approved_by = CAST(:u AS uuid)
           WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) RETURNING approved_at
        """),
        {"status": status, "u": user_id, "id": invoice_id, "c": str(company_id)},
      )
    ).scalar_one()
  return {
    "ok": True,
    "approved": sets_marker,
    "attestation_id": str(attestation_id),
    "status": status,
    "approved_at": pg_value(approved_at),
    "stage": stage,
  }


async def _tell_registrant(ctx: OperationContext, notice: AttestDecisionNotice, decisions: AttestDecisionBatch | None) -> None:
  """Tell the registrant about a stored decision: into the door's batch, else by mail now."""
  if decisions is not None:
    decisions.add(ctx.company_id, str(ctx.user_id), notice)
  else:
    await notify_attest_decisions_safely(ctx.session, ctx.company_id, str(ctx.user_id), [notice])


async def approve_supplier_invoice(
  ctx: OperationContext, invoice_id: str, *, source: AttestSource, dry_run: bool = False, decisions: AttestDecisionBatch | None = None
) -> OperationOutcome:
  """Approve (attest) a supplier invoice as `ctx.user_id`. The data is `invoice` (the row after the call), `approved`
  (this call set approved_at), `attest` (attest_progress after the call) and `attestation_id`.

  A door that decides several invoices in one go passes one AttestDecisionBatch to every call and flushes it once: the
  service then adds the answer to it instead of mailing the registrant itself."""
  session, company_id, user_id = ctx.session, ctx.company_id, str(ctx.user_id)
  invoice = await _load_invoice(session, company_id, invoice_id)
  if invoice is None:
    return OperationOutcome(ok=False, code="SI_NOT_FOUND")
  if not can_approve_supplier_invoice(invoice):
    return OperationOutcome(ok=False, code="SI_APPROVE_NOT_REGISTERED", details={"current_status": invoice["status"]})

  # An attest releases the invoice for payment: an API key attests nothing above its unattended ceiling, its dry run
  # included. A foreign invoice without a SEK value cannot be priced and waits for a person; a credit note releases
  # nothing.
  ceiling = actor_unattended_ceiling()
  if ceiling is not None and not invoice["is_credit_note"]:
    attempted = invoice_total_sek(invoice)
    if attempted is None or attempted > ceiling:
      details = {"attempted": attempted, "limit": ceiling, **({"reason": "sek_total_unknown"} if attempted is None else {})}
      return OperationOutcome(ok=False, code="UNATTENDED_COMMIT_LIMIT_EXCEEDED", details=pg_value(details))

  if dry_run:
    ruling = _rule(await _load_facts(session, company_id, invoice), user_id)
    if ruling["kind"] == "refused":
      return _refusal_outcome(ruling)
    recorded = ruling["kind"] == "record"
    sets_marker = not recorded or ruling["satisfies"]
    preview: dict[str, Any] = {
      "supplier_invoice_id": invoice["id"],
      "status": resolve_unsettled_status({**invoice, "approved_at": "now"}, today_iso_stockholm()) if sets_marker else invoice["status"],
      "attest_required": recorded,
      "completes_attest": sets_marker,
      "attest_remaining_user_ids": ruling["remaining_after"] if recorded else [],
    }
    if recorded:
      preview |= {"attest_step": ruling["step"], "attest_limit_sek": ruling["limit_sek"]}
      preview |= {f"attest_{key}": ruling[key] for key in ("stage", "on_behalf_of") if key in ruling}
    return OperationOutcome(ok=True, dry_run=True, preview=pg_value(preview))

  try:
    async with _database_owned_write(session, UUID(user_id)):
      answer = await attest_supplier_invoice(session, company_id, invoice["id"], user_id, source)
  except DBAPIError as error:
    ctx.log.error("supplier invoice attest failed", error=db_message(error), invoiceId=invoice["id"])  # noqa: TRY400 -- the TS logged the error object
    return OperationOutcome(ok=False, code="SI_APPROVE_UPDATE_FAILED")
  if not answer["ok"]:
    if answer["code"] == "SI_APPROVE_NOT_REGISTERED":
      # Read pending above: another approval (or a status change) landed first.
      return OperationOutcome(ok=False, code=answer["code"], details={"current_status": answer["current_status"], "reason": "race"})
    return _refusal_outcome(answer)

  rows = await read_rows(
    session, "SELECT * FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)", {"c": str(company_id), "id": invoice["id"]}
  )
  current = pg_row(rows[0])
  if answer["approved"]:
    try:
      await event_bus.emit(event(SupplierInvoiceApproved(supplier_invoice=current, company_id=str(company_id), user_id=user_id)), session=session)
    except Exception as err:
      ctx.log.warning("supplier_invoice.approved emit failed", error=str(err))
    await _tell_registrant(ctx, AttestDecisionNotice(invoice_id=invoice["id"], decision="approved"), decisions)

  attest = (await _load_facts(session, company_id, invoice)).progress()
  # This förattest completed the last group: the attesters are asked now, in a round of their own.
  if answer["stage"] == "pre" and not answer["approved"] and attest.get("stage") == "final":
    try:
      await requeue_attest_request(session, company_id, invoice["id"])
    except DBAPIError as error:
      ctx.log.warning("attest request not queued after the förattest; Att göra still asks", invoiceId=invoice["id"], message=db_message(error))
  return OperationOutcome(
    ok=True, data={"invoice": current, "approved": answer["approved"], "attest": pg_value(attest), "attestation_id": answer["attestation_id"]}
  )
