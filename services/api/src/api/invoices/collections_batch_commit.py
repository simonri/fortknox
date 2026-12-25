"""Commit an approved daily collections batch (port of src/lib/collections/batch-commit.ts). Runs only from the staged-operation
commit after an administrator approved the batch in the web UI: the type is web-only, and batch_approval_refusal is asked before
the operation is claimed.

The staged items less the ones an administrator took out are decided again, one by one, with the same services a person's own
click uses: a new handover (collections_open_case), reminders on a delivered invoice and the approval of the next step
(collections_case_actions). Those re-run eligibility and the bank check (fresh within 24 hours) and refuse an item whose remaining
amount changed since the batch was gathered. No attestation is given here: an item that would need one is skipped. Every skip
carries one reason.

Idempotency: a new handover's case id is a deterministic uuid v5 of the operation, the invoice and the kind, so a commit that runs
again after a crash finds the case it already opened instead of opening a second one. The session is committed after each item, so
what was sent stays sent whatever happens to the next one.
"""

from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NotRequired, TypedDict
from uuid import UUID, uuid5

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.service import is_company_admin
from api.common.structured_errors import get_error_entry
from api.common.zod import js_trim, safe_parse
from api.companies.capabilities import capability_blocked_error
from api.companies.entitlement_keys import CAPABILITY
from api.invoices.collections_availability import load_collections_gate_facts
from api.invoices.collections_batch import BatchItem, BatchItemKind, BatchParamsSchema, BatchSkipReason, batch_skip_reason, remaining_batch_items
from api.invoices.collections_batch_removals import load_batch_removals
from api.invoices.collections_case import load_open_case_for_invoice
from api.invoices.collections_case_actions import hand_over_invoice, load_ledger_remaining, run_case_action
from api.invoices.collections_errors import CollectionsError, collections_error_message
from api.invoices.collections_flags import CollectionsEnv, CollectionsGateFacts, collections_gate, read_collections_env
from api.invoices.collections_open_case import open_collection_case
from api.invoices.collections_readiness import HandoverNotFoundError
from api.invoices.collections_rows import failure_text, read_row, read_rows
from api.invoices.collections_service_deps import AdapterFor, CollectionsActor, CollectionsServiceDeps, land
from api.logging import Logger
from api.money import round_ore

_log = structlog.get_logger("collections/batch-commit")

_BATCH_ITEM_NAMESPACE = UUID("3f8e2b6a-5c1d-4e7f-9a2b-6c8d0e1f2a3b")
"""Fixed: changing it changes every derived case id."""


def batch_item_case_id(operation_id: Any, invoice_id: str, kind: BatchItemKind) -> str:
  """The case id (and the provider's idempotency key) of a batch item's new handover."""
  return str(uuid5(_BATCH_ITEM_NAMESPACE, f"{operation_id}:{invoice_id}:{kind}"))


class BatchApprovalRefusal(TypedDict):
  code: str
  status: int
  messageSv: str


async def batch_approval_refusal(
  session: AsyncSession,
  company_id: UUID,
  *,
  env: CollectionsEnv | None = None,
  is_admin: Callable[[AsyncSession, UUID], Awaitable[bool]] = is_company_admin,
  load_facts: Callable[[AsyncSession, Any], Awaitable[CollectionsGateFacts]] = load_collections_gate_facts,
) -> BatchApprovalRefusal | None:
  """Asked before the batch is claimed, so a refused batch stays pending: the approver must be the company's owner or an
  administrator, and the daily batch's start gates must still say yes (kill switch, pilot list, ladder flag, the paid capability,
  an active connection with the ladder staged)."""
  if not await is_admin(session, company_id):
    entry = get_error_entry("COLLECTION_BATCH_ADMIN_ONLY")
    assert entry is not None
    return {"code": "COLLECTION_BATCH_ADMIN_ONLY", "status": 403, "messageSv": entry.message_sv}
  facts = await load_facts(session, company_id)
  decision = collections_gate("daily_batch", facts, env if env is not None else read_collections_env())
  if decision["allowed"]:
    return None
  if decision["code"] == "CAPABILITY_REQUIRED":
    return {"code": "capability_blocked", "status": 403, "messageSv": capability_blocked_error(CAPABILITY.collections)["message_sv"]}
  connection = facts["connection"]
  message = collections_error_message(decision["code"], provider=connection["displayName"] if connection else None)
  return {"code": decision["code"], "status": decision["status"], "messageSv": message}


@dataclass(frozen=True, slots=True)
class _Done:
  case_id: str | None


class _Skip(TypedDict):
  reason: BatchSkipReason
  # The refusal behind the reason (a structured-error code).
  code: str


class BatchDone(TypedDict):
  invoice_id: str
  kind: BatchItemKind
  case_id: str | None


class BatchSkip(_Skip):
  invoice_id: str
  kind: BatchItemKind


class BatchCommitResult(TypedDict):
  batch_date: str
  done: list[BatchDone]
  skipped: list[BatchSkip]
  done_count: int
  skipped_count: int


class CommitBatchOutcome(TypedDict):
  ok: bool
  data: NotRequired[BatchCommitResult]
  code: NotRequired[str]
  status: NotRequired[int]
  message: NotRequired[str]


def _skip(code: str, details: Mapping[str, Any] | None = None, *, upstream: bool = False) -> _Skip:
  return {"reason": batch_skip_reason(code, details, upstream=upstream), "code": code}


def _from_service(outcome: Mapping[str, Any]) -> _Done | _Skip:
  if outcome["ok"]:
    return _Done(outcome["case"]["id"] if "case" in outcome else None)
  upstream: CollectionsError | None = outcome.get("upstream")
  return _skip(upstream.code if upstream else outcome["code"], outcome.get("details"), upstream=upstream is not None)


