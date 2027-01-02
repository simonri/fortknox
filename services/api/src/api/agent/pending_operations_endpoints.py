# ruff: noqa: A002 (the `id` path parameter keeps Accounted's [id])
"""Godkännanden, what the assistant and the system propose and a person decides (ports of src/app/api/pending-operations/**;
the expire cron is in api.agent.jobs):

GET  /pending-operations              one tab of the queue, with the count of every tab
GET  /pending-operations/statuses     where up to 100 proposals stand (Fortknox's own; the page read the table itself)
POST /pending-operations/{id}/commit  approve one
POST /pending-operations/{id}/reject  reject one, with why
POST /pending-operations/bulk-commit  approve up to 100, one after another
POST /pending-operations/bulk-reject  reject up to 100
"""

from collections import Counter
from collections.abc import Mapping
from typing import Annotated, Any, Final, Literal

from fastapi import Request
from sqlalchemy.exc import DBAPIError
from starlette.responses import JSONResponse, Response

from api.agent import repository, service
from api.agent.pending.approval_refusal import commit_refusal_answer, person_refusal_text, strip_agent_wording
from api.agent.pending.bulk_commit_budget import StartBudget
from api.agent.pending.commit_order import oldest_staged_first
from api.agent.pending.period_lock import with_period_locks
from api.agent.pending.record_app_approval import record_app_approval
from api.agent.pending.resolve_handled import resolve_handled_proposals
from api.agent.pending.shared_acknowledgment import shared_acknowledgment_group
from api.agent.pending_operation_limits import PersonRejectionCategory
from api.agent.router import router
from api.bookkeeping.service import ACCOUNTS_NOT_IN_CHART, AccountsNotInChartError, bookkeeping_error_response
from api.common.api_schemas.periods import PendingOperationsBulkRejectSchema, PendingOperationsBulkSchema, PendingOperationsQuerySchema
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.invariants.uuid import is_uuid
from api.common.js_json import json_parse, to_js_value
from api.common.route_context import RouteContext, with_route_context
from api.common.structured_errors import has_error_entry
from api.common.validate import ValidationFailed, validate_body, validate_json, validate_query
from api.common.zod import OMIT, ZodModel, ZString, js_trim, max_len, min_len, safe_parse, uuid
from api.supplier_invoices.attest_decision_notify import AttestDecisionBatch

_TABS: Final = ("pending", "committed", "rejected")

# The duplicate refusals a single approval answers in the app instead of losing the proposal.
_DUPLICATE_REVIEW_CODES: Final = frozenset({"TRANSACTION_BOOK_POSSIBLE_DUPLICATE", "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH"})

# The stored statuses are English and must not reach the per-item sentences.
_STATUS_LABELS_SV: Final = {
  "committing": "godkänns just nu",
  "committed": "godkänd",
  "rejected": "avvisad",
  "expired": "utgången",
  "failed_partial": "delvis genomförd",
  "unknown": "utfall oklart",
}


class CommitBody(ZodModel):
  """What an approval may add, each the person's answer to a first approval that was refused with the proposal kept: the
  possible duplicate they looked at and book over, or the booking-time warnings they read and confirmed."""

  expected_duplicate_journal_entry_id: Annotated[ZString, uuid()] = OMIT
  acknowledged_warnings: Annotated[list[Annotated[ZString, min_len(1), max_len(100)]], max_len(20)] = OMIT


class RejectBody(ZodModel):
  # A person's verdict, or 'superseded' when the assistant withdraws a proposal because the person asked for a new answer. The
  # other system categories are written by the system itself, never by a client.
  rejection_category: PersonRejectionCategory | Literal["superseded"]
  rejection_reason: Annotated[ZString, max_len(2000)] = OMIT


def _not_found() -> JSONResponse:
  return JSONResponse({"error": "Pending operation not found"}, status_code=404)


