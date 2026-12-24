"""Attesting a supplier invoice: port of src/lib/supplier-invoices/attest-service.ts, with the SQL functions it calls
(attest_supplier_invoice with supplier_invoice_attest_ruling and its helpers, save_company_attest_policy,
add_company_attest_substitute, remove_company_attest_substitute). The approval was ported early by purchasing.delta.02,
the rest by purchasing.api.07.

Every door (the dashboard, v1, the approved agent operation, the mail's links) attests here and names the attester and
the source. Without a policy that governs the invoice this is the approval it has always been, with a row in the trail.
Under the policy the decision is refused for anyone who may not attest (ATTEST_NOT_ALLOWED), already did in this round
(ATTEST_ALREADY_GIVEN) or whose limit cannot count toward the invoice (ATTEST_LIMIT_EXCEEDED); an allowed one is
recorded, and approved_at is set once the policy is satisfied.

The TS kept the rules twice, in attest-policy.ts for the dry run and in SQL under the invoice lock. Here both go
through `_rule`, the decision after `SELECT ... FOR UPDATE`, so approvals of one invoice still take turns.
"""

from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message, sqlstate
from api.auth.invoicer_role import is_attest_role, is_bookkeeping_writer_role
from api.auth.service import is_company_admin
from api.bookkeeping.actor_context import get_actor
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.rows import pg_row, pg_value
from api.bookkeeping.unattended_ceiling import actor_unattended_ceiling
from api.common.dates import today_iso_stockholm
from api.common.db.context import DBContext, current_db_context, set_session_context
from api.common.js_error import js_slice
from api.common.zod import js_trim
from api.events.bus import event_bus
from api.events.types import SupplierInvoiceApproved, event
from api.money import round_ore
from api.supplier_invoices.attest_batches import requeue_attest_request
from api.supplier_invoices.attest_decision_notify import AttestDecisionBatch, AttestDecisionNotice, notify_attest_decisions_safely
from api.supplier_invoices.attest_policy import (
  ATTEST_COMMENT_MAX,
  AttestLimits,
  attest_levels_on,
  attest_limit_of,
  attest_progress,
  invoice_needs_attest,
  invoice_total_sek,
  latest_rejection,
  rule_on_approval,
  rule_on_rejection,
  same_id_set,
)
from api.supplier_invoices.attest_policy_read import (
  invoice_facts,
  load_accounting_method,
  load_attest_limits,
  load_attest_policy,
  load_attest_trails,
  load_invoice_projects,
  load_project_names,
  load_project_values,
  read_rows,
  with_projects,
)
from api.supplier_invoices.lifecycle import can_approve_supplier_invoice, resolve_unsettled_status
from api.supplier_invoices.rows import to_json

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


def _attest_key() -> dict[str, Any]:
  """The key the caller attests through, with its unattended ceiling; none for a person."""
  actor = get_actor()
  return {
    "via_key": actor is not None and actor.type in ("api_key", "mcp_oauth", "service_account"),
    "key_ceiling": actor_unattended_ceiling(actor),
  }


def _rule(facts: _AttestFacts, user_id: str) -> dict[str, Any]:
  """supplier_invoice_attest_ruling: a member whose attest can count, the rules, then keeping the books where no policy
  governs. The key an attest comes through is read off the request's commit actor; a person in the app or the mail's
  link is no key."""
  if decider_refusal(facts.members, user_id, unrestricted=False):
    return {"kind": "refused", "code": "FORBIDDEN", "reason": "not_member"}
  ruling = rule_on_approval(
    facts.policy,
    facts.accounting_method,
    facts.invoice,
    facts.attestations,
    user_id,
    facts.active_members,
    limits=facts.limits,
    **_attest_key(),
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
                round(CAST(:amount AS numeric), 2), :stage, CAST(CAST(:on_behalf_of AS text) AS uuid), clock_timestamp())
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


