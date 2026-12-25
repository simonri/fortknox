"""The door of the batched attest link's routes under /attest/lista/{token}: port of
src/lib/supplier-invoices/attest-batch-route.ts (ported early by purchasing.api.07).

The link in the batched attest mail (attest_batches.py) is the authentication, with the single link's gates
(attest_link_route.run_token_door). Every decision runs the SAME attest service as the dashboard, invoice by invoice, as
the attester the link was minted for: limits, four eyes and two attesters from an amount hold exactly as in the app.

What the link may still decide is per invoice: one listed in it, still waiting on this attester, and not rejected by
anyone since the mail went out (a rejection ends the round, as it spends every single-invoice link). Once nothing listed
is left to decide, the link is consumed.
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.bookkeeping.rows import pg_row
from api.common.dates import today_iso_stockholm
from api.common.token_rate_limit import create_token_rate_limiter
from api.supplier_invoices.attest_batches import AttestBatchRow, consume_attest_batch, resolve_attest_batch
from api.supplier_invoices.attest_decision_notify import AttestDecisionBatch
from api.supplier_invoices.attest_link_route import AttestTokenContext, load_company_name, run_token_door
from api.supplier_invoices.attest_policy import attest_progress, current_round, latest_rejection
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
from api.supplier_invoices.attest_service import approve_supplier_invoice, attest_viewer_of, load_attest_members, load_attest_people, reject_supplier_invoice
from api.supplier_invoices.lifecycle import is_overdue_payable

# 120 requests per token per 10 minutes: the page, a document per invoice, the answer and a few reloads. Process-local.
limiter = create_token_rate_limiter(max=120, window_ms=10 * 60_000)


async def with_attest_batch_token(session: AsyncSession, token: str, operation: str, handler: Callable[[AttestTokenContext], Awaitable[Response]]) -> Response:
  """A route of the batched mail's link."""
  return await run_token_door(
    session, token, handler, operation=operation, surface="attest-batch", noun="attest batch", budget=limiter, resolve=resolve_attest_batch
  )


def _mailed_at(batch: AttestBatchRow) -> str:
  """When the mail went out: a link tried again keeps its created_at, so the time it was handed to the provider is what
  "rejected since the mail" is measured from."""
  return batch["mail_sent_at"] or batch["created_at"]


_VIEW_COLUMNS = ("supplier_name", "supplier_invoice_number", "arrival_number", "invoice_date", "due_date", "total", "currency")


async def describe_attest_batch(session: AsyncSession, batch: AttestBatchRow, *, today: str | None = None) -> dict[str, Any]:
  """What the page under /attest/lista/<token> shows: every listed invoice, in the mail's order (soonest due first), and
  what this attester may do with it. An invoice's `state`: open (the attester may decide now), approved (they approved it
  in this round; it may wait on someone else), attested (the attest is complete), rejected (they rejected it through the
  mail's round), closed (not theirs to decide through this link: someone rejected it after the mail went out, it left
  attest, or the rules do not let them)."""
  company_id, attester, ids = batch["company_id"], batch["attester_user_id"], batch["invoice_ids"]
  policy = await load_attest_policy(session, company_id)
  projects = await load_invoice_projects(session, company_id, policy, ids)
  limits = await load_attest_limits(session, company_id)
  members = await load_attest_members(session, company_id)
  accounting_method = await load_accounting_method(session, company_id)
  company_name = await load_company_name(session, company_id)
  rows = await read_rows(
    session,
    """SELECT si.id, si.user_id, si.status, si.approved_at, si.is_credit_note, si.currency, si.total, si.total_sek, si.exchange_rate,
              si.supplier_invoice_number, si.arrival_number, si.invoice_date, si.due_date, si.remaining_amount, si.document_id, s.name AS supplier_name
         FROM supplier_invoices si LEFT JOIN suppliers s ON s.id = si.supplier_id
        WHERE si.company_id = CAST(:c AS uuid) AND si.id = ANY(CAST(:ids AS uuid[]))""",
    {"c": company_id, "ids": ids},
  )
  trails = await load_attest_trails(session, company_id, ids)
  invoices = {str(row["id"]): row for row in rows}
  people = await load_attest_people(
    session,
    [
      attester,
      *(str(row["user_id"]) for row in rows),
      *(s["user_id"] for s in policy.get("substitutes", []) if s["substitute_user_id"] == attester),
    ],
  )

  def name_of(user_id: str) -> str | None:
    person = people.get(user_id)
    if person is None:
      return None
    return person["name"] if person["name"] is not None else person["email"]

  day = today or today_iso_stockholm()
  views: list[dict[str, Any]] = []
  for invoice_id in ids:
    if (row := invoices.get(invoice_id)) is None:
      continue
    facts, trail = with_projects({**invoice_facts(row), "status": row["status"]}, projects), trails.get(invoice_id, [])
    viewer = attest_viewer_of(policy, accounting_method, facts, trail, attester, members, limits=limits)
    progress = attest_progress(policy, accounting_method, facts, trail, members.attesters if policy["enabled"] else None, limits)
    rejection = latest_rejection(trail)
    if row["approved_at"]:
      state = "attested"
    elif rejection is not None and rejection["decided_at"] > _mailed_at(batch):
      state = "rejected" if rejection["user_id"] == attester else "closed"
    elif any(answer["decision"] == "approved" and answer["user_id"] == attester for answer in current_round(trail)):
      state = "approved"
    else:
      state = "open" if viewer["may_approve"] or viewer["may_reject"] else "closed"
    shown = pg_row(row)
    views.append(
      {
        "id": invoice_id,
        **{key: shown[key] for key in _VIEW_COLUMNS},
        "has_document": row["document_id"] is not None,
        "overdue": is_overdue_payable(row, day),
        "registered_by": name_of(shown["user_id"]),
        "state": state,
        "may_approve": state == "open" and viewer["may_approve"],
        "may_reject": state == "open" and viewer["may_reject"],
        "reason": viewer["reason"] if state in ("open", "closed") else None,
        "stage": None if row["approved_at"] else progress.get("stage"),
        "acts_for_name": name_of(viewer["acts_for"]) if state == "open" and viewer.get("acts_for") else None,
      }
    )
  return {
    "company_name": company_name,
    "attester_name": name_of(attester),
    "kind": batch["kind"],
    "expires_at": batch["expires_at"],
    "invoices": views,
  }


