"""Twin cash-account repair (port of src/lib/cash-accounts/heal-twins.ts, banking.api.05): the reviewed plan, the
idempotent heal, its durable receipt, the after-the-fact verification and the historical recovery report.

The database computes the reviewed plan and revalidates it under the same locks promotion uses; execution and its
immutable completion receipt commit together for the whole company, and a retry returns that receipt. These wrappers
only call the RPCs (api.cash_accounts.service plan_cash_account_twins, heal_cash_account_twins,
verify_cash_account_twin_repair; reports' report_historical_cash_twin_repairs) and refuse an acknowledgement that does
not describe exactly the company, operation and fingerprint asked for. The RPCs are looked up on their modules at call
time.
"""

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.audit.processing_history import AppendEventInput, prepare_processing_history_row
from api.cash_accounts import service as cash_accounts_service
from api.cash_accounts.manage import CashAccountRpcError
from api.common.js_error import database_error_fields, error_with
from api.reports import service as reports_service

type TwinSkipReason = Literal[
  "split-ledgers", "no-live-row", "several-live-rows", "routing-outside-group", "retirement-dependencies", "identity-mismatch", "already-merged"
]

# What the TS wrapped: the RPC's returned `{ error }`, a database refusal. The ported RPCs raise CashAccountRpcError for
# their `RAISE ... USING ERRCODE` and the kept SQL guards raise DBAPIError. Anything else (a PortStub, a bug) is not a
# refusal and propagates unwrapped.
RPC_REFUSALS: tuple[type[Exception], ...] = (CashAccountRpcError, DBAPIError)

# fullmatch, as the JS regex: Python's `$` would also match before a final newline.
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_VERIFY_STATUSES = ("consistent", "changed", "insufficient-evidence")
_CLASSIFICATIONS = ("consistent-with-completion", "partial", "contradictory", "insufficient-evidence")


class HealTwinsDryRun(TypedDict):
  dryRun: Literal[True]


class HealTwinsWrite(TypedDict):
  dryRun: Literal[False]
  expectedFingerprint: str
  """`fingerprint` of the dry run the operator reviewed."""
  operationId: str
  """Stable across retries, including a lost response after commit."""
  actor: Mapping[str, Any]
  """Recorded on every CashAccountTwinsMerged event."""


def _refusal(error: Exception) -> tuple[str, Any]:
  """The supabase-js `{ message, code }` of a ported RPC's refusal (CashAccountRpcError-like or a driver error)."""
  if isinstance(error, DBAPIError):
    fields = database_error_fields(error) or {}
    return str(fields.get("message") or error), fields.get("code")
  return str(error), getattr(error, "code", None)


async def heal_twin_cash_accounts(session: AsyncSession, company_id: str, options: Mapping[str, Any]) -> dict[str, Any]:
  """healTwinCashAccounts: the reviewed plan (`{dryRun: True}`, plan_cash_account_twins) or the heal itself
  (heal_cash_account_twins with the reviewed fingerprint, the stable operation id and the actor, which passes the
  processing-history PII boundary before anything runs). A refusal raises `cash account twin repair failed: <message>`
  with the RPC's code."""
  actor: Any = None
  if not options["dryRun"]:
    # Reuse the processing-history PII boundary for the operator attribution (raises before any RPC).
    event = prepare_processing_history_row(
      AppendEventInput(
        company_id=company_id,
        correlation_id=options["operationId"],
        aggregate_type="System",
        aggregate_id=company_id,
        event_type="CashAccountTwinsMerged",
        payload={},
        actor=options["actor"],
        occurred_at=datetime.now(UTC),
      )
    )
    actor = event["actor"]
  try:
    if options["dryRun"]:
      data = await cash_accounts_service.plan_cash_account_twins(session, company_id)  # type: ignore[arg-type]
    else:
      data = await cash_accounts_service.heal_cash_account_twins(
        session,
        company_id,  # type: ignore[arg-type]
        options["expectedFingerprint"],
        options["operationId"],
        actor,
      )
  except RPC_REFUSALS as e:
    message, code = _refusal(e)
    raise error_with(f"cash account twin repair failed: {message}", code=code) from e
  if (
    not data
    or data.get("companyId") != company_id
    or data.get("dryRun") != options["dryRun"]
    or not isinstance(data.get("fingerprint"), str)
    or not _FINGERPRINT.fullmatch(data["fingerprint"])
    or not isinstance(data.get("groups"), list)
    or (not options["dryRun"] and (data.get("operationId") != options["operationId"] or data.get("fingerprint") != options["expectedFingerprint"]))
  ):
    raise RuntimeError("cash account twin repair failed: missing or invalid acknowledgement")
  return data