async def _read_back(ctx: OperationContext, invoice: Mapping[str, Any], answer: Mapping[str, Any]) -> dict[str, Any]:
  """The invoice after its attest. The attest is stored, so its event goes out whatever this read answers."""
  try:
    rows = await read_rows(
      ctx.session,
      "SELECT * FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
      {"c": str(ctx.company_id), "id": invoice["id"]},
    )
    return pg_row(rows[0])
  except DBAPIError as error:
    ctx.log.warning("attested invoice not read back; answering what the attest returned", invoiceId=invoice["id"], message=db_message(error))
    marker = {"approved_at": answer.get("approved_at"), "approved_by": str(ctx.user_id)} if answer["approved"] else {}
    return pg_row({**invoice, "status": answer["status"], **marker})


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

  # A door's batch takes the answer now, before any read below can fail; the direct mail waits until the event is out, so
  # a slow mail provider never holds the event up.
  notice = AttestDecisionNotice(invoice_id=invoice["id"], decision="approved")
  if answer["approved"] and decisions is not None:
    await _tell_registrant(ctx, notice, decisions)
  current = await _read_back(ctx, invoice, answer)
  if answer["approved"]:
    try:
      await event_bus.emit(event(SupplierInvoiceApproved(supplier_invoice=current, company_id=str(company_id), user_id=user_id)), session=session)
    except Exception as err:
      ctx.log.warning("supplier_invoice.approved emit failed", error=str(err))
    if decisions is None:
      await _tell_registrant(ctx, notice, None)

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


async def personal_attest_cap(session: AsyncSession, company_id: UUID | str, user_id: str, invoice_id: str) -> Decimal | None:
  """The limit an API key's or agent's attest of the invoice is capped by, beyond the key's own ceiling: the person's own
  attest limit, when levels are on and the policy governs the invoice. Asked before a staged approve_supplier_invoice is
  claimed, so an attest over the lower of the two stays pending for a person instead of failing inside the claim. None
  on a failed read: attest_supplier_invoice applies the same cap under the invoice lock and refuses there."""
  try:
    invoice = await _load_invoice(session, company_id, invoice_id)
    policy = await load_attest_policy(session, company_id)
    method = await load_accounting_method(session, company_id)
    limits = await load_attest_limits(session, company_id)
  except DBAPIError:
    return None
  if invoice is None or not invoice_needs_attest(policy, method, invoice) or not attest_levels_on(policy, limits):
    return None
  return attest_limit_of(limits, user_id)


def _normalize_comment(comment: str | None) -> str | None:
  trimmed = js_trim(comment or "")
  return js_slice(trimmed, ATTEST_COMMENT_MAX) if trimmed else None


async def _record_rejection(
  session: AsyncSession, company_id: UUID | str, invoice_id: str, user_id: str, source: AttestSource, comment: str | None, on_behalf_of: str | None
) -> str:
  # Dated when it is written, not at the transaction's start: the mails' links compare it with when they were sent.
  return str(
    (
      await session.execute(
        text("""
          INSERT INTO supplier_invoice_attestations (company_id, supplier_invoice_id, user_id, decision, source, comment, on_behalf_of, decided_at)
          VALUES (CAST(:c AS uuid), CAST(:id AS uuid), CAST(:u AS uuid), 'rejected', :source, :comment, CAST(CAST(:on_behalf_of AS text) AS uuid),
                  clock_timestamp())
          RETURNING id
        """),
        {"c": str(company_id), "id": invoice_id, "u": user_id, "source": source, "comment": comment, "on_behalf_of": on_behalf_of},
      )
    ).scalar_one()
  )


async def _consume_open_links(session: AsyncSession, company_id: UUID | str, invoice_id: str) -> None:
  """A rejection ends the round: the links still out for the invoice stop working."""
  result = await attempt(
    session,
    """UPDATE supplier_invoice_attest_links SET consumed_at = clock_timestamp()
        WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:id AS uuid) AND consumed_at IS NULL""",
    {"c": str(company_id), "id": invoice_id},
  )
  if result.error is not None:
    raise result.error