async def _rejected_since(session: AsyncSession, company_id: str, invoice_id: str, since: str) -> bool:
  """Someone rejected the invoice after `since`: the round the mail asked about has ended."""
  rows = await read_rows(
    session,
    """SELECT 1 FROM supplier_invoice_attestations
        WHERE company_id = CAST(:c AS uuid) AND supplier_invoice_id = CAST(:id AS uuid) AND decision = 'rejected'
          AND decided_at > CAST(CAST(:since AS text) AS timestamptz) LIMIT 1""",
    {"c": company_id, "id": invoice_id, "since": since},
  )
  return bool(rows)


async def _decide(ctx: AttestTokenContext, decision: dict[str, Any], answers: AttestDecisionBatch) -> dict[str, Any]:
  batch, invoice_id = ctx.row, decision["invoice_id"]
  refused: dict[str, Any] = {"invoice_id": invoice_id, "ok": False}
  if await _rejected_since(ctx.session, batch["company_id"], invoice_id, _mailed_at(batch)):
    return {**refused, "code": "ATTEST_NOT_PENDING"}
  if decision["decision"] == "approve":
    outcome = await approve_supplier_invoice(ctx.op, invoice_id, source="email_link", decisions=answers)
    if not outcome.ok:
      return {**refused, "code": outcome.code}
    attested = outcome.data["approved"] or bool(outcome.data["invoice"]["approved_at"])
    return {"invoice_id": invoice_id, "ok": True, "decision": "approved", "attested": attested}
  outcome = await reject_supplier_invoice(ctx.op, invoice_id, comment=decision.get("comment"), source="email_link", decisions=answers)
  if not outcome.ok:
    return {**refused, "code": outcome.code}
  return {"invoice_id": invoice_id, "ok": True, "decision": "rejected"}


async def decide_attest_batch(ctx: AttestTokenContext, decisions: Sequence[dict[str, Any]]) -> dict[str, Any]:
  """Record the attester's answers, invoice by invoice, through the attest service as their own decisions from the mail
  ('email_link'). One failing invoice never stops the others: each gets its result. Right before each decision the link
  checks again that nobody rejected the invoice since the mail went out, since an approval after a rejection would start
  a new round. The registrant gets ONE mail for the whole answer, flushed in a finally so no stored answer goes untold.
  When nothing listed is left to decide, the link is consumed."""
  batch = ctx.row
  before = await describe_attest_batch(ctx.session, batch)
  still_open = {view["id"] for view in before["invoices"] if view["state"] == "open"}
  answers = AttestDecisionBatch()
  results: list[dict[str, Any]] = []
  try:
    for decision in _first_of_each(decisions):
      invoice_id = decision["invoice_id"]
      if invoice_id not in batch["invoice_ids"]:
        results.append({"invoice_id": invoice_id, "ok": False, "code": "NOT_FOUND"})
      elif invoice_id not in still_open:
        results.append({"invoice_id": invoice_id, "ok": False, "code": "ATTEST_NOT_PENDING"})
      else:
        try:
          results.append(await _decide(ctx, decision, answers))
        except Exception as error:
          ctx.log.exception("attest batch decision failed", error=str(error), invoiceId=invoice_id)
          results.append({"invoice_id": invoice_id, "ok": False, "code": "INTERNAL_ERROR"})
  finally:
    # The decisions are stored: one mail per company and attester for all of them, even when one raised.
    await answers.flush(ctx.session)
  page = await describe_attest_batch(ctx.session, batch)
  if not any(view["state"] == "open" for view in page["invoices"]):
    await consume_attest_batch(ctx.session, batch["id"])
  return {"results": results, "page": page}


def _first_of_each(decisions: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
  """One decision per invoice, the first given."""
  first: dict[str, dict[str, Any]] = {}
  for decision in decisions:
    first.setdefault(decision["invoice_id"], decision)
  return list(first.values())
