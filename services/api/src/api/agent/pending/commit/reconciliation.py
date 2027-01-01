"""The approvals of a reconciliation (from src/lib/pending-operations/commit.ts): the services the page and the v1 API use, which re-check
everything at commit time."""

from api.agent.pending.commit.results import Approval, ExecutorResult, in_savepoint, thrown_message
from api.common.js_error import is_number
from api.reconciliation.actions import match_pairs, unmatch_link
from api.reconciliation.residual import ReconciliationResidualError, book_residual_and_link
from api.reconciliation.signoff import sign_off_account


def _unknown_account(account_key: str) -> ExecutorResult:
  return {"error": f"Unknown account_key {account_key}", "status": 404}


def _coded_failure(err: BaseException, statuses: dict[str, int]) -> ExecutorResult:
  code = getattr(err, "code", None)
  failure: ExecutorResult = {"error": thrown_message(err), "status": statuses.get(code, 400) if isinstance(code, str) else 400}
  if isinstance(code, str):
    failure["errorCode"] = code
  return failure


async def commit_reconciliation_match(approval: Approval) -> ExecutorResult:
  """Link the staged pairs on one account. Partial success is reported in data.applied and data.skipped, since the pairs are independent."""
  account_key, pairs = approval.params.get("account_key"), approval.params.get("pairs")
  if not account_key or not isinstance(pairs, list) or not pairs:
    return {"error": "account_key and pairs are required", "status": 400}
  result = await match_pairs(approval.session, approval.company_id, approval.user_id, account_key, {"pairs": pairs})
  if not result:
    return _unknown_account(account_key)
  if not result.applied and not result.settled:
    refusal: ExecutorResult = {
      "error": f"Ingen koppling kunde göras: {', '.join(s['code'] for s in result.skipped)}",
      "status": 409,
      "data": {"account_key": account_key, "applied": result.applied, "skipped": result.skipped},
    }
    if result.skipped:
      refusal["errorCode"] = result.skipped[0]["code"]
    return refusal
  return {
    "data": {
      "account_key": account_key,
      "applied": result.applied,
      "skipped": result.skipped,
      "applied_count": len(result.applied),
      "skipped_count": len(result.skipped),
      **({"settled": result.settled, "settled_count": len(result.settled)} if result.settled else {}),
    }
  }


async def commit_reconciliation_unmatch(approval: Approval) -> ExecutorResult:
  """Clear one link. The verifikat is untouched."""
  account_key, external_id = approval.params.get("account_key"), approval.params.get("external_id")
  if not account_key or not external_id:
    return {"error": "account_key and external_id are required", "status": 400}
  try:
    result = await in_savepoint(approval, unmatch_link(approval.session, approval.company_id, approval.user_id, account_key, external_id))
  except Exception as err:
    return _coded_failure(err, {"TRANSACTION_NOT_FOUND": 404})
  return {"data": {"account_key": account_key, **result}} if result else _unknown_account(account_key)


async def commit_reconciliation_signoff(approval: Approval) -> ExecutorResult:
  """ "Avstämt t.o.m." on one account."""
  params = approval.params
  account_key, through_date, balance = params.get("account_key"), params.get("through_date"), params.get("external_balance")
  if not account_key or not through_date:
    return {"error": "account_key and through_date are required", "status": 400}
  input_ = {
    "through_date": through_date,
    "note": params.get("note"),
    "force": params.get("force") is True,
    "external_balance": balance if is_number(balance) else None,
  }
  try:
    result = await in_savepoint(approval, sign_off_account(approval.session, approval.company_id, approval.user_id, account_key, input_))
  except Exception as err:
    return _coded_failure(err, {"SIGNOFF_NOT_FOUND": 404, "ALREADY_SIGNED_OFF": 409, "SIGNOFF_RACE": 409})
  if not result:
    return _unknown_account(account_key)
  return {"data": {"account_key": account_key, "signoff": result["signoff"], "bank_balance": result["bank_balance"], "warning": result["warning"]}}


async def commit_reconciliation_residual(approval: Approval) -> ExecutorResult:
  """Book the remainder of a bank selection as a small fee, interest or rounding verifikat and link the selection. The amount and direction are
  computed again; a refusal leaves nothing half done."""
  params = approval.params
  account_key, external_ids = params.get("account_key"), params.get("external_ids")
  entry_id, kind = params.get("journal_entry_id"), params.get("kind")
  if not account_key or not isinstance(external_ids, list) or not external_ids or not entry_id or not kind:
    return {"error": "account_key, external_ids, journal_entry_id and kind are required", "status": 400}
  input_ = {"external_ids": external_ids, "journal_entry_id": entry_id, "kind": kind}
  input_ |= {name: params[name] for name in ("entry_date", "description") if params.get(name) is not None}
  try:
    result = await in_savepoint(approval, book_residual_and_link(approval.session, approval.company_id, approval.user_id, account_key, input_))
  except ReconciliationResidualError as err:
    return _coded_failure(err, {"RESIDUAL_ROWS_NOT_FOUND": 404, "RESIDUAL_ENTRY_NOT_FOUND": 404})
  if not result:
    return _unknown_account(account_key)
  return {
    "data": {
      "account_key": account_key,
      **{name: result[name] for name in ("residual_journal_entry_id", "residual_amount", "applied", "skipped")},
    }
  }
