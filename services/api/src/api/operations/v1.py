"""The v1 REST door of an operation (port of src/lib/operations/v1.ts). `v1_operation_handler(op)` registers the endpoint and answers its
handler behind withApiV1, whose job the scope, idempotency, rate limits, test-mode keys and company membership are; `answer_v1_operation`
is the handler.

- `?dry_run=true` answers the preview and, for a write, the `preview_token` that pins it: a commit (or a staging) that sends the token back
  in the Preview-Token header recomputes the dry run first and answers 409 PREVIEW_STALE, writing nothing, when it no longer matches.
- `?stage=true` on a write that stages over MCP stages a pending operation exactly as the tool would and answers 202 with it. A `reason` in
  the body is the stager's note to the approver and never reaches the operation.
- A write whose staged type only a person may approve in the app is never committed from a key: 400 STAGE_REQUIRED, before it runs.
- A key with an unattended ceiling has every write priced on its dry run, as the same write staged is priced at approval: above it, the
  write and its dry run answer 403 UNATTENDED_COMMIT_LIMIT_EXCEEDED.
"""

from collections.abc import Mapping
from typing import Any, Protocol
from uuid import UUID

import structlog
from fastapi import Response
from pydantic import RootModel, create_model
from starlette.requests import Request

from api.agent.pending.unattended_limit import exceeds_unattended_limit, unattended_ceiling
from api.agent.pending.view import to_pending_operation_view
from api.agent.preview_token import operation_preview_token, preview_stale_failure
from api.agent.risk_tiers import requires_web_approval
from api.bookkeeping.actor_context import CommitActor
from api.bookkeeping.booking_review_operation_gate import operation_booking_review
from api.bookkeeping.booking_review_rules import load_active_booking_review_rules
from api.common.js_json import json_parse
from api.common.logger import Logger
from api.common.zod import ZodModel, js_trim, safe_parse, zod_output
from api.companies.modules.resolve import module_for_operation_id
from api.logging import Logger as StructLogger
from api.operations.stage import plan_staged_operation, split_staged_agent_reason, stage_operation
from api.operations.types import Fields, Operation, OperationContext, OperationOutcome, OperationStage
from api.public_v1 import service as public_v1

_log: StructLogger = structlog.get_logger("operations/v1")


class V1OperationContext(public_v1.V1RouteContext, Protocol):
  """The slice of ApiV1Context an operation's handler reads beside a route's."""

  company_id: UUID
  actor: CommitActor
  """Who the key acts as in every record it writes."""
  unattended_commit_limit: Any
  stage: bool
  dry_run: bool
  """?dry_run=true, and every write of a test key."""
  preview_token: str | None


def _stage_of(op: Operation) -> OperationStage | None:
  return op.mcp.stage if op.kind == "write" and op.mcp else None


def _path_params(op: Operation) -> Mapping[str, str]:
  return op.http.path_params if op.http else {}


def body_schema_for(op: Operation) -> type[ZodModel]:
  """bodySchemaFor: the body as a client sends it, the input minus the fields the path supplies. For the OpenAPI document only: a
  cross-field refinement matters for validation, which always runs on the full input."""
  from_path = set(_path_params(op).values())
  if not from_path or issubclass(op.input, RootModel):
    return op.input
  fields: dict[str, Any] = {name: (field.annotation, field) for name, field in op.input.model_fields.items() if name not in from_path}
  return create_model(f"{op.input.__name__}Body", __base__=ZodModel, **fields)


def body_is_empty(op: Operation) -> bool:
  """bodyIsEmpty: the path supplies every input field (a bare DELETE)."""
  return not issubclass(op.input, RootModel) and set(op.input.model_fields) <= set(_path_params(op).values())


def needs_person_approval(op: Operation, input_: Fields) -> bool:
  """needsPersonApproval: the write stages as a type only a person approves in the app, for this input."""
  stage = _stage_of(op)
  return stage is not None and requires_web_approval(stage.pending_type, input_)


def v1_operation_handler(op: Operation) -> public_v1.V1Handler:
  """v1OperationHandler: register the endpoint and answer its handler."""
  http = op.http
  if http is None:
    raise ValueError(f"operation {op.id} has no http binding")
  is_write = op.kind == "write"
  require_idempotency_key = True if http.require_idempotency_key is None else http.require_idempotency_key

  public_v1.register_endpoint(
    {
      "operation": op.id,
      "method": http.method,
      "path": http.path,
      "module": module_for_operation_id(op.id),
      "summary": op.docs.summary,
      "description": op.docs.description,
      "use_when": op.docs.use_when,
      "do_not_use_for": op.docs.do_not_use_for,
      "pitfalls": op.docs.pitfalls,
      "example": op.docs.example,
      "scope": op.scope,
      "risk": op.risk,
      "idempotent": not is_write or require_idempotency_key,
      "reversible": op.reversible,
      "dry_run_supported": is_write,
      "stage_supported": _stage_of(op) is not None,
      "preview_token_supported": is_write,
      "request": {"query": body_schema_for(op)} if http.method == "GET" else None if body_is_empty(op) else {"body": body_schema_for(op)},
      "response": {"success": public_v1.data_envelope(op.output), "error_codes": op.error_codes},
    }
  )

  async def handle(request: Request, ctx: V1OperationContext, params: Mapping[str, str]) -> Response:
    return await answer_v1_operation(op, request, ctx, params)

  return public_v1.with_api_v1(
    op.id,
    handle,
    require_scope=op.scope,
    door_operation=op,
    require_idempotency_key=is_write and require_idempotency_key,
    read_only=not is_write,
  )


