"""Confirming the opening balance review an SIE import raises on the year after the one it changed (port of
src/lib/import/opening-balance/review.ts, with the acknowledge_sie_opening_balance_review RPC).

The review (fiscal_periods.opening_balance_review_*, set by flag_sie_next_period_review) says the year's ingående balanser were
not changed automatically, and someone confirms they still hold. The confirmation is metadata: it clears the review and records
who and when in audit_log; no verifikat changes.

One definition for every door: the review dialog's route (/bookkeeping/fiscal-periods/{id}/opening-balance-review) and the staged
operation imports.opening-balance-review.acknowledge (MCP).

Like the dialog, the confirmation does not require the IB to equal the year before's UB. The dry run compares them per
balance-sheet account with validate_balance_continuity (the one IB/UB check, also the year-end's) so the agent and the approver
see every difference before the approval."""

import re
from collections.abc import Mapping
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.service import require_company_admin
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.journal_rpc import RpcError, as_rpc_error
from api.bookkeeping.rows import pg_error_code, pg_row
from api.reports.continuity_check import validate_balance_continuity
from api.sie import service
from api.sie.job_admission import is_administrator, lock_company, locked_period
from api.sie.job_rpc import Id, as_json, authorize, uid

_ADMIN_MESSAGE_SV: Final = "Endast ägare och administratörer kan bekräfta granskningen."
_ADMIN_MESSAGE_EN: Final = "Only owners and administrators can confirm the review."


@as_rpc_error
async def acknowledge_sie_opening_balance_review(
  session: AsyncSession, company_id: Id, period_id: Id, actor: Id, review_token: Id | None, expected_entry_id: Id | None
) -> None:
  """`acknowledge_sie_opening_balance_review` (db_objects: import_export, python_service): clear the year's open review and log
  who confirmed it, against the exact review and IB verifikat that were read."""
  company, period, person = uid(company_id), uid(period_id), uid(actor)
  await authorize(session, company, person)
  if not await is_administrator(session, company, person):
    raise RpcError("Opening balance review requires owner or administrator", "42501")
  await lock_company(session, company)
  year = await locked_period(session, company, period)
  if year is None:
    raise RpcError("Fiscal period not found", "P0002")
  unfinished = text("SELECT 1 FROM sie_imports WHERE company_id = :c AND job_state NOT IN ('completed', 'undone', 'failed') LIMIT 1")
  if year["import_hold"] is not None or (await session.execute(unfinished, {"c": company})).first() is not None:
    raise RpcError("SIE import is unfinished: review after it completes", "55000")
  expected = None if expected_entry_id is None else uid(expected_entry_id)
  if review_token is None or year["opening_balance_review_token"] != uid(review_token) or year["opening_balance_entry_id"] != expected:
    raise RpcError("Opening balance review changed; reload before confirming", "55000")

  observed = {
    "importId": year["opening_balance_review_import_id"],
    "reviewToken": uid(review_token),
    "observedEntryId": year["opening_balance_review_entry_id"],
    "reason": year["opening_balance_review_reason"],
  }
  await session.execute(
    text("""
      INSERT INTO audit_log (user_id, company_id, actor_id, actor_type, action, table_name, record_id, old_state, new_state, description)
      VALUES (:a, :c, :a, 'user', 'UPDATE', 'fiscal_periods', :p, CAST(:observed AS jsonb),
              jsonb_build_object('reviewedEntryId', CAST(:e AS uuid), 'reviewedAt', clock_timestamp()),
              'Manual review of adjacent-year opening balance confirmed')
    """),
    {"a": person, "c": company, "p": period, "observed": as_json(observed), "e": expected},
  )
  await session.execute(
    text("""
      UPDATE fiscal_periods SET opening_balance_review_import_id = NULL, opening_balance_review_token = NULL,
             opening_balance_review_entry_id = NULL, opening_balance_review_reason = NULL
       WHERE id = :p AND company_id = :c
    """),
    {"p": period, "c": company},
  )


def _failure(code: str, period_id: str, name: str | None = None) -> OperationOutcome:
  details = {"fiscal_period_id": period_id} if name is None else {"fiscal_period_id": period_id, "period_name": name}
  return OperationOutcome(ok=False, code=code, details=details)


