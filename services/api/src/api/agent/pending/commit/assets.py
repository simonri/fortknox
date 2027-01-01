"""The approvals of the anläggningsregister (from src/lib/pending-operations/commit.ts)."""

from typing import Any

from api.agent.pending.commit.results import Approval, ExecutorResult, fail_unless_bookkeeping_error, in_savepoint, thrown_message
from api.closing import asset_service
from api.closing.asset_api import (
  AssetGateFailure,
  CreateAssetSchema,
  DisposeAssetSchema,
  UpdateAssetSchema,
  asset_view,
  check_create_asset_gates,
  check_update_asset_gates,
)
from api.closing.asset_register import AssetCorrectionBlockedError
from api.closing.depreciation_postings import commit_annual_postings
from api.common.zod import ZodValidationError, safe_parse, zod_output


def _invalid_params(error: ZodValidationError) -> ExecutorResult:
  issue = error.issues[0]
  path = ".".join(str(part) for part in issue.path) or "params"
  return {"error": f"Invalid {path}: {issue.message}", "status": 400}


def _gate_refusal(gate: AssetGateFailure) -> ExecutorResult:
  return {"error": gate.message_en, "errorCode": gate.code, "status": gate.status}


def _asset_id(params: dict[str, Any]) -> str | None:
  asset_id = params.get("asset_id")
  return asset_id if isinstance(asset_id, str) and asset_id else None


async def commit_post_annual_depreciation(approval: Approval) -> ExecutorResult:
  period_id, asset_ids = approval.params.get("fiscal_period_id"), approval.params.get("asset_ids")
  if not period_id:
    return {"error": "fiscal_period_id is required", "status": 400}
  try:
    result = await in_savepoint(
      approval,
      commit_annual_postings(approval.session, approval.company_id, approval.user_id, period_id, asset_ids=asset_ids if isinstance(asset_ids, list) else None),
    )
  except Exception as err:
    return fail_unless_bookkeeping_error(err, "Depreciation posting failed", 400)
  posted, skipped = result["posted"], result["skipped"]
  return {
    "data": {
      "posted_count": len(posted),
      "skipped_count": len(skipped),
      "posted": [
        {
          "asset_id": p["assetId"],
          "journal_entry_id": p["entry"]["id"],
          "voucher_number": p["entry"]["voucher_number"],
          "schedule_id": p["scheduleId"],
        }
        for p in posted
      ],
      "skipped": skipped,
    }
  }


async def commit_create_asset(approval: Approval) -> ExecutorResult:
  """Validated again at the commit boundary: a tampered row must not reach the register with fields the staging tool never accepted."""
  parsed = safe_parse(CreateAssetSchema, approval.params)
  if not parsed.success:
    return _invalid_params(parsed.error)
  body = zod_output(parsed.data)
  gate = await check_create_asset_gates(approval.session, approval.company_id, body)
  if gate:
    return _gate_refusal(gate)
  try:
    asset = await in_savepoint(approval, asset_service.create_asset(approval.session, approval.company_id, approval.user_id, body))
  except Exception as err:
    return fail_unless_bookkeeping_error(err, "Asset creation failed", 400)
  return {"data": {"asset_id": asset["id"], **asset_view(asset, False)}}


async def commit_update_asset(approval: Approval) -> ExecutorResult:
  session, company_id, asset_id = approval.session, approval.company_id, _asset_id(approval.params)
  if asset_id is None:
    return {"error": "asset_id is required", "status": 400}
  changes = approval.params.get("changes")
  parsed = safe_parse(UpdateAssetSchema, changes if changes is not None else {})
  if not parsed.success:
    return _invalid_params(parsed.error)
  body = zod_output(parsed.data)
  if not body:
    return {"error": "changes must contain at least one field", "status": 400}
  existing = await asset_service.get_asset(session, company_id, asset_id)
  if not existing:
    return {"error": "Asset not found", "errorCode": "ASSET_NOT_FOUND", "status": 404}
  gate = await check_update_asset_gates(session, company_id, body, existing)
  if gate:
    return _gate_refusal(gate)
  try:
    # The approver acts: the own-development mark's audit row names them.
    asset = await in_savepoint(approval, asset_service.update_asset(session, company_id, asset_id, body, user_id=approval.user_id))
    posted = await in_savepoint(approval, asset_service.has_posted_depreciation(session, company_id, asset_id))
  except AssetCorrectionBlockedError as err:
    return {"error": thrown_message(err), "errorCode": err.code, "status": 409}
  except Exception as err:
    return fail_unless_bookkeeping_error(err, "Asset update failed", 400)
  return {"data": {"asset_id": asset["id"], **asset_view(asset, posted)}}


async def commit_delete_asset(approval: Approval) -> ExecutorResult:
  """A register row that never reached the books (crm#1452). The rule is decided again here, under the asset row lock: a depreciation posted after
  the staging refuses the delete."""
  asset_id = _asset_id(approval.params)
  if asset_id is None:
    return {"error": "asset_id is required", "status": 400}
  try:
    asset = await in_savepoint(approval, asset_service.delete_never_posted_asset(approval.session, approval.company_id, asset_id))
  except Exception as err:
    code = getattr(err, "code", None)
    if code in ("ASSET_NOT_FOUND", "ASSET_DELETE_BLOCKED"):
      return {"error": thrown_message(err) or code, "errorCode": code, "status": 404 if code == "ASSET_NOT_FOUND" else 409}
    return fail_unless_bookkeeping_error(err, "Asset deletion failed", 400)
  return {"data": {"asset_id": asset["id"], "name": asset["name"], "deleted": True}}


async def commit_dispose_asset(approval: Approval) -> ExecutorResult:
  asset_id = _asset_id(approval.params)
  if asset_id is None:
    return {"error": "asset_id is required", "status": 400}
  parsed = safe_parse(DisposeAssetSchema, {name: value for name, value in approval.params.items() if name != "asset_id"})
  if not parsed.success:
    return _invalid_params(parsed.error)
  body = zod_output(parsed.data)
  try:
    result = await in_savepoint(approval, asset_service.dispose_asset(approval.session, approval.company_id, approval.user_id, asset_id, body))
  except Exception as err:
    # The typed asset errors carry a registry code, so the caller can branch instead of parsing prose.
    code = getattr(err, "code", None)
    if isinstance(code, str) and code.startswith("ASSET_"):
      status = 404 if code == "ASSET_NOT_FOUND" else 422 if code.endswith("_REQUIRED") else 409
      return {"error": thrown_message(err) or code, "errorCode": code, "status": status}
    return fail_unless_bookkeeping_error(err, "Asset disposal failed", 400)
  asset, entry = result["asset"], result["disposal_entry"] or {}
  return {
    "data": {
      "asset_id": asset["id"],
      "disposed_at": asset["disposed_at"],
      "disposal_type": asset.get("disposal_type") or body["disposal_type"],
      "disposal_journal_entry_id": entry.get("id"),
      "voucher_number": entry.get("voucher_number"),
      "gain_or_loss": result["gain_or_loss"],
    }
  }