async def reject_supplier_invoice(
  ctx: OperationContext,
  invoice_id: str,
  *,
  source: AttestSource,
  comment: str | None = None,
  dry_run: bool = False,
  decisions: AttestDecisionBatch | None = None,
) -> OperationOutcome:
  """Reject ("Neka") the attest of an invoice that waits for it, as `ctx.user_id`. Whoever may approve may reject. The
  decision and its comment go to the trail and the round starts over: the approvals given so far no longer count, and
  the links still out for the invoice stop working. The invoice stays registered (or overdue, when its due date has
  passed); nothing about it is paid or booked. `decisions` as in approve_supplier_invoice."""
  session, company_id, user_id = ctx.session, ctx.company_id, str(ctx.user_id)
  invoice = await _load_invoice(session, company_id, invoice_id)
  if invoice is None:
    return OperationOutcome(ok=False, code="SI_NOT_FOUND")
  if not can_approve_supplier_invoice(invoice):
    return OperationOutcome(ok=False, code="ATTEST_NOT_PENDING", details={"current_status": invoice["status"]})
  facts = await _load_facts(session, company_id, invoice)
  ruling = rule_on_rejection(facts.policy, facts.accounting_method, facts.invoice, user_id, facts.active_members)
  if ruling["kind"] == "refused":
    return OperationOutcome(ok=False, code=ruling["code"], details={"reason": ruling["reason"]})
  # Neka is decided like Attestera: without a governing policy, only by someone who keeps the books.
  if gate := decider_refusal(facts.members, user_id, unrestricted=ruling["kind"] == "unrestricted"):
    return _refusal_outcome({"code": "FORBIDDEN", "reason": gate})
  kept = _normalize_comment(comment)
  status = resolve_unsettled_status({**invoice, "approved_at": None}, today_iso_stockholm())
  recorded = ruling["kind"] == "record"
  if dry_run:
    preview = {"supplier_invoice_id": invoice["id"], "status": status, "comment": kept, "restarts_attest_round": recorded}
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  async with _database_owned_write(session, UUID(user_id)):
    attestation_id = await _record_rejection(session, company_id, invoice["id"], user_id, source, kept, ruling.get("on_behalf_of"))
  # The rejection is stored and ends the round. The other attesters' open links close first, so none approves the
  # invoice while the mail is sent; whoever registered it still hears that it will not be paid, and why, when closing
  # them fails.
  try:
    async with _database_owned_write(session, UUID(user_id)):
      await _consume_open_links(session, company_id, invoice["id"])
  finally:
    if recorded:
      await _tell_registrant(ctx, AttestDecisionNotice(invoice_id=invoice["id"], decision="rejected", comment=kept), decisions)
  return OperationOutcome(ok=True, data={"supplier_invoice_id": invoice["id"], "attestation_id": attestation_id, "status": status})


type AttestPerson = dict[str, str | None]
"""{user_id, name, email}."""


async def load_attest_people(session: AsyncSession, user_ids: Iterable[str]) -> dict[str, AttestPerson]:
  """Names and addresses of company people, by user id; someone without a profile has neither."""
  ids = [i for i in dict.fromkeys(user_ids) if i]
  if not ids:
    return {}
  rows = await read_rows(session, "SELECT id, email, full_name FROM profiles WHERE id = ANY(CAST(:ids AS uuid[]))", {"ids": ids})
  found = {str(row["id"]): row for row in rows}
  return {
    i: {"user_id": i, "name": js_trim(found[i]["full_name"] or "") or None, "email": found[i]["email"]}
    if i in found
    else {"user_id": i, "name": None, "email": None}
    for i in ids
  }