def _statuses_for(tab: str) -> list[str]:
  """An operation that failed after posting an irreversible voucher, or whose outcome is unclear, shows inside the Avvisade
  tab: it is resolved with a failure and must stay visible, and a tab for a rare state would bury it."""
  return ["rejected", "failed_partial", "unknown"] if tab == "rejected" else [tab]


@router.get("/pending-operations", summary="The proposals waiting for a decision, and the decided ones", response_model=None)
@with_route_context("pending_operation.list")
async def list_pending_operations(request: Request, ctx: RouteContext) -> Response:
  try:
    query = validate_query(request.query_params, PendingOperationsQuerySchema, log=ctx.log, operation="pending_operation.list")
  except ValidationFailed as failed:
    return failed.response
  tab = query.status

  async def read_page() -> list[dict[str, Any]]:
    # A decided tab is ordered by when the operation was resolved: an expired one is at least 30 days old, so by created_at a
    # fresh expiry would be buried below a month of newer rejections.
    return await repository.list_pending_operations(
      ctx.session,
      ctx.company_id,
      _statuses_for(tab),
      by_resolution=tab != "pending",
      ascending=query.order == "asc",
      limit=query.limit,
      offset=query.offset,
    )

  try:
    async with ctx.session.begin_nested():
      rows = await read_page()
      # The queue never shows a proposal whose bank row is already booked another way: those on this page are closed first,
      # and the page is read again without them.
      if tab == "pending" and await resolve_handled_proposals(ctx.session, ctx.company_id, rows):
        rows = await read_page()
      stored = await repository.count_pending_operations(ctx.session, ctx.company_id)
  except DBAPIError as err:
    ctx.log.error("pending operations could not be read", error=str(err.orig))  # noqa: TRY400
    return JSONResponse({"error": get_error_message(err)}, status_code=500)

  counts = {name: sum(stored.get(status, 0) for status in _statuses_for(name)) for name in (tab, *(t for t in _TABS if t != tab))}
  # A waiting proposal whose posting date is locked now says so before the click.
  listed = await with_period_locks(ctx.session, ctx.company_id, rows) if tab == "pending" else rows
  return JSONResponse({"data": to_js_value(listed), "count": counts[tab], "counts": counts})


class StatusesQuery(ZodModel):
  ids: Annotated[ZString, min_len(1)]


@router.get("/pending-operations/statuses", summary="Where several proposals stand", response_model=None)
@with_route_context("pending_operation.statuses")
async def pending_operation_statuses(request: Request, ctx: RouteContext) -> Response:
  """The stored status of each proposal the company has among `ids` (comma separated), for a bulk approval whose answer never
  arrived (bulk-commit-run.ts). A browser query in Accounted; an id that is missing from the answer is unconfirmed."""
  try:
    query = validate_query(request.query_params, StatusesQuery, log=ctx.log, operation="pending_operation.statuses")
    ids = validate_json({"ids": query.ids.split(",")}, PendingOperationsBulkSchema, log=ctx.log, operation="pending_operation.statuses").ids
  except ValidationFailed as failed:
    return failed.response
  return JSONResponse({"data": await repository.pending_operation_statuses(ctx.session, ctx.company_id, ids)})