async def get_twin_repair_receipt(session: AsyncSession, company_id: str, operation_id: str) -> dict[str, Any] | None:
  """getTwinRepairReceipt: the durable completion receipt of one operation (its CashAccountTwinsMerged
  processing_history row), read independently of whether any twin rows still exist; None when there is none."""
  try:
    row = (
      await session.execute(
        text(
          "SELECT payload FROM processing_history WHERE company_id = CAST(:c AS uuid) AND event_id = CAST(:e AS uuid) AND event_type = 'CashAccountTwinsMerged'"
        ),
        {"c": company_id, "e": operation_id},
      )
    ).first()
  except DBAPIError as e:
    message, _ = _refusal(e)
    raise RuntimeError(f"cash account twin receipt read failed: {message}") from e
  if row is None:
    return None
  payload = row[0] if isinstance(row[0], dict) else {}
  result = payload.get("result")
  if (
    payload.get("phase") != "completed"
    or not isinstance(result, dict)
    or result.get("operationId") != operation_id
    or result.get("companyId") != company_id
    or result.get("dryRun") is not False
    or not isinstance(result.get("groups"), list)
  ):
    raise RuntimeError("cash account twin receipt is invalid")
  return result


async def verify_twin_repair(session: AsyncSession, company_id: str, operation_id: str) -> dict[str, Any]:
  """verifyTwinRepair: compare the receipt's expected bindings and preserved state with the current data
  (verify_cash_account_twin_repair), `{companyId, operationId, status, receiptPhase, issues, routingIssues, ...,
  verifiedAt}`."""
  try:
    data = await cash_accounts_service.verify_cash_account_twin_repair(session, company_id, operation_id)  # type: ignore[arg-type]
  except RPC_REFUSALS as e:
    message, code = _refusal(e)
    raise error_with(f"cash account twin verification failed: {message}", code=code) from e
  if (
    not data
    or data.get("companyId") != company_id
    or data.get("operationId") != operation_id
    or data.get("status") not in _VERIFY_STATUSES
    or not isinstance(data.get("issues"), list)
    or not isinstance(data.get("routingIssues"), list)
    or not isinstance(data.get("verifiedAt"), str)
  ):
    raise RuntimeError("cash account twin verification failed: missing or invalid acknowledgement")
  return data


def _valid_report(row: Any, company_id: str | None, started_event_id: str | None) -> bool:
  return (
    isinstance(row, dict)
    and isinstance(row.get("companyId"), str)
    and isinstance(row.get("startedEventId"), str)
    and not (company_id and row["companyId"] != company_id)
    and not (started_event_id and row["startedEventId"] != started_event_id)
    and row.get("classification") in _CLASSIFICATIONS
    and isinstance(row.get("startedAt"), str)
    and isinstance(row.get("observedAt"), str)
    and isinstance(row.get("completionRecords"), list)
    and isinstance(row.get("limitations"), list)
    and isinstance(row.get("issues"), list)
    and isinstance(row.get("retired"), list)
    and isinstance(row.get("route"), dict)
  )


def _uuid_param(value: str | None) -> UUID | None:
  """A uuid RPC parameter as PostgREST cast it: null is NULL (the unscoped report only for an absent company), any
  string must be a uuid, or the RPC's 22P02 refusal (`''` too)."""
  if value is None:
    return None
  try:
    return UUID(value)
  except ValueError:
    raise CashAccountRpcError(f'invalid input syntax for type uuid: "{value}"', "22P02") from None


async def report_historical_twin_repairs(session: AsyncSession, company_id: str | None = None, started_event_id: str | None = None) -> list[dict[str, Any]]:
  """reportHistoricalTwinRepairs: inspect the historical intent of started repairs at one database snapshot
  (report_historical_cash_twin_repairs), independent of twins; no recovery event or business write. One specific
  event needs its company."""
  if started_event_id and not company_id:
    raise RuntimeError("Historical twin inspection requires a company for a specific event")
  try:
    data = await reports_service.report_historical_cash_twin_repairs(session, _uuid_param(company_id), _uuid_param(started_event_id))
  except RPC_REFUSALS as e:
    message, code = _refusal(e)
    raise error_with(f"historical cash twin inspection failed: {message}", code=code) from e
  if not isinstance(data, list) or (started_event_id and len(data) != 1) or any(not _valid_report(row, company_id, started_event_id) for row in data):
    raise RuntimeError("historical cash twin inspection failed: missing or invalid report")
  return data