async def _sent(op: Operation, request: Request) -> Fields | str:
  """The input as sent: the query string for GET, the JSON body otherwise. A string is why the body cannot be read."""
  if op.http is not None and op.http.method == "GET":
    return {key: value for key, value in request.query_params.items() if key != "dry_run"}
  text = (await request.body()).decode("utf-8", errors="replace").removeprefix("\ufeff")
  if not js_trim(text):
    return {}
  try:
    body = json_parse(text)
  except ValueError:
    return "Body is not valid JSON."
  return body if isinstance(body, dict) else "Body must be a JSON object."


async def answer_v1_operation(op: Operation, request: Request, ctx: V1OperationContext, params: Mapping[str, str]) -> Response:
  """The handler withApiV1 runs: read and validate the input, then stage, preview or run it. `params` are the path's segments."""
  raw = await _sent(op, request)
  if isinstance(raw, str):
    return await _error(ctx, "VALIDATION_ERROR", {"field": "body", "message": raw})

  is_write = op.kind == "write"
  agent_reason: str | None = None
  if ctx.stage and is_write:
    raw, agent_reason = split_staged_agent_reason(op, raw)

  from_path = {field: params[segment] for segment, field in _path_params(op).items() if segment in params}
  parsed = safe_parse(op.input, {**raw, **from_path})
  if parsed.error is not None:
    return public_v1.v1_validation_error(ctx, parsed.error)
  input_: Fields = zod_output(parsed.data)

  op_ctx = OperationContext(
    session=ctx.session,
    company_id=ctx.company_id,
    user_id=ctx.user_id,
    log=_log.bind(requestId=ctx.request_id, operation=op.id, companyId=str(ctx.company_id)),
    api_key_id=str(ctx.api_key_id) if ctx.api_key_id else None,
  )
  if ctx.stage:
    return await _stage_response(op, op_ctx, input_, ctx, agent_reason)
  stage = _stage_of(op)
  # A Preview-Token commit is a commit too: only the dry run passes.
  if not ctx.dry_run and needs_person_approval(op, input_):
    return await _error(ctx, "STAGE_REQUIRED", {"operation_type": stage.pending_type if stage else None})

  # A write's dry run, and the dry run a pinned commit recomputes first. A key with an unattended ceiling gets it too, to price the write.
  priced = is_write and unattended_ceiling(ctx.actor.type, ctx.unattended_commit_limit) is not None
  if is_write and (ctx.dry_run or ctx.preview_token or priced):
    dry = await op.run(op_ctx, input_, dry_run=True)
    if not dry.ok or not dry.dry_run:
      return await _outcome_response(dry, ctx)
    preview = dry.preview or {}
    preview_token = operation_preview_token(op, ctx.company_id, input_, preview)
    if ctx.preview_token and ctx.preview_token != preview_token:
      ctx.log.info("preview token stale", {"operation": op.id})
      return await _outcome_response(preview_stale_failure(preview, preview_token), ctx)
    # Before the dry run answers, so a preview never promises a write the key may not make.
    if priced and (refusal := await _over_unattended_ceiling(stage, input_, preview, ctx)):
      return refusal
    if ctx.dry_run:
      return public_v1.dry_run_preview(preview, request_id=ctx.request_id, log=ctx.log, preview_token=preview_token)

  # A write a hard block can hold: a key is never a person's review, so judge the dry run against the company's rules and stage a matched
  # write for a person before anything is written. The refusal after the write below stays the fallback for a rule added in between.
  if (
    stage is not None
    and "BOOKING_REVIEW_REQUIRED" in op.stage_on_error_codes
    and await load_active_booking_review_rules(ctx.session, ctx.company_id)
    and (dry := await op.run(op_ctx, input_, dry_run=True)).ok
    and dry.dry_run
    and await operation_booking_review(ctx.session, ctx.company_id, {"operation_type": stage.pending_type, "params": input_, "preview_data": dry.preview or {}})
  ):
    return await _stage_response(op, op_ctx, input_, ctx, agent_reason)

  outcome = await op.run(op_ctx, input_, dry_run=False)
  if not outcome.ok and stage is not None and outcome.code in op.stage_on_error_codes:
    return await _stage_response(op, op_ctx, input_, ctx, agent_reason)
  return await _outcome_response(outcome, ctx)