@router.post("/pending-operations/{id}/commit", summary="Approve a proposal", response_model=None)
@with_route_context("pending_operation.commit", require_write=True)
async def commit_pending_operation(request: Request, ctx: RouteContext, id: str) -> Response:
  # The plain approval sends no body at all.
  raw = await request.body()
  try:
    parsed = json_parse(raw) if raw.strip() else {}
  except (ValueError, RecursionError):
    return error_response_from_code("VALIDATION_ERROR", ctx.log)
  validated = safe_parse(CommitBody, parsed)
  if not validated.success:
    return error_response_from_code("VALIDATION_ERROR", ctx.log)
  body: CommitBody = validated.data

  operation = await repository.pending_operation(ctx.session, ctx.company_id, id) if is_uuid(id) else None
  if operation is None:
    return _not_found()

  email = ctx.user.email
  expected = body.expected_duplicate_journal_entry_id
  try:
    async with ctx.session.begin_nested():
      result = await service.commit_pending_operation(
        ctx.session,
        ctx.user.id,
        ctx.company_id,
        operation,
        commit_method="user_accept",
        actor={"type": "user", **({"label": email} if email else {})},
        user_email=email,
        # A refusal the person can fix around the proposal, and a possible duplicate, are theirs to decide here: the proposal
        # waits instead of being consumed.
        keep_fixable_refusals=True,
        duplicate_review={"expected_journal_entry_id": expected} if expected else {},
        acknowledged_warnings=body.acknowledged_warnings or None,
      )
  except Exception as err:
    typed: Response | None = bookkeeping_error_response(err)
    if typed is None:
      raise
    return typed
  await record_app_approval(
    ctx.session, company_id=ctx.company_id, user_id=ctx.user.id, operation=operation, commit_method="user_accept", outcome=result["status"]
  )
  if result["status"] == "committed":
    return JSONResponse({"data": to_js_value(result.get("data"))})
  return _commit_refusal(ctx, id, result)


def _commit_refusal(ctx: RouteContext, id: str, result: Mapping[str, Any]) -> Response:
  """The refusal as a person reads it, with what a client needs to act on it: the code and the executor's details, and
  whether the proposal still waits or was closed by this refusal (operation_status)."""
  code, operation_status, error = result.get("code"), result.get("operation_status"), result.get("error")
  # Lost the pending -> committing claim: already approved (a second click, another tab) or rejected, or another approval is
  # running it. Nothing ran here.
  if result.get("http_status") == 409 and operation_status is None:
    return error_response_from_code("PENDING_OPERATION_NOT_PENDING", ctx.log)
  # A possible duplicate on a proposal that still waits: the candidate, which the page answers in the duplicate dialog.
  if code in _DUPLICATE_REVIEW_CODES and operation_status == "pending":
    candidate = (result.get("data") or {}).get("candidate")
    return error_response_from_code(code, ctx.log, **({"details": {"candidate": to_js_value(candidate)}} if candidate else {}))
  # Recoverable: the client offers to activate the accounts and approves the still-pending proposal again.
  if code == ACCOUNTS_NOT_IN_CHART and result.get("account_numbers"):
    structured: Response = bookkeeping_error_response(AccountsNotInChartError(result["account_numbers"]))
    return structured
  status = result.get("http_status") or 500
  ctx.log.warning("pending operation commit failed", operationId=id, rawError=error, status=status)
  # The executor's sentences mix Swedish for a person with wording for an agent and raw English. The agent wording is stripped,
  # Swedish passes through, and anything else falls to the registry's sentence for the code or the sentence for the status.
  authored = person_refusal_text(error)
  waiting = {"operation_status": operation_status} if operation_status else {}
  if code and has_error_entry(code):
    answer = commit_refusal_answer(result)
    if authored:
      answer = {"message_sv": authored, **answer}
    return error_response_from_code(code, ctx.log, status=status, reason=error, details=to_js_value({**(result.get("data") or {}), **waiting}), **answer)
  message = authored or get_error_message(strip_agent_wording(error) or None, status_code=status)
  return JSONResponse({"error": message, **waiting}, status_code=status)


def _already_resolved(status: str) -> str:
  """Nothing is approved automatically, so an operation that is not pending was resolved explicitly: almost always the user
  pressed Godkänn in parallel, or another client already rejected it. Spelled out so an agent does not read the 409 as "the
  system committed it behind my back"."""
  match status:
    case "rejected":
      return "Operation already rejected."
    case "expired":
      return "Operation already expired and can no longer be rejected."
    case "failed_partial":
      return (
        "Operation already resolved as failed_partial: it failed after posting an irreversible voucher. It can no longer be rejected; "
        + "see result_data.posted_ids for what was posted and correct it with a storno if needed."
      )
    case "unknown":
      return (
        "Operation already resolved as unknown: an approval was interrupted and its outcome is unclear, so it may or may not have posted. "
        + "It was not replayed and can no longer be rejected. Check the ledger and the records it names before acting or staging it again."
      )
    case _:
      return (
        f"Operation already {status}: it was approved explicitly (most likely via the Att göra / pending UI in parallel), not "
        + "auto-committed. It can no longer be rejected; reverse or correct the resulting verifikat instead."
      )


