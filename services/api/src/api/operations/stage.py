"""Staging an operation write instead of committing it (port of src/lib/operations/stage.ts): what an operation's `mcp.stage` binding decides
about the pending operation, for every door that stages.

plan_staged_operation is the pure part, shared by the MCP door and the v1 stage mode, so a row staged over either is the same row.
stage_operation is the v1 stage mode's whole flow: the dry run (every check the commit will run, so an operation that could never commit is
refused now and not at approval), the plan, the preview token and the insert.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from typing import Any

from pydantic import RootModel

from api.agent.agent_reason import AGENT_REASON_ARG, AgentReasonArg, split_agent_reason
from api.agent.pending.stage import insert_staged_operation, staged_risk_level
from api.agent.pending.staged_advisories import staged_advisories
from api.agent.pending.transaction_claims import Stager, check_transaction_claims, supersede_transaction_claims, transaction_already_staged_failure
from api.agent.preview_token import operation_preview_token, preview_stale_failure
from api.operations.types import Fields, Operation, OperationContext, OperationStage


def plan_staged_operation(stage: OperationStage, input_: Fields, preview: Fields) -> dict[str, Any]:
  """planStagedOperation: {pendingType, title, params, preview, extras} from the validated input and the dry run's preview. The params are
  pinned when the binding pins them, so the commit refuses when what the approver saw no longer holds."""
  return {
    "pendingType": stage.pending_type,
    "title": stage.title(input_, preview),
    "params": stage.pin_params(input_, preview) if stage.pin_params else input_,
    "preview": stage.preview(input_, preview) if stage.preview else preview,
    "extras": stage.extras(input_, preview) if stage.extras else {},
  }


@dataclass(frozen=True, slots=True)
class _TakesReason:
  agent_reason: AgentReasonArg | None


@cache
def _input_keys(schema: type[Any]) -> frozenset[str]:
  """The top-level keys an operation's input declares; none for a union."""
  if issubclass(schema, RootModel):
    return frozenset()
  return frozenset(field.alias or name for name, field in schema.model_fields.items())


def split_staged_agent_reason(op: Operation, body: Fields) -> tuple[Fields, str | None]:
  """splitStagedAgentReason: the stage-mode body without the stager's `reason`, and the reason. An operation whose own input has a `reason`
  keeps it in the body and gives it as the reason too."""
  return split_agent_reason(_TakesReason("own" if AGENT_REASON_ARG in _input_keys(op.input) else "added"), body)


async def stage_operation(
  op: Operation,
  ctx: OperationContext,
  input_: Fields,
  actor: Mapping[str, Any],
  *,
  dry_run: bool,
  preview_token: str | None = None,
  agent_reason: str | None = None,
) -> dict[str, Any]:
  """stageOperation: stage `input_` as the calling credential ({type, id?, label?}).

  Answers {ok: False, outcome}; {ok, dryRun: True, plan, riskLevel, previewToken, wouldSupersedeOperationIds?}, which writes nothing; or
  {ok, dryRun: False, plan, row, periodStatus?, previewToken, supersededOperationIds?}. `preview_token` pins the staging to a preview the
  caller already showed: when the dry run no longer fingerprints the same, the outcome is PREVIEW_STALE with the preview the approver would
  now see. Raises when the operation has no staging binding: the door refuses that before it gets here."""
  stage = op.mcp.stage if op.mcp else None
  if op.kind != "write" or stage is None:
    raise ValueError(f"operation {op.id} has no staging binding")

  dry = await op.run(ctx, input_, dry_run=True)
  if not dry.ok:
    return {"ok": False, "outcome": dry}
  preview = dry.preview if dry.dry_run and dry.preview is not None else {}
  plan = plan_staged_operation(stage, input_, preview)
  token = operation_preview_token(op, ctx.company_id, input_, preview)
  if preview_token and preview_token != token:
    return {"ok": False, "outcome": preview_stale_failure(plan["preview"], token)}

  # One bank row, one open proposal, as the MCP door.
  stager = Stager(str(ctx.user_id), actor["type"], actor.get("id"))
  claim = await check_transaction_claims(ctx.session, ctx.company_id, plan["pendingType"], plan["params"], stager)
  if claim.kind == "claimed":
    return {"ok": False, "outcome": transaction_already_staged_failure(claim.claims)}
  to_supersede = claim.operations if claim.kind == "supersede" else ()

  compliance_note = plan["extras"].get("complianceNote")
  if dry_run:
    # The proposal as its approver would read it, the advisories staging folds into its preview among it.
    advised = await staged_advisories(
      ctx.session,
      ctx.company_id,
      {"operation_type": plan["pendingType"], "params": plan["params"], "preview_data": plan["preview"]},
      compliance_note,
      user_id=ctx.user_id,
      log=ctx.log,
    )
    return {
      "ok": True,
      "dryRun": True,
      "plan": {**plan, "preview": advised.preview},
      "riskLevel": staged_risk_level(plan["pendingType"], plan["params"]),
      "previewToken": token,
      **({"wouldSupersedeOperationIds": [operation["id"] for operation in to_supersede]} if to_supersede else {}),
    }
  if claim.kind == "replay":
    return {"ok": True, "dryRun": False, "plan": plan, "row": claim.operations[0], "previewToken": token}

  inserted = await insert_staged_operation(
    ctx.session,
    {
      "company_id": ctx.company_id,
      "user_id": ctx.user_id,
      "operation_type": plan["pendingType"],
      "title": plan["title"],
      "params": plan["params"],
      "preview_data": plan["preview"],
      "actor": actor,
      "date_for_period_check": plan["extras"].get("periodDate"),
      "compliance_note": compliance_note,
      "agent_reason": agent_reason,
    },
    ctx.log,
  )
  superseded = await supersede_transaction_claims(
    ctx.session, ctx.company_id, to_supersede, operation_id=inserted["row"]["id"], stager=stager, actor_label=actor.get("label"), channel="api"
  )
  return {
    "ok": True,
    "dryRun": False,
    "plan": plan,
    **inserted,
    "previewToken": token,
    **({"supersededOperationIds": superseded} if superseded else {}),
  }
