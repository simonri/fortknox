"""One bank row, one open proposal (port of src/lib/pending-operations/transaction-claims.ts).

A staged categorize_transaction or bulk_book_transactions claims the bank rows it would book until it is approved, rejected or expires, so
an agent that stages the same rows again cannot put a second approvable card for one affärshändelse in the queue. Every staging door asks
check_transaction_claims before it inserts:

- clear: no open operation names any of the rows.
- replay: the only open claim is a pending operation of the same type with exactly these params. It is answered as the staging.
- supersede: every open claim is a pending proposal by the same stager whose rows the new proposal all covers. The new one is staged and
  the older ones are rejected as superseded.
- claimed: anything else (another stager's, an older proposal with rows the new one leaves out, one being approved right now). Refused with
  TRANSACTION_ALREADY_STAGED, naming the operations.

force and allow_duplicate change none of this: they dismiss an already booked twin. Not a database constraint: two stagings in the same
instant can both pass, and the commit's booked-row refusal keeps that from booking twice.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.pending.reject import reject_pending_operations
from api.common.js_json import js_stringify, json_parse, to_js_value
from api.common.refusal import coded_refusal
from api.idempotency.service import hash_request
from api.operations.types import OperationOutcome
from api.reconciliation import db

log = structlog.get_logger("pending-operations/transaction-claims")

TRANSACTION_ALREADY_STAGED: Final = "TRANSACTION_ALREADY_STAGED"

# An operation that books bank rows and is still open: awaiting approval, or being approved right now.
_OPEN_CLAIMS: Final = """company_id = CAST(:company_id AS uuid) AND status IN ('pending', 'committing')
       AND operation_type IN ('categorize_transaction', 'bulk_book_transactions')"""


def claimed_transaction_ids(operation_type: str, params: Mapping[str, Any] | None) -> list[str]:
  """The bank rows an operation of this type would book; empty for every other type."""
  if not params:
    return []
  if operation_type == "categorize_transaction":
    ids: Any = [params.get("transaction_id")]
  elif operation_type == "bulk_book_transactions":
    ids = params.get("tx_ids")
  else:
    return []
  return [id_ for id_ in ids if isinstance(id_, str) and id_] if isinstance(ids, list) else []


@dataclass(frozen=True, slots=True)
class Stager:
  """Who stages, as pending_operations records it: the row's user, its actor_type, and its actor_id (the key; None for a person in the
  app)."""

  user_id: str
  actor_type: str
  actor_id: str | None

  def staged(self, operation: Mapping[str, Any]) -> bool:
    if operation["user_id"] != self.user_id:
      return False
    # A key is its id: an OAuth key's open proposals from before it staged as mcp_oauth carry api_key, and are still its own.
    if self.actor_id:
      return operation["actor_id"] == self.actor_id
    return operation["actor_type"] == self.actor_type and operation["actor_id"] is None


@dataclass(frozen=True, slots=True)
class TransactionClaimCheck:
  kind: Literal["clear", "replay", "supersede", "claimed"]
  operations: Sequence[dict[str, Any]] = ()
  """replay: the one pending operation; supersede: those to reject, oldest first."""
  claims: Sequence[dict[str, Any]] = ()
  """claimed: {operation_id, operation_type, status, created_at, transaction_ids: the rows both name}, oldest first."""


_CLEAR = TransactionClaimCheck("clear")


async def check_transaction_claims(
  session: AsyncSession, company_id: UUID | str, operation_type: str, params: Mapping[str, Any], stager: Stager
) -> TransactionClaimCheck:
  """checkTransactionClaims: what staging `params` would meet in the company's open operations. Reads nothing for a type that books no bank
  row. A failed read raises: staging blind would bring the double card back."""
  wanted = set(claimed_transaction_ids(operation_type, params))
  if not wanted:
    return _CLEAR

  open_ = await db.rows(session, f"SELECT * FROM pending_operations WHERE {_OPEN_CLAIMS} ORDER BY created_at, id", {"company_id": str(company_id)})
  claiming = [(operation, claimed_transaction_ids(operation["operation_type"], operation["params"])) for operation in open_]
  claiming = [(operation, rows) for operation, rows in claiming if wanted.intersection(rows)]
  if not claiming:
    return _CLEAR

  if len(claiming) == 1:
    only = claiming[0][0]
    # The stored params went through JSON; so does the comparison.
    sent = json_parse(js_stringify(to_js_value(params)))
    if only["status"] == "pending" and only["operation_type"] == operation_type and hash_request(only["params"]) == hash_request(sent):
      return TransactionClaimCheck("replay", operations=[only])

  if all(operation["status"] == "pending" and stager.staged(operation) and wanted.issuperset(rows) for operation, rows in claiming):
    return TransactionClaimCheck("supersede", operations=[operation for operation, _ in claiming])

  return TransactionClaimCheck(
    "claimed",
    claims=[
      {
        "operation_id": operation["id"],
        "operation_type": operation["operation_type"],
        "status": operation["status"],
        "created_at": operation["created_at"],
        "transaction_ids": [id_ for id_ in rows if id_ in wanted],
      }
      for operation, rows in claiming
    ],
  )


async def open_transaction_claims(session: AsyncSession, company_id: UUID | str, transaction_ids: Sequence[str]) -> dict[str, str]:
  """openTransactionClaims: the open proposal that holds each of these bank rows, for a list that shows it beside the row. The older of
  two. A failed read raises: a row listed without its proposal reads as free."""
  wanted = set(transaction_ids)
  if not wanted:
    return {}
  open_ = await db.rows(
    session,
    f"SELECT id, operation_type, params FROM pending_operations WHERE {_OPEN_CLAIMS} ORDER BY created_at, id",
    {"company_id": str(company_id)},
  )
  claims: dict[str, str] = {}
  for operation in open_:
    for transaction_id in claimed_transaction_ids(operation["operation_type"], operation["params"]):
      if transaction_id in wanted:
        claims.setdefault(transaction_id, operation["id"])
  return claims


async def supersede_transaction_claims(
  session: AsyncSession,
  company_id: UUID | str,
  operations: Sequence[Mapping[str, Any]],
  *,
  operation_id: str,
  stager: Stager,
  actor_label: str | None = None,
  channel: Literal["mcp", "api"],
) -> list[str]:
  """supersedeTransactionClaims: reject the proposals `operation_id` replaced, through the one reject path. Answers the ids rejected: one
  approved in between stays as it is. Never raises: the new operation is staged, and an old one left pending is harmless."""
  if not operations:
    return []
  ids = [operation["id"] for operation in operations]
  actor = {
    "userId": stager.user_id,
    "type": stager.actor_type,
    **({"id": stager.actor_id} if stager.actor_id else {}),
    **({"label": actor_label} if actor_label else {}),
  }
  try:
    result = await reject_pending_operations(
      session,
      {
        "companyId": company_id,
        "ids": ids,
        "category": "superseded",
        "reason": f"Ersatt av ett nyare förslag för samma banktransaktioner ({operation_id}).",
        "actor": actor,
        "channel": channel,
      },
    )
  except Exception as err:
    log.warning("superseded proposals not rejected", companyId=str(company_id), ids=ids, error=str(err))
    return []
  if not result["ok"]:
    log.warning("superseded proposals not rejected", companyId=str(company_id), ids=ids, stage=result["stage"], error=result["error"]["message"])
    return []
  rejected = [outcome["id"] for outcome in result["outcomes"] if outcome["outcome"] == "rejected"]
  if len(rejected) < len(ids):
    log.warning("some superseded proposals were resolved meanwhile", companyId=str(company_id), ids=ids, rejected=rejected)
  return rejected


def _claim_sentence(claims: Sequence[Mapping[str, Any]]) -> str:
  return "; ".join(
    f"pending_operation {claim['operation_id']} ({claim['operation_type']}, {claim['status']}, staged {claim['created_at']}) "
    + f"already holds transaction {', '.join(claim['transaction_ids'])}"
    for claim in claims
  )


def transaction_already_staged_refusal(claims: Sequence[Mapping[str, Any]]) -> Exception:
  """transactionAlreadyStagedRefusal: as the MCP door raises it, the operations in `details`."""
  ids = ", ".join(claim["operation_id"] for claim in claims)
  message = (
    f"Not staged: {_claim_sentence(claims)}. A bank row is in one proposal at a time, and force/allow_duplicate do not change that "
    + "(they only override a twin that is already booked). Your own pending proposal is replaced automatically only when the new one "
    + "covers all of its rows; this one is not (another stager, rows yours leaves out, or an approval running now). If that proposal is "
    + "right, it is approved as it stands. If yours should replace it, have it rejected first, then stage again."
  )
  error = coded_refusal(
    TRANSACTION_ALREADY_STAGED,
    message,
    {
      "description": f"Approve or reject {ids} first: gnubok_approve_pending_operation / gnubok_reject_pending_operation when this key has "
      + "the pending_operations:approve scope, otherwise the person does it in Fortknox under Att göra (/pending). Stage again only after that.",
    },
  )
  error.details = {"pending_operations": list(claims)}  # type: ignore[attr-defined]
  return error


def transaction_already_staged_failure(claims: Sequence[Mapping[str, Any]]) -> OperationOutcome:
  """transactionAlreadyStagedFailure: as an operation outcome, for the v1 stage mode."""
  return OperationOutcome(ok=False, code=TRANSACTION_ALREADY_STAGED, details={"pending_operations": list(claims)})
