"""Decision receipts for approved staged operations (port of src/lib/suggestion-log/operation.ts).

A write staged by an agent, a key or a person is decided when it is approved. Once the commit has succeeded, this writes one suggestion_log
row of kind 'operation' for every voucher the approval posted, naming the operation, who approved it, what was approved (input_hash) and the
policy that let it through: review when a person approved it (in the app, or with a click in the approval view inside the AI client), direct
when a credential approved it under its unattended ceiling or a company grant did. The stager's reason is copied as agent_reason. `checks`
and `rule_version` stay null.

Which vouchers: the ids the operation's result names under a key ending in entry_id or entry_ids, kept only when the voucher was posted at or
after the approval claimed the operation: one the operation merely refers to gets no receipt it did not earn. At most one receipt per
voucher and operation: a door that recorded the decision inside the commit is the richer record and wins. Under a grant the operation row is
written beside the door's row, since only it can say which company rule decided without a person.

Never a precondition for the commit: every failure is logged and dropped.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal, NamedTuple
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.agent_reason import agent_reason_column, write_with_agent_reason
from api.agent.grants.types import GrantPolicyVersion, grant_policy_version
from api.agent.suggestion_log.approval_door import ApprovalDoor
from api.agent.suggestion_log.provenance import operation_input_hash
from api.bookkeeping.actor_context import CommitActor
from api.common.js_error import database_error_fields, js_str
from api.common.js_json import js_stringify, to_js_value
from api.common.observability.trace_column import trace_id_column, write_with_trace_id
from api.reconciliation import db

log = structlog.get_logger("suggestion-log")

STAGED_APPROVAL_POLICY_REVISION: Final = 1
_POLICY: Final = f"staged-approval.{STAGED_APPROVAL_POLICY_REVISION}"

MAX_OPERATION_RECEIPTS: Final = 500
"""The most vouchers one approval records receipts for."""

_MAX_DEPTH: Final = 4
_ENTRY_KEY: Final = re.compile(r"(^|_)entry_ids?\Z")
_UUID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)
_JSON_COLUMNS: Final = frozenset(("suggestions", "final"))

CREDENTIAL_ACTORS: Final = frozenset(("api_key", "mcp_oauth", "service_account"))
"""An API key, an OAuth connector's minted key, a service account's key."""


def entry_ids_named_in(result: Any) -> list[str]:
  """entryIdsNamedIn: the voucher ids a committed result names, in the order it names them, at any depth up to _MAX_DEPTH."""
  ids: dict[str, None] = {}

  def visit(value: Any, depth: int, named: bool) -> None:
    if len(ids) >= MAX_OPERATION_RECEIPTS:
      return
    if isinstance(value, str | UUID):
      if named and _UUID.fullmatch(str(value)):
        ids[str(value).lower()] = None
      return
    if depth > _MAX_DEPTH:
      return
    if isinstance(value, list | tuple):
      for item in value:
        visit(item, depth + 1, named)
    elif isinstance(value, Mapping):
      for key, item in value.items():
        visit(item, depth + 1, _ENTRY_KEY.search(key) is not None)

  visit(result, 0, False)
  return list(ids)


class ApprovalPolicy(NamedTuple):
  policy_version: str | None
  band: Literal["direct", "review"] | None


def approval_policy(actor: CommitActor | None, grant: GrantPolicyVersion | None = None, door: ApprovalDoor | None = None) -> ApprovalPolicy:
  """approvalPolicy: the policy a commit ran under, read off who approved it. An approver of any other kind records neither: a policy is
  never recorded without its band."""
  credential = actor is not None and actor.type in CREDENTIAL_ACTORS
  # A company grant decided it: the rule, not the credential, is the policy.
  if grant and credential:
    return ApprovalPolicy(grant_policy_version(grant), "direct")
  if actor is not None and actor.type == "user":
    return ApprovalPolicy(f"{_POLICY};approver=person", "review")
  if actor is not None and credential:
    ceiling = actor.unattended_commit_limit
    limit = js_str(to_js_value(ceiling)) if ceiling is not None and ceiling > 0 else "none"
    if door == "mcp_view":
      return ApprovalPolicy(f"{_POLICY};approver=person_in_client;unattended_limit={limit};door=mcp_view", "review")
    return ApprovalPolicy(f"{_POLICY};approver=credential;unattended_limit={limit}{f';door={door}' if door else ''}", "direct")
  return ApprovalPolicy(None, None)


class OperationDecision(NamedTuple):
  company_id: UUID | str
  user_id: UUID | str
  """The approving user: the person, or the key's owner (a service account's sponsor)."""
  operation: Mapping[str, Any]
  """The pending_operations row."""
  result_data: Mapping[str, Any] | None
  """What the commit answered (pending_operations.result_data)."""
  claimed_at: str | None
  """When the approval claimed the operation, on the database clock. None when unknown: then nothing is recorded, as posted-by-this-approval
  cannot be told from referred-to."""
  actor: CommitActor | None
  """Who approved, with the key's own ceiling."""
  grant: GrantPolicyVersion | None = None
  door: ApprovalDoor | None = None