async def _excluded_invoice_ids(session: AsyncSession, company_id: str, invoice_ids: list[str]) -> set[str]:
  """Which items' customers are now marked "Skicka aldrig till inkasso"."""
  rows = await read_rows(
    session,
    """SELECT i.id FROM invoices i JOIN customers c ON c.id = i.customer_id
       WHERE i.company_id = CAST(:c AS uuid) AND i.id = ANY(CAST(:ids AS uuid[])) AND c.collections_excluded""",
    c=company_id,
    ids=invoice_ids,
  )
  return {r["id"] for r in rows}


async def _commit_item(deps: CollectionsServiceDeps, operation_id: str, item: BatchItem, excluded: Collection[str]) -> _Done | _Skip:
  session, company_id, invoice_id = deps.session, deps.company_id, item["invoice_id"]
  if invoice_id in excluded:
    return _skip("COLLECTION_CUSTOMER_EXCLUDED")

  handover = {
    "invoiceId": invoice_id,
    "startStep": item["start_step"],
    "expectedRemaining": item["remaining_amount"],
    "origin": "batch",
    "pendingOperationId": operation_id,
  }
  if item["kind"] == "open":
    case_id = batch_item_case_id(operation_id, invoice_id, "open")
    # A commit that runs again after a crash: this batch already opened the case.
    existing = await read_row(session, "SELECT id FROM collection_cases WHERE company_id = CAST(:c AS uuid) AND id = CAST(:i AS uuid)", c=company_id, i=case_id)
    if existing is not None:
      return _Done(case_id)
    return _from_service(await open_collection_case(deps, {**handover, "caseId": case_id}))

  # start and approve_step act on the case the person saw, nothing else.
  open_case = await load_open_case_for_invoice(session, company_id, invoice_id)
  if open_case is None or open_case["id"] != item["case_id"]:
    return _skip("COLLECTION_CASE_NOT_FOUND")
  if item["kind"] == "start":
    if open_case["stage"] != "invoice_sent":
      return _skip("CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE")
    return _from_service(await hand_over_invoice(deps, handover))

  if open_case["stage"] != "awaiting_decision" or open_case["decision_kind"] != item["decision_kind"]:
    return _skip("CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE")
  try:
    ledger = await load_ledger_remaining(session, company_id, invoice_id)
  except HandoverNotFoundError:
    return _skip("INVOICE_NOT_FOUND")
  if round_ore(ledger.ledger_remaining) != round_ore(item["remaining_amount"]):
    return _skip("COLLECTION_REMAINING_CHANGED")
  return _from_service(await run_case_action(deps, {"invoiceId": invoice_id, "action": "approve_step"}))


async def commit_collections_daily_batch(
  session: AsyncSession,
  *,
  company_id: Any,
  user_id: Any,
  operation_id: Any,
  params: Any,
  user_label: str | None = None,
  env: CollectionsEnv | None = None,
  facts: CollectionsGateFacts | None = None,
  now: Callable[[], datetime] | None = None,
  adapter_for: AdapterFor | None = None,
  log: Logger | None = None,
) -> CommitBatchOutcome:
  """Send the approved batch, item by item. One item's failure never stops the others: it is skipped with its reason, and the person
  can act on that invoice from its page. `user_label` is how the approver is named (e-mail when known)."""
  parsed = safe_parse(BatchParamsSchema, params)
  if not parsed.success:
    return {"ok": False, "code": "VALIDATION_ERROR", "status": 400, "message": "Omgången kunde inte läsas."}
  batch: BatchParamsSchema = parsed.data
  log = log or _log
  company, operation = str(company_id), str(operation_id)
  deps = CollectionsServiceDeps(
    session=session,
    company_id=company,
    actor=CollectionsActor(user_id=str(user_id), name=js_trim(user_label or "") or str(user_id)),
    # A person approved the batch in the web UI; no attestation is given, so an item that needs one is skipped.
    channel="web",
    facts=facts if facts is not None else await load_collections_gate_facts(session, company_id),
    env=env if env is not None else read_collections_env(),
    now=now,
    adapter_for=adapter_for,
    log=log,
  )

  # Read after the claim: a removal either landed before it or was refused (remove_collection_batch_items locks the batch row and
  # wants it pending).
  staged: list[BatchItem] = [item.model_dump() for item in batch.items]  # type: ignore[misc]
  items = remaining_batch_items(staged, await load_batch_removals(session, company, operation))
  excluded = await _excluded_invoice_ids(session, company, [item["invoice_id"] for item in items])
  done: list[BatchDone] = []
  skipped: list[BatchSkip] = []
  for item in items:
    outcome: _Done | _Skip
    try:
      outcome = await _commit_item(deps, operation, item, excluded)
    except Exception as error:
      log.exception("collections batch item failed", invoiceId=item["invoice_id"], kind=item["kind"], reason=failure_text(error))
      outcome = _skip(error.code, upstream=True) if isinstance(error, CollectionsError) else _skip("INTERNAL_ERROR")
    await land(session)
    if isinstance(outcome, _Done):
      done.append({"invoice_id": item["invoice_id"], "kind": item["kind"], "case_id": outcome.case_id})
    else:
      skipped.append({"invoice_id": item["invoice_id"], "kind": item["kind"], **outcome})
  return {
    "ok": True,
    "data": {"batch_date": batch.batch_date, "done": done, "skipped": skipped, "done_count": len(done), "skipped_count": len(skipped)},
  }
