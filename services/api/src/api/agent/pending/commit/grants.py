"""The approvals that decide who may do what, and which packages the company uses (from src/lib/pending-operations/commit.ts). The services
behind them re-check that the approver is an owner or an administrator; a 403 hands the operation back to 'pending' for one who is."""

from typing import Annotated

from api.agent.grants.commit import create_grant_from_operation, revoke_grant_from_operation
from api.agent.grants.flag import grants_enabled
from api.agent.grants.types import CreateGrantParamsSchema, RevokeGrantParamsSchema
from api.agent.pending.commit.results import Approval, ExecutorResult, parse_staged, registry_refusal
from api.agent.suggestions.package_switch import PackageSwitchParamsSchema, switch_company_package
from api.api_keys.service_accounts import CallerActor, ServiceAccountCaller, revoke_service_account
from api.bookkeeping.actor_context import get_actor
from api.common.zod import ZodModel, ZString, uuid, zod_output


class RevokeServiceAccountParamsSchema(ZodModel):
  service_account_id: Annotated[ZString, uuid()]


def _deciding_actor() -> dict[str, str | None]:
  actor = get_actor()
  return {"type": actor.type if actor else "user", "label": actor.label if actor else None}


def _by_service_account() -> bool:
  actor = get_actor()
  return actor is not None and actor.type == "service_account"


async def commit_revoke_service_account(approval: Approval) -> ExecutorResult:
  """Revoke one of the company's service accounts, and with it every key it has. A service account's own key never manages service accounts."""
  params, refused = parse_staged(RevokeServiceAccountParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  if _by_service_account():
    return registry_refusal("SERVICE_ACCOUNT_KEY_NOT_PERMITTED", status=403)
  actor = _deciding_actor()
  result = await revoke_service_account(
    approval.session,
    approval.company_id,
    ServiceAccountCaller(
      user_id=str(approval.user_id), scopes=[], service_account=None, actor=CallerActor(type=actor["type"] or "user", label=actor["label"] or None)
    ),
    params.service_account_id,
  )
  if not result.ok or result.value is None:
    return registry_refusal(result.code or "UNKNOWN_ERROR", data=result.details)
  account = result.value
  return {
    "data": {
      "service_account_id": account.id,
      "name": account.name,
      "status": account.status,
      "revoked_at": account.revoked_at,
      "revoked_by": account.revoked_by,
    }
  }


async def _switch_package(approval: Approval, enabled: bool) -> ExecutorResult:
  """The company's choice to show or hide a package such as Lön. A service account's own key never decides it: the approval goes back for a
  person to give."""
  params, refused = parse_staged(PackageSwitchParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  if _by_service_account():
    return registry_refusal("PACKAGE_SWITCH_NEEDS_PERSON", status=403)
  result = await switch_company_package(
    approval.session,
    company_id=approval.company_id,
    user_id=approval.user_id,
    pending_operation_id=approval.id,
    enabled=enabled,
    params=zod_output(params),
    actor=_deciding_actor(),
  )
  if not result["ok"]:
    failed: ExecutorResult = {"error": result["message_sv"], "errorCode": result["code"], "status": result["status"]}
    if "obligations" in result:
      failed["data"] = {"obligations": result["obligations"]}
    return failed
  return {"data": result["data"]}


async def commit_enable_package(approval: Approval) -> ExecutorResult:
  return await _switch_package(approval, True)


async def commit_disable_package(approval: Approval) -> ExecutorResult:
  return await _switch_package(approval, False)


async def commit_create_grant(approval: Approval) -> ExecutorResult:
  """A company rule that lets a key credential book one known counterparty unattended, within limits. Accepting it is a person's decision in the
  app: never a key, a connector, the assistant, a service account or no actor at all."""
  if not grants_enabled():
    return registry_refusal("GRANTS_SWITCHED_OFF", status=409)
  actor = get_actor()
  if actor is None or actor.type != "user":
    return registry_refusal("GRANT_NEEDS_PERSON", status=403)
  params, refused = parse_staged(CreateGrantParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  result = await create_grant_from_operation(
    approval.session,
    company_id=approval.company_id,
    user_id=approval.user_id,
    pending_operation_id=approval.id,
    actor=_deciding_actor(),
    params=zod_output(params.root),
  )
  return {"data": result["data"]} if result["ok"] else {"error": result["message_sv"], "errorCode": result["code"], "status": result["status"]}


async def commit_revoke_grant(approval: Approval) -> ExecutorResult:
  """Open to any approver who may approve, since it only takes authority away; answers the postings the grant let through."""
  params, refused = parse_staged(RevokeGrantParamsSchema, approval.params, code=None, root="")
  if refused:
    return refused
  result = await revoke_grant_from_operation(
    approval.session,
    company_id=approval.company_id,
    user_id=approval.user_id,
    pending_operation_id=approval.id,
    actor=_deciding_actor(),
    params=zod_output(params),
  )
  return {"data": result["data"]} if result["ok"] else {"error": result["message_sv"], "errorCode": result["code"], "status": result["status"]}