def attest_viewer_of(
  policy: Mapping[str, Any],
  accounting_method: str | None,
  invoice: Mapping[str, Any],
  attestations: Sequence[Mapping[str, Any]],
  user_id: str,
  members: AttestMembers,
  *,
  limits: AttestLimits | None = None,
  via_key: bool = False,
  key_ceiling: Decimal | None = None,
) -> dict[str, Any]:
  """What `user_id` may do with the invoice now: `may_approve`, `may_reject`, or the `reason` why not (already_approved,
  not_pending, already_given, not_member, read_only, or the rules' reason), and `acts_for`, the attester they would
  approve for as a substitute, only when there is one. The invoice page and both mail link pages read it, so a page
  never offers a decision the service would refuse."""
  active: Collection[str] | None = members.attesters if policy["enabled"] else None
  if not can_approve_supplier_invoice(invoice):
    return {"may_approve": False, "may_reject": False, "reason": "already_approved" if invoice["approved_at"] else "not_pending"}
  approval = rule_on_approval(policy, accounting_method, invoice, attestations, user_id, active, limits=limits, via_key=via_key, key_ceiling=key_ceiling)
  rejection = rule_on_rejection(policy, accounting_method, invoice, user_id, active)
  approval_gate = decider_refusal(members, user_id, unrestricted=approval["kind"] == "unrestricted")
  rejection_gate = decider_refusal(members, user_id, unrestricted=rejection["kind"] == "unrestricted")
  if approval["kind"] == "refused":
    reason = "already_given" if approval["code"] == "ATTEST_ALREADY_GIVEN" else approval["reason"]
  else:
    reason = approval_gate
  may_approve = approval["kind"] != "refused" and approval_gate is None
  viewer: dict[str, Any] = {"may_approve": may_approve, "may_reject": rejection["kind"] != "refused" and rejection_gate is None, "reason": reason}
  if may_approve and approval.get("on_behalf_of"):
    viewer["acts_for"] = approval["on_behalf_of"]
  return viewer


async def _project_labels(session: AsyncSession, company_id: UUID | str, codes: Sequence[str]) -> dict[str, str]:
  """The names only label the förattest: a failed read shows the codes."""
  try:
    return await load_project_names(session, company_id, codes)
  except DBAPIError:
    return {}