def _rpc_refusal(error: Exception, period_id: str) -> OperationOutcome | None:
  """The RPC's refusals: 42501 not owner or admin, P0002 no such year in the company, 55000 an import still running or a review
  that changed since it was read. Anything else is not a refusal and is raised for the door to classify."""
  match pg_error_code(error) if isinstance(error, DBAPIError) else getattr(error, "sqlstate", None):
    case "42501":
      details = {"required_roles": ["owner", "admin"]}
      return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=_ADMIN_MESSAGE_SV, message_en=_ADMIN_MESSAGE_EN, details=details)
    case "P0002":
      return _failure("OB_PERIOD_NOT_FOUND", period_id)
    case "55000" if re.search("unfinished", str(error), re.IGNORECASE):
      return _failure("OB_REVIEW_IMPORT_RUNNING", period_id)
    case "55000" | "40001" | "55P03":
      return _failure("OB_REVIEW_CHANGED", period_id)
  return None


_PERIOD = text("""
  SELECT id, name, opening_balance_entry_id, opening_balance_review_token, opening_balance_review_reason, opening_balance_review_import_id
    FROM fiscal_periods WHERE id = CAST(CAST(:p AS text) AS uuid) AND company_id = :c
""")


async def acknowledge_opening_balance_review(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """acknowledgeOpeningBalanceReview: confirm the year's open review, or on a dry run preview it: the review it would clear and
  how the year's IB compares with the year before's UB.

  `input_`: `fiscal_period_id`, and what the caller saw: `review_token` (left out takes the year's open review) and
  `opening_balance_entry_id` (None: the year has none; left out takes the year's current one). One that no longer matches the year
  is refused as OB_REVIEW_CHANGED, so a commit holds to what was reviewed."""
  found = (await ctx.session.execute(_PERIOD, {"p": str(input_["fiscal_period_id"]), "c": ctx.company_id})).mappings().one_or_none()
  if found is None:
    return _failure("OB_PERIOD_NOT_FOUND", str(input_["fiscal_period_id"]))
  period = pg_row(found)
  period_id, name = period["id"], period["name"]
  token, entry_id = period["opening_balance_review_token"], period["opening_balance_entry_id"]
  if not token:
    return _failure("OB_REVIEW_NOT_PENDING", period_id, name)
  if input_.get("review_token", token) != token or input_.get("opening_balance_entry_id", entry_id) != entry_id:
    return _failure("OB_REVIEW_CHANGED", period_id, name)

  if dry_run:
    # The RPC refuses a member at the commit; the preview refuses first, so an agent's proposal that could never be approved is
    # not staged.
    denied = await require_company_admin(ctx.session, ctx.user_id, ctx.company_id, _ADMIN_MESSAGE_SV)
    if denied is not None:
      return OperationOutcome(ok=False, code=denied.code, details=denied.details, message_sv=denied.message_sv, message_en=_ADMIN_MESSAGE_EN)
    continuity = await validate_balance_continuity(ctx.session, ctx.company_id, period_id)
    preview = {
      "fiscal_period_id": period_id,
      "period_name": name,
      "review_token": token,
      "opening_balance_entry_id": entry_id,
      # 'import': a completed import of the year before; 'undo': its undo.
      "review_reason": period["opening_balance_review_reason"],
      "sie_import_id": period["opening_balance_review_import_id"],
      "previous_period_name": continuity["previous_period_name"],
      "ib_matches_previous_ub": continuity["valid"],
      "checked_accounts": continuity["checked_accounts"],
      "discrepancies": continuity["discrepancies"],
    }
    return OperationOutcome(ok=True, dry_run=True, preview=preview)

  try:
    await service.acknowledge_sie_opening_balance_review(ctx.session, ctx.company_id, UUID(period_id), ctx.user_id, token, entry_id)
  except Exception as error:
    refusal = _rpc_refusal(error, period_id)
    if refusal is None:
      raise
    return refusal
  return OperationOutcome(ok=True, data={"fiscal_period_id": period_id, "period_name": name, "reviewed": True})