async def _error(ctx: V1OperationContext, code: str, details: Any = None) -> Response:
  return await public_v1.v1_error_response_from_code(code, ctx.log, request_id=ctx.request_id, details=details)


async def _outcome_response(outcome: OperationOutcome, ctx: V1OperationContext) -> Response:
  return await v1_outcome_response(outcome, request_id=ctx.request_id, log=ctx.log)


async def v1_outcome_response(outcome: OperationOutcome, *, request_id: str, log: Logger) -> Response:
  """v1OutcomeResponse: an outcome in the v1 envelope, 201 for a created row, 200 otherwise, the dry-run envelope for a preview and the
  error envelope for a failure. Also for the hand-written v1 routes that call a registry service directly."""
  if not outcome.ok:
    if outcome.error:
      return await public_v1.v1_error_response(outcome.error, log, request_id=request_id)
    assert outcome.code is not None
    # A sentence in both languages is the answer's message. A Swedish one alone stays under details.reason: beside the registry's
    # message_en it would say something else than its English.
    both = bool(outcome.message_sv and outcome.message_en)
    return await public_v1.v1_error_response_from_code(
      outcome.code,
      log,
      request_id=request_id,
      details={**(outcome.details or {}), "reason": outcome.message_sv} if outcome.message_sv else outcome.details,
      message_sv=outcome.message_sv if both else None,
      message_en=outcome.message_en if both else None,
      remediation=outcome.remediation or None,
    )
  if outcome.dry_run:
    return public_v1.dry_run_preview(outcome.preview, request_id=request_id, log=log)
  return public_v1.ok(outcome.data, request_id=request_id, status=201 if outcome.created else 200, warnings=outcome.warnings or None)


async def _stage_response(op: Operation, op_ctx: OperationContext, input_: Fields, ctx: V1OperationContext, agent_reason: str | None) -> Response:
  """v1StageResponse: 202 with the pending operation. The dry run refuses what a direct write would, in the same envelope. With
  ?dry_run=true (or a test key) it previews the staging and writes nothing."""
  # withApiV1 already refused stage=true here; kept so the handler never commits a request sent to be staged.
  if _stage_of(op) is None:
    return await _error(ctx, "STAGE_NOT_SUPPORTED")
  staged = await stage_operation(
    op,
    op_ctx,
    input_,
    {"type": ctx.actor.type, "id": str(ctx.api_key_id) if ctx.api_key_id else None, "label": ctx.actor.label},
    dry_run=ctx.dry_run,
    preview_token=ctx.preview_token,
    agent_reason=agent_reason,
  )
  if not staged["ok"]:
    return await _outcome_response(staged["outcome"], ctx)
  if staged["dryRun"]:
    plan, superseding = staged["plan"], staged.get("wouldSupersedeOperationIds")
    preview = {
      "staged": False,
      "operation_type": plan["pendingType"],
      "title": plan["title"],
      "risk_level": staged["riskLevel"],
      "preview": plan["preview"],
      **({"would_supersede_operation_ids": superseding} if superseding else {}),
    }
    return public_v1.dry_run_preview(preview, request_id=ctx.request_id, log=ctx.log, preview_token=staged["previewToken"])
  view = {
    **to_pending_operation_view(staged["row"]),
    **({"period_status": _period_status(staged["periodStatus"])} if "periodStatus" in staged else {}),
    **({"superseded_operation_ids": staged["supersededOperationIds"]} if "supersededOperationIds" in staged else {}),
  }
  # The typed handle (pop_...) next to pending_operation_id, as on the pending-operations endpoints.
  return public_v1.ok(public_v1.add_handles(view, resource="pending_operation", id_field="pending_operation_id"), request_id=ctx.request_id, status=202)


def _period_status(status: Any) -> dict[str, Any]:
  return {
    "period_id": status.period_id,
    "status": status.status,
    "lock_date": status.lock_date,
    **({"lookup_failed": True} if status.lookup_failed else {}),
  }


async def _over_unattended_ceiling(stage: OperationStage | None, input_: Fields, preview: Fields, ctx: V1OperationContext) -> Response | None:
  """overUnattendedCeiling: the 403 for a write above the key's ceiling, or None. Priced on the preview its staged twin carries, so a key
  reaches no further over REST than over MCP."""
  if stage is None:
    return None
  plan = plan_staged_operation(stage, input_, preview)
  verdict = exceeds_unattended_limit(
    actor_type=ctx.actor.type, limit=ctx.unattended_commit_limit, operation_type=plan["pendingType"], preview_data=plan["preview"]
  )
  if not verdict.exceeded:
    return None
  return await _error(
    ctx,
    "UNATTENDED_COMMIT_LIMIT_EXCEEDED",
    {"attempted": verdict.attempted, "limit": verdict.limit, "operation_type": plan["pendingType"], "stage_supported": True},
  )