async def get_supplier_invoice_attest_state(ctx: OperationContext, invoice_id: str) -> OperationOutcome:
  """Where the attest of one invoice stands, for the invoice page, the mail's link page and GET
  .../supplier-invoices/:id/attestations: the policy as it applies, who approved, who is left, the latest rejection with
  its comment, the whole trail, and what the caller may do."""
  session, company_id, user_id = ctx.session, ctx.company_id, str(ctx.user_id)
  loaded = await _load_invoice(session, company_id, invoice_id)
  if loaded is None:
    return OperationOutcome(ok=False, code="SI_NOT_FOUND")
  facts = await _load_facts(session, company_id, loaded)
  policy, invoice, trail, limits = facts.policy, facts.invoice, facts.attestations, facts.limits
  progress = facts.progress()
  stand_ins, pre_groups = progress.get("stand_ins", []), progress.get("pre_groups", [])
  viewer = attest_viewer_of(policy, facts.accounting_method, invoice, trail, user_id, facts.members, limits=limits, **_attest_key())
  people = await load_attest_people(
    session,
    [
      viewer.get("acts_for") or "",
      *(i for row in trail for i in (row["user_id"], row["on_behalf_of"] or "")),
      *progress["remaining"],
      *(s["user_id"] for s in stand_ins),
      *(i for group in pre_groups for i in group["eligible"]),
      *progress.get("pre_approved_by", []),
      invoice["approved_by"] or "",
    ],
  )
  project_names = await _project_labels(session, company_id, [g["project"] for g in pre_groups if g["project"] is not None])

  def person(user: str) -> AttestPerson:
    return people.get(user) or {"user_id": user, "name": None, "email": None}

  rejected = latest_rejection(trail)
  attested = bool(invoice["approved_at"])
  remaining = [
    *({**person(i), "limit_sek": attest_limit_of(limits, i), "stands_in_for": None} for i in progress["remaining"]),
    *({**person(s["user_id"]), "limit_sek": attest_limit_of(limits, s["for_user_id"]), "stands_in_for": person(s["for_user_id"])} for s in stand_ins),
  ]
  return OperationOutcome(
    ok=True,
    data={
      "supplier_invoice_id": invoice["id"],
      "policy": {key: policy[key] for key in ("enabled", "mode", "threshold_amount", "preparer_may_attest", "two_step_from_sek")},
      "required": progress["required"],
      "satisfied": attested or progress["satisfied"],
      "blocked": progress["blocked"] and not attested,
      "approved_at": invoice["approved_at"],
      "approved_by": person(invoice["approved_by"]) if invoice["approved_by"] else None,
      "approved": [person(i) for i in progress["approved_by"]],
      "remaining": [] if attested else remaining,
      "amount_sek": progress["amount_sek"],
      "steps": progress["steps"],
      "approvals_needed": 0 if attested else progress["approvals_needed"],
      "needs_covering": not attested and progress["needs_covering"],
      "stage": None if attested else progress.get("stage"),
      "pre_attest": [
        {
          "project": g["project"],
          "project_name": project_names.get(g["project"]) if g["project"] else None,
          "done": g["done"],
          "approved_by": person(g["approved_by"]) if g["approved_by"] else None,
          "attesters": [] if g["done"] else [person(i) for i in g["eligible"]],
        }
        for g in pre_groups
      ],
      "acts_for": person(viewer["acts_for"]) if viewer.get("acts_for") else None,
      "latest_rejection": {"user": person(rejected["user_id"]), "comment": rejected["comment"], "decided_at": rejected["decided_at"]} if rejected else None,
      "attestations": [
        {
          "attestation_id": row["id"],
          "user": person(row["user_id"]),
          "decision": row["decision"],
          "comment": row["comment"],
          "source": row["source"],
          "decided_at": row["decided_at"],
          "step": row["step"],
          "stage": row["stage"],
          "on_behalf_of": person(row["on_behalf_of"]) if row["on_behalf_of"] else None,
        }
        for row in trail
      ],
      "viewer": viewer,
    },
  )


def _project_attesters_of(routes: Sequence[Mapping[str, Any]] | None) -> dict[str, list[str]] | None:
  """The förattest per project as the database keeps it ({code: [ids]}), one entry per project, the attesters
  deduplicated."""
  if routes is None:
    return None
  out: dict[str, list[str]] = {}
  for route in routes:
    code = js_trim(route["project"])
    ids = list(dict.fromkeys([*out.get(code, []), *route["attesters"]]))
    if ids:
      out[code] = ids
  return out


def _same_project_attesters(a: Mapping[str, Sequence[str]], b: Mapping[str, Sequence[str]]) -> bool:
  return a.keys() == b.keys() and all(same_id_set(ids, b[code]) for code, ids in a.items())