def build_operation_decision_rows(
  decision: OperationDecision, entries: Sequence[str], posted: Sequence[str], agent_reason: str | None = None, trace_id: str | None = None
) -> list[dict[str, Any]]:
  """buildOperationDecisionRows: the rows for `entries`, one per voucher; `posted` is every voucher the approval posted."""
  operation, actor = decision.operation, decision.actor
  policy = approval_policy(actor, decision.grant, decision.door)
  metadata = operation.get("agent_metadata")
  model = metadata.get("model") if isinstance(metadata, Mapping) else None
  suggestion = {
    "source": "pending_operation",
    "source_id": str(operation["id"]),
    "rank": 0,
    "proposal": {"operation_type": operation["operation_type"], "risk_level": operation.get("risk_level")},
    "confidence": None,
    "model": model if isinstance(model, str) else None,
    "prompt_sha256": None,
    "matches_final": True,
  }
  input_hash = operation_input_hash(operation_type=operation["operation_type"], params=operation.get("params"), preview=operation.get("preview_data"))
  return [
    {
      "company_id": str(decision.company_id),
      "kind": "operation",
      "pending_operation_id": str(operation["id"]),
      "suggestions": [suggestion],
      "acted_on": 0,
      "final": {"journal_entry_id": entry_id, "operation_type": operation["operation_type"], "journal_entry_ids": list(posted)},
      "outcome": "accepted",
      "actor_type": actor.type if actor else "user",
      "resolved_by": str(decision.user_id),
      "rule_version": None,
      "policy_version": policy.policy_version,
      "confidence_band": policy.band,
      "input_hash": input_hash,
      "checks": None,
      **trace_id_column(trace_id),
      **agent_reason_column(agent_reason),
    }
    for entry_id in entries
  ]


async def _posted_since(session: AsyncSession, company_id: UUID | str, ids: list[str], since: str) -> list[str]:
  rows = await db.rows(
    session,
    """
    SELECT id FROM journal_entries
     WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND id = ANY (CAST(CAST(:ids AS text[]) AS uuid[]))
       AND committed_at >= CAST(CAST(:since AS text) AS timestamptz)
    """,
    {"c": str(company_id), "ids": ids, "since": since},
  )
  posted = {row["id"] for row in rows}
  return [id_ for id_ in ids if id_ in posted]


async def _recorded_entries(session: AsyncSession, company_id: UUID | str, operation_id: str, only_operation_rows: bool) -> set[str]:
  """The vouchers already recorded for this operation; under a grant only the operation rows count."""
  kind = " AND kind = 'operation'" if only_operation_rows else ""
  rows = await db.rows(
    session,
    f"""
    SELECT final->>'journal_entry_id' AS journal_entry_id FROM suggestion_log
     WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND pending_operation_id = CAST(CAST(:op AS text) AS uuid){kind}
    """,
    {"c": str(company_id), "op": operation_id},
  )
  return {row["journal_entry_id"] for row in rows if row["journal_entry_id"]}


async def _insert(session: AsyncSession, rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
  columns = list(rows[0])
  values = ", ".join(f"CAST(:{name} AS jsonb)" if name in _JSON_COLUMNS else f":{name}" for name in columns)

  async def write() -> None:
    for row in rows:
      given = {name: js_stringify(to_js_value(value)) if name in _JSON_COLUMNS else value for name, value in row.items()}
      await db.execute(session, f"INSERT INTO suggestion_log ({', '.join(columns)}) VALUES ({values})", given)

  _, error = await db.attempt(session, write)
  return {"error": database_error_fields(error) if error is not None else None}


async def record_operation_decision(session: AsyncSession, decision: OperationDecision) -> int:
  """recordOperationDecision: one receipt per voucher the approval posted that no row records yet. Returns how many were written."""
  if not decision.claimed_at:
    return 0
  operation = decision.operation
  try:
    async with session.begin_nested():
      named = entry_ids_named_in(decision.result_data)
      if not named:
        return 0
      posted = await _posted_since(session, decision.company_id, named, decision.claimed_at)
      if not posted:
        return 0
      recorded = await _recorded_entries(session, decision.company_id, str(operation["id"]), decision.grant is not None)
      entries = [id_ for id_ in posted if id_ not in recorded]
      if not entries:
        return 0

      async def write(trace_id: str | None) -> dict[str, Any]:
        return await write_with_agent_reason(
          operation.get("agent_reason"),
          lambda reason: _insert(session, build_operation_decision_rows(decision, entries, posted, reason, trace_id)),
        )

      written = await write_with_trace_id(write)
      if written["error"] is not None:
        raise RuntimeError(written["error"]["message"])
      return len(entries)
  except Exception as err:
    log.error(  # noqa: TRY400
      "failed to record the staged operation decision (commit unaffected)",
      companyId=str(decision.company_id),
      pendingOperationId=str(operation["id"]),
      operationType=operation["operation_type"],
      error=str(err),
    )
    return 0