async def _reject(ctx: RouteContext, ids: list[str], category: str, reason: str | None) -> dict[str, Any]:
  return await service.reject_pending_operations(
    ctx.session,
    {
      "companyId": ctx.company_id,
      "ids": ids,
      "category": category,
      "reason": js_trim(reason or "") or None,
      "actor": {"userId": ctx.user.id, "type": "user"},
      "channel": "app",
    },
  )


@router.post("/pending-operations/{id}/reject", summary="Reject a proposal", response_model=None)
@with_route_context("pending_operation.reject", require_write=True)
async def reject_pending_operation(request: Request, ctx: RouteContext, id: str) -> Response:
  """The body names why, so a person's "no" is never an unexplained one."""
  try:
    body = await validate_body(request, RejectBody, log=ctx.log, operation="pending_operation.reject")
  except ValidationFailed as failed:
    return failed.response
  result = await _reject(ctx, [id], body.rejection_category, body.rejection_reason)
  if not result["ok"]:
    # 22P02: a malformed id in the path names no operation.
    if result["stage"] == "fetch" and result["error"]["code"] == "22P02":
      return _not_found()
    ctx.log.error(f"pending operation reject failed at {result['stage']}", error=result["error"]["message"])
    return JSONResponse({"error": "Åtgärden kunde inte avvisas. Försök igen."}, status_code=500)

  outcome = result["outcomes"][0]
  match outcome["outcome"]:
    case "not_found":
      return _not_found()
    case "not_pending":
      return JSONResponse({"error": _already_resolved(outcome["status"]), "status": outcome["status"]}, status_code=409)
    case "lost_race":
      return JSONResponse(
        {"error": "Åtgärden hann behandlas av någon annan och kunde inte avvisas. Ladda om sidan och kontrollera resultatet."}, status_code=409
      )
    case _:
      return JSONResponse({"data": {"id": id, "status": "rejected"}})


def _already_handled(status: str) -> str:
  return f"Redan hanterad ({_STATUS_LABELS_SV.get(status, status)})"


def _summary(results: list[dict[str, str]], statuses: tuple[str, ...]) -> dict[str, int]:
  counts = Counter(result["status"] for result in results)
  return {"total": len(results), **{status: counts[status] for status in statuses}}


@router.post("/pending-operations/bulk-commit", summary="Approve several proposals", response_model=None)
@with_route_context("pending_operation.bulk_commit", require_write=True)
async def bulk_commit_pending_operations(request: Request, ctx: RouteContext) -> Response:
  """Oldest staged first, one after another. High risk is skipped, unless the operation belongs to a group of routine ones the
  person acknowledged; the group is derived from the stored operation, so naming one never reaches beyond it."""
  try:
    body = await validate_body(request, PendingOperationsBulkSchema, log=ctx.log, operation="pending_operation.bulk_commit")
  except ValidationFailed as failed:
    return failed.response
  try:
    async with ctx.session.begin_nested():
      operations = await repository.pending_operations_by_id(ctx.session, ctx.company_id, body.ids)
  except DBAPIError as err:
    ctx.log.error("failed to fetch pending operations for bulk commit", error=str(err.orig))  # noqa: TRY400
    return JSONResponse({"error": "Åtgärderna kunde inte hämtas. Försök igen."}, status_code=500)

  budget = StartBudget()
  # Staged attests approved together reach their registrant as one mail, also when an approval raises.
  attest_decisions = AttestDecisionBatch()
  results: list[dict[str, str]] = []
  try:
    for id_ in oldest_staged_first(body.ids, operations):
      results.append({"id": id_, **await _commit_in_bulk(ctx, operations.get(id_), set(body.acknowledged_groups or []), budget, attest_decisions)})
  finally:
    await attest_decisions.flush(ctx.session)
  return JSONResponse({"data": {"results": results, "summary": _summary(results, ("committed", "failed", "skipped", "rejected", "not_started"))}})