async def save_company_attest_policy(
  session: AsyncSession,
  row: Mapping[str, Any],
  *,
  limits: Sequence[Mapping[str, Any]] | None,
  pre_attesters: Sequence[str] | None,
  project_attesters: Mapping[str, Sequence[str]] | None,
) -> None:
  """The function save_company_attest_policy: the policy row, and the attesters' limits. A limit is an attester's:
  whoever is no longer one loses theirs; `limits` given replaces them all. Raises when a statement fails."""
  await session.execute(
    text("""
      INSERT INTO company_attest_policies AS p
        (company_id, enabled, threshold_amount, mode, attesters, preparer_may_attest, two_step_from_sek, updated_by, pre_attesters, project_attesters)
      VALUES (CAST(:company_id AS uuid), :enabled, :threshold_amount, :mode, CAST(:attesters AS uuid[]), :preparer_may_attest, :two_step_from_sek,
              CAST(:updated_by AS uuid), coalesce(CAST(:pre AS uuid[]), '{}'), coalesce(CAST(:projects AS jsonb), '{}'))
      ON CONFLICT (company_id) DO UPDATE SET
        enabled = EXCLUDED.enabled, threshold_amount = EXCLUDED.threshold_amount, mode = EXCLUDED.mode, attesters = EXCLUDED.attesters,
        preparer_may_attest = EXCLUDED.preparer_may_attest, two_step_from_sek = EXCLUDED.two_step_from_sek, updated_by = EXCLUDED.updated_by,
        pre_attesters = coalesce(CAST(:pre AS uuid[]), p.pre_attesters),
        project_attesters = coalesce(CAST(:projects AS jsonb), p.project_attesters)
    """),
    {**row, "pre": pre_attesters, "projects": None if project_attesters is None else to_json(project_attesters)},
  )
  # Who changed the limits, for audit_company_attest_limits when no session names them.
  await session.execute(text("SELECT set_config('gnubok.attest_limit_actor', :actor, true)"), {"actor": row["updated_by"]})
  kept = row["attesters"] if limits is None else [limit["user_id"] for limit in limits if limit["user_id"] in row["attesters"]]
  await session.execute(
    text("""
      DELETE FROM company_attest_limits
       WHERE company_id = CAST(:c AS uuid) AND scope = 'supplier_invoice' AND NOT (user_id = ANY (CAST(:kept AS uuid[])))
    """),
    {"c": row["company_id"], "kept": kept},
  )
  if limits:
    await session.execute(
      text("""
        INSERT INTO company_attest_limits AS l (company_id, user_id, scope, max_amount_sek, updated_by)
        VALUES (CAST(:c AS uuid), CAST(:user_id AS uuid), 'supplier_invoice', :max_amount_sek, CAST(:actor AS uuid))
        ON CONFLICT (company_id, user_id, scope) DO UPDATE SET max_amount_sek = EXCLUDED.max_amount_sek, updated_by = EXCLUDED.updated_by
         WHERE l.max_amount_sek IS DISTINCT FROM EXCLUDED.max_amount_sek
      """),
      [{"c": row["company_id"], "actor": row["updated_by"], **limit} for limit in limits],
    )


_POLICY_FORBIDDEN_SV = "Bara företagets ägare eller en administratör kan ändra attestreglerna."


