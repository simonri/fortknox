"""The approvals of what goes to or comes from Skatteverket (from src/lib/pending-operations/commit.ts). Core never imports the integration: its
services are reached through the registry. A recoverable failure raises SkatteverketRecoverableError, which puts the operation back to pending;
any other rejects it."""

from collections.abc import Awaitable, Callable
from typing import Any

from api.agent.pending.commit.results import Approval, ExecutorResult, log
from api.agent.pending.skatteverket_commit import SkatteverketRecoverableError, mask_personnummer_deep
from api.integrations.registry import extension_registry
from api.salary.personnummer import mask_personnummer_in_text


def _service(name: str) -> Callable[..., Awaitable[dict[str, Any]]]:
  """The integration absent or not wired is recoverable: enabled again, the same approval works without staging anew."""
  extension = extension_registry.get("skatteverket")
  service = ((extension.services if extension else None) or {}).get(name)
  if not service:
    raise SkatteverketRecoverableError("Skatteverket-integrationen är inte tillgänglig.", "EXTENSION_DISABLED", 503)
  return service


def _submitted(result: dict[str, Any]) -> ExecutorResult:
  if result["ok"]:
    return {"data": {**{name: value for name, value in result.items() if name != "ok"}, "status": "awaiting_signature"}}
  error = mask_personnummer_in_text(result["error"])
  if result.get("recoverable"):
    raise SkatteverketRecoverableError(error, result["code"], result["http_status"])
  refusal: ExecutorResult = {"error": error, "status": result["http_status"], "errorCode": result["code"]}
  # Skatteverket's own answer (the AGI kontrollrapport, say) names the field it refused.
  if result.get("details"):
    refusal["data"] = mask_personnummer_deep(result["details"])
  return refusal


async def commit_submit_vat_declaration(approval: Approval) -> ExecutorResult:
  params = approval.params
  if not params.get("period_type") or not params.get("year") or not params.get("period"):
    return {"error": "period_type, year och period krävs", "status": 400}
  service = _service("commitSubmitVatDeclaration")
  return _submitted(await service(approval.session, str(approval.user_id), str(approval.company_id), params))


async def commit_submit_agi(approval: Approval) -> ExecutorResult:
  if not approval.params.get("salary_run_id"):
    return {"error": "salary_run_id krävs", "status": 400}
  service = _service("commitSubmitAgi")
  return _submitted(await service(approval.session, str(approval.user_id), str(approval.company_id), approval.params))


def _ids(value: Any) -> list[str] | None:
  return [v for v in value if isinstance(v, str) and v] if isinstance(value, list) else None


async def commit_book_skattekonto_rows(approval: Approval) -> ExecutorResult:
  """Both staged shapes: the single-row operation stores transaction_id and allow_duplicate, the batch ids and allow_duplicate_ids. Without a
  duplicate_reason the service keeps its duplicate guard on."""
  params = approval.params
  single = params.get("transaction_id")
  ids = _ids(params.get("ids"))
  if ids is None:
    ids = [single] if isinstance(single, str) and single else []
  if not ids:
    return {"error": "ids (eller transaction_id) krävs", "status": 400}
  duplicates = _ids(params.get("allow_duplicate_ids"))
  if duplicates is None:
    duplicates = ids if params.get("allow_duplicate") is True else []
  reason = params.get("duplicate_reason")
  input_: dict[str, Any] = {"ids": ids}
  if duplicates:
    input_["allow_duplicate_ids"] = duplicates
    if isinstance(reason, str) and reason:
      input_["duplicate_reason"] = reason

  result = await _service("commitBookSkattekontoRows")(approval.session, str(approval.user_id), str(approval.company_id), input_)
  if not result["ok"]:
    if result.get("recoverable"):
      raise SkatteverketRecoverableError(result["error"], result["code"], result["http_status"])
    return {"error": result["error"], "status": result["http_status"], "errorCode": result["code"]}
  rows, summary = result["results"], result["summary"]
  if summary["succeeded"] == 0:
    # Rejected with the reasons per row: they are state conflicts to fix before staging again.
    first: dict[str, Any] = next((row for row in rows if not row["ok"]), {})
    return {
      "error": first.get("error_message") or "Ingen skattekontorad kunde bokföras.",
      "status": 409,
      "data": {"results": rows, "summary": summary},
    }
  log.info(
    "book_skattekonto_rows committed",
    companyId=str(approval.company_id),
    operationType="book_skattekonto_rows",
    total=summary["total"],
    succeeded=summary["succeeded"],
    failed=summary["failed"],
  )
  return {"data": {"results": rows, "summary": summary}}