async def _commit_in_bulk(
  ctx: RouteContext, operation: dict[str, Any] | None, acknowledged: set[str], budget: StartBudget, attest_decisions: AttestDecisionBatch
) -> dict[str, str]:
  if operation is None:
    return {"status": "failed", "error": "Åtgärden kunde inte hittas."}
  if operation["status"] != "pending":
    return {"status": "skipped", "error": _already_handled(operation["status"])}
  group = shared_acknowledgment_group(operation)
  if operation["risk_level"] == "high" and group not in acknowledged:
    return {"status": "skipped", "error": "Hög risk: kräver individuellt godkännande"}
  # Past the budget nothing more is claimed: the page sends these again in its next request.
  if not budget.try_start():
    return {"status": "not_started"}

  email = ctx.user.email
  # An approval that raises ends the request, but leaves the ones before it approved.
  async with ctx.session.begin_nested():
    result = await service.commit_pending_operation(
      ctx.session,
      ctx.user.id,
      ctx.company_id,
      operation,
      commit_method="bulk_accept",
      actor={"type": "user", **({"label": email} if email else {})},
      user_email=email,
      attest_decisions=attest_decisions,
    )
  await record_app_approval(
    ctx.session,
    company_id=ctx.company_id,
    user_id=ctx.user.id,
    operation=operation,
    commit_method="bulk_accept",
    outcome=result["status"],
    shared_acknowledgment=group,
  )
  if result["status"] == "committed":
    return {"status": "committed"}
  ctx.log.warning("bulk commit item failed", operationId=operation["id"], rawError=result.get("error"), status=result.get("http_status"))
  message = str(get_error_message(result.get("error"), status_code=result.get("http_status") or 500))
  return {"status": "rejected" if result["status"] == "rejected" and result.get("auto_rejected") else "failed", "error": message}


@router.post("/pending-operations/bulk-reject", summary="Reject several proposals", response_model=None)
@with_route_context("pending_operation.bulk_reject", require_write=True)
async def bulk_reject_pending_operations(request: Request, ctx: RouteContext) -> Response:
  """One category and reason for all. Nothing is skipped for its risk: rejecting posts nothing to the ledger."""
  try:
    body = await validate_body(request, PendingOperationsBulkRejectSchema, log=ctx.log, operation="pending_operation.bulk_reject")
  except ValidationFailed as failed:
    return failed.response
  result = await _reject(ctx, body.ids, body.rejection_category, body.rejection_reason)
  if not result["ok"]:
    ctx.log.error(f"bulk reject {result['stage']} failed", error=result["error"]["message"])
    fetch = result["stage"] == "fetch"
    message = "Åtgärderna kunde inte hämtas. Försök igen." if fetch else "Operationerna kunde inte avvisas. Försök igen."
    return JSONResponse({"error": message}, status_code=500)

  def item(outcome: dict[str, str]) -> dict[str, str]:
    match outcome["outcome"]:
      case "rejected":
        return {"id": outcome["id"], "status": "rejected"}
      case "not_found":
        return {"id": outcome["id"], "status": "failed", "error": "Åtgärden kunde inte hittas."}
      case "not_pending":
        return {"id": outcome["id"], "status": "skipped", "error": _already_handled(outcome["status"])}
      case _:
        return {"id": outcome["id"], "status": "skipped", "error": "Hanterades i en annan session."}

  results = [item(outcome) for outcome in result["outcomes"]]
  return JSONResponse({"data": {"results": results, "summary": _summary(results, ("rejected", "skipped", "failed"))}})