async def save_attest_policy(ctx: OperationContext, policy_input: Mapping[str, Any], *, dry_run: bool = False, admin_checked: bool = False) -> OperationOutcome:
  """Save the company's attest policy, the attesters' limits and the förattest, in one savepoint. `policy_input` is a
  parsed AttestPolicyInput: `two_step_from_sek`, `limits`, `pre_attesters` and `project_attesters` left out stay as they
  are. Owners and admins only: the TS's RLS policies held a session to that, checked here before the write; a door
  without a session (v1) makes the check itself and says so with `admin_checked`.

  Every attester and förattestant must be a member whose attest can count (one who keeps the books, or a viewer); a
  policy that is on needs at least one attester, and two from a two-step amount. A limit is for an attester. A project
  named for förattest must be one of the company's projects (dimension 6)."""
  session, company_id = ctx.session, ctx.company_id
  attesters = list(dict.fromkeys(policy_input["attesters"]))
  if policy_input["enabled"] and not attesters:
    return OperationOutcome(ok=False, code="ATTEST_POLICY_NO_ATTESTERS")
  pre_attesters = list(dict.fromkeys(policy_input["pre_attesters"])) if policy_input.get("pre_attesters") is not None else None
  project_attesters = _project_attesters_of(policy_input.get("project_attesters"))
  codes = list(project_attesters or {})
  members = (await load_attest_members(session, company_id)).attesters
  project_values = await load_project_values(session, company_id, codes)
  current = await load_attest_policy(session, company_id)

  named = [*attesters, *(pre_attesters or []), *(i for ids in (project_attesters or {}).values() for i in ids)]
  if outsiders := [i for i in dict.fromkeys(named) if i not in members]:
    return OperationOutcome(ok=False, code="ATTEST_POLICY_ATTESTER_NOT_MEMBER", details={"user_ids": outsiders})
  known = {value["code"] for value in project_values}
  if unknown := [code for code in codes if code not in known]:
    return OperationOutcome(ok=False, code="ATTEST_PROJECT_NOT_FOUND", details={"projects": unknown})
  two_step = _ore_or_none(policy_input["two_step_from_sek"]) if "two_step_from_sek" in policy_input else current["two_step_from_sek"]
  if policy_input["enabled"] and two_step is not None and len(attesters) < 2:
    return OperationOutcome(ok=False, code="ATTEST_POLICY_TWO_STEP_NEEDS_TWO")
  # One limit per person, the last one given.
  limits: list[dict[str, Any]] | None = None
  if policy_input.get("limits") is not None:
    by_user = {limit["user_id"]: _ore_or_none(limit["max_amount_sek"]) for limit in policy_input["limits"]}
    limits = [{"user_id": user, "max_amount_sek": amount} for user, amount in by_user.items()]
  if strangers := [limit["user_id"] for limit in limits or [] if limit["user_id"] not in attesters]:
    return OperationOutcome(ok=False, code="ATTEST_LIMIT_NOT_ATTESTER", details={"user_ids": strangers})

  row = {
    "company_id": str(company_id),
    "enabled": policy_input["enabled"],
    "threshold_amount": _ore_or_none(policy_input["threshold_amount"]),
    "mode": policy_input["mode"],
    "attesters": attesters,
    "preparer_may_attest": policy_input["preparer_may_attest"],
    "two_step_from_sek": two_step,
    "updated_by": str(ctx.user_id),
  }
  if dry_run:
    preview = {**row, **({"limits": limits} if limits is not None else {})}
    if pre_attesters is not None:
      preview["pre_attesters"] = pre_attesters
    if project_attesters is not None:
      preview["project_attesters"] = [{"project": code, "attesters": ids} for code, ids in project_attesters.items()]
    return OperationOutcome(ok=True, dry_run=True, preview=pg_value(preview))
  if not admin_checked and not await is_company_admin(session, UUID(str(company_id))):
    return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=_POLICY_FORBIDDEN_SV)
  changes_pre = pre_attesters is not None and not same_id_set(pre_attesters, current.get("pre_attesters", []))
  changes_projects = project_attesters is not None and not _same_project_attesters(project_attesters, current.get("project_attesters", {}))
  try:
    async with session.begin_nested():
      await save_company_attest_policy(
        session,
        row,
        limits=limits,
        pre_attesters=pre_attesters if changes_pre else None,
        project_attesters=project_attesters if changes_projects else None,
      )
  except DBAPIError as error:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=error)
  return OperationOutcome(ok=True, data=await load_attest_policy(session, company_id))


def _ore_or_none(amount: Decimal | None) -> Decimal | None:
  return None if amount is None else round_ore(amount)


_SUBSTITUTE_ADD_FORBIDDEN_SV = "Du kan bara välja ersättare för dig själv. Ägare och administratörer väljer för andra."
_SUBSTITUTE_REMOVE_FORBIDDEN_SV = "Du kan bara ta bort dina egna ersättare. Ägare och administratörer tar bort andras."


async def _name_substitute_actor(session: AsyncSession, actor_id: str) -> None:
  """Who changed the substitutes, for audit_company_attest_substitutes when no session names them."""
  await session.execute(text("SELECT set_config('gnubok.attest_substitute_actor', :actor, true)"), {"actor": actor_id})


async def add_attest_substitute(ctx: OperationContext, substitute: Mapping[str, Any], *, is_admin: bool, dry_run: bool = False) -> OperationOutcome:
  """Name a substitute (a parsed AttestSubstituteInput): while the period runs, `substitute_user_id` attests wherever
  `user_id` may, as them. An owner or admin names one for anyone; anyone else only their own. Both must be members whose
  attest can count."""
  session, company_id, user_id = ctx.session, ctx.company_id, str(ctx.user_id)
  if not is_admin and substitute["user_id"] != user_id:
    return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=_SUBSTITUTE_ADD_FORBIDDEN_SV)
  if substitute["ends_on"] < today_iso_stockholm():
    return OperationOutcome(ok=False, code="VALIDATION_ERROR", message_sv="Perioden har redan tagit slut.", details={"field": "ends_on"})
  members = (await load_attest_members(session, company_id)).attesters
  if outsiders := [i for i in (substitute["user_id"], substitute["substitute_user_id"]) if i not in members]:
    return OperationOutcome(ok=False, code="ATTEST_SUBSTITUTE_NOT_MEMBER", details={"user_ids": outsiders})
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"company_id": str(company_id), **substitute})
  await _name_substitute_actor(session, user_id)
  result = await attempt(
    session,
    """INSERT INTO company_attest_substitutes (company_id, user_id, substitute_user_id, starts_on, ends_on, created_by)
       VALUES (CAST(:c AS uuid), CAST(:u AS uuid), CAST(:s AS uuid), CAST(CAST(:from AS text) AS date), CAST(CAST(:to AS text) AS date), CAST(:by AS uuid))
       RETURNING id""",
    {
      "c": str(company_id),
      "u": substitute["user_id"],
      "s": substitute["substitute_user_id"],
      "from": substitute["starts_on"],
      "to": substitute["ends_on"],
      "by": user_id,
    },
  )
  code = sqlstate(result.error)
  # The substitutes key on the policy row: a company that never saved attest rules has nobody to stand in for.
  if code == "23503":
    return OperationOutcome(ok=False, code="ATTEST_SUBSTITUTE_NO_POLICY")
  # The table's own checks (someone else, a period of at most a year); the doors' schema says the same first.
  if code == "23514":
    return OperationOutcome(ok=False, code="VALIDATION_ERROR", message_sv="Välj någon annan som ersättare, för en period på högst ett år.")
  if result.error is not None:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=result.error)
  return OperationOutcome(ok=True, data={"id": str(result.rows[0]["id"]), **substitute})


async def remove_attest_substitute(ctx: OperationContext, substitute_id: str, *, is_admin: bool, dry_run: bool = False) -> OperationOutcome:
  """Remove a substitute, ending it at once. An owner or admin removes any; the attester who is away removes their
  own."""
  session, params = ctx.session, {"c": str(ctx.company_id), "id": substitute_id}
  existing = await attempt(session, "SELECT id, user_id FROM company_attest_substitutes WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)", params)
  if existing.error is not None:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=existing.error)
  if existing.first is None:
    return OperationOutcome(ok=False, code="ATTEST_SUBSTITUTE_NOT_FOUND")
  if not is_admin and str(existing.first["user_id"]) != str(ctx.user_id):
    return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=_SUBSTITUTE_REMOVE_FORBIDDEN_SV)
  if dry_run:
    return OperationOutcome(ok=True, dry_run=True, preview={"id": substitute_id, "removed": True})
  await _name_substitute_actor(session, str(ctx.user_id))
  removed = await attempt(session, "DELETE FROM company_attest_substitutes WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid) RETURNING id", params)
  if removed.error is not None:
    return OperationOutcome(ok=False, code="INTERNAL_ERROR", error=removed.error)
  if not removed.rows:
    return OperationOutcome(ok=False, code="ATTEST_SUBSTITUTE_NOT_FOUND")
  return OperationOutcome(ok=True, data={"id": substitute_id, "removed": True})
