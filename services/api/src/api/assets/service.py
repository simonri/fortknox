"""Asset register services: the two asset-row-locked RPCs assets owns (db_objects assets, python_service), ported by
assets.tests.01 and brought to their f55bc8614 bodies by assets.delta.01 (migrations 20261031200101 and 20261031200301):

- `commit_asset_depreciation` posts a planenlig avskrivning voucher and writes its depreciation_schedules link in one
  transaction, under the asset row lock. Only api.bookkeeping.engine.create_asset_depreciation_entry calls it (PLAN
  4.3); voucher numbering is api.bookkeeping.journal_rpc.commit_journal_entry's, as the SQL delegated it.
- `delete_never_posted_asset` deletes an asset that never reached the books, deciding under the same row lock, so the
  two serialise against each other (and against commit_asset_disposal).

They run in the caller's transaction, each in a savepoint: the function applies whole or not at all, as the RPC ran as
one statement. A refusal raises api.bookkeeping.journal_rpc.RpcError with the SQL's message and SQLSTATE.

Accounted's guards keyed on the caller's JWT role map onto the session's acting user (DBContext.user_id), as the other
ported RPCs do: with a user in the DB context the checks an end user met apply; a backend session without one is the
trusted server path (the service role).
"""

from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import journal_rpc
from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.db import current_db_context
from api.common.port_stub import PortStub
from api.companies.permissions import caller_can_write_company, is_company_member

# abs(v_draft_debit - p_planned_depreciation) > 0.005: the register records what the voucher books.
_AMOUNT_TOLERANCE = Decimal("0.005")

type DeleteNeverPostedOutcome = Literal["deleted", "not_found", "disposed", "depreciation_posted"]


def _numeric(value: Decimal | float | int | str) -> Decimal:
  """A numeric parameter as Postgres read it (`$n::numeric` of the JS number)."""
  return value if isinstance(value, Decimal) else Decimal(str(value))


def _date(value: date | str | None) -> date | None:
  if value is None or isinstance(value, date):
    return value
  return date.fromisoformat(value)


def _context_user(session: AsyncSession) -> UUID | None:
  ctx = current_db_context(session)
  return ctx.user_id if ctx is not None else None


async def commit_asset_depreciation(
  session: AsyncSession,
  company_id: UUID | str,
  asset_id: str,
  entry_id: str,
  fiscal_period_id: str,
  planned_depreciation: Decimal | float | int,
  expected_opening_amount: Decimal | float | int,
  expected_opening_date: str | date | None,
  components: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
  """The `commit_asset_depreciation(p_company_id, p_asset_id, p_entry_id, p_fiscal_period_id, p_planned_depreciation,
  p_expected_opening_amount, p_expected_opening_date, p_actor_type, p_actor_label, p_components)` RPC: under the asset
  row lock, commit the year_end depreciation draft through commit_journal_entry and write its depreciation_schedules
  link, in one transaction. The opening snapshot is required (0 and None for an asset without a migrated opening).
  `components` is the split of a K3 component asset, [{component_id, amount, expected_opening_amount,
  expected_opening_date}], stored in depreciation_schedule_components.

  The actor is the run_with_actor() scope (api.bookkeeping.actor_context), which commit_journal_entry reads. Returns
  the RPC's rows [{voucher_number, schedule_id}]. Refusals, as RpcError with the SQL's SQLSTATE: 42501 the caller may
  not write to the company, 23514 a non-positive amount or one the draft does not book, P0002 the asset is gone,
  PT409 'ASSET_OPENING_CHANGED' or 'ASSET_COMPONENTS_CHANGED', 22023 an invalid split or no year_end draft of this
  company and period, 23505 the (asset, period) is already posted."""
  try:
    async with session.begin_nested():
      return await _commit_asset_depreciation(
        session,
        str(company_id),
        str(asset_id),
        str(entry_id),
        str(fiscal_period_id),
        _numeric(planned_depreciation),
        _numeric(expected_opening_amount),
        _date(expected_opening_date),
        components,
      )
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def _commit_asset_depreciation(
  session: AsyncSession,
  company_id: str,
  asset_id: str,
  entry_id: str,
  fiscal_period_id: str,
  planned: Decimal,
  expected_opening_amount: Decimal,
  expected_opening_date: date | None,
  components: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
  # Same guard as commit_asset_disposal: an end user must be a member who may write.
  if _context_user(session) is not None and not await caller_can_write_company(session, UUID(company_id)):
    raise RpcError(f"unauthorized asset depreciation for company {company_id}", "42501")

  if planned <= 0:
    raise RpcError("Planned depreciation must be positive", "23514")

  # The asset row lock is what post-versus-delete serialises on: delete_never_posted_asset takes the same lock before
  # it decides. A delete that won the race leaves no row here, and no voucher is posted.
  await session.execute(text("SELECT public.lock_cash_account_company(:c)"), {"c": company_id})

  asset = (
    (
      await session.execute(
        text("""
          SELECT user_id, opening_accumulated_depreciation, opening_depreciation_date FROM assets
           WHERE id = CAST(:a AS uuid) AND company_id = :c
           FOR UPDATE
        """),
        {"a": asset_id, "c": company_id},
      )
    )
    .mappings()
    .one_or_none()
  )
  if asset is None:
    raise RpcError(f"Asset not found: {asset_id}", "P0002")

  # The proposal was calculated before this transaction. Refuse a stale opening snapshot under the same row lock used
  # by opening updates (IS DISTINCT FROM: numeric equality, NULL-safe on the date).
  if asset["opening_accumulated_depreciation"] != expected_opening_amount or asset["opening_depreciation_date"] != expected_opening_date:
    raise RpcError("ASSET_OPENING_CHANGED", "PT409")

  # The same for the component split: it must cover the active components as they stand under the lock and sum to the
  # voucher.
  split = await journal_rpc.check_asset_component_split(session, asset_id, components, planned)

  # Pin what this RPC can post: a year_end draft of this company and period.
  entry_user_id = (
    await session.execute(
      text("""
        SELECT user_id FROM journal_entries
         WHERE id = CAST(:e AS uuid) AND company_id = :c AND fiscal_period_id = CAST(:fp AS uuid)
           AND status = 'draft' AND source_type = 'year_end'
         FOR UPDATE
      """),
      {"e": entry_id, "c": company_id, "fp": fiscal_period_id},
    )
  ).one_or_none()
  # 22023, not P0002: a missing ASSET is an expected outcome of a concurrent delete that the caller skips, while a bad
  # draft is a caller bug.
  if entry_user_id is None:
    raise RpcError(f"Valid depreciation draft not found: {entry_id}", "22023")

  # The RPC is independently callable, so the amount the register records must be the amount the voucher books.
  # As text: the message prints both numerics as Postgres does (20000.00, not 2E+4).
  draft_debit = (
    await session.execute(
      text("SELECT coalesce(sum(debit_amount), 0)::text FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid)"), {"e": entry_id}
    )
  ).scalar_one()
  if abs(Decimal(draft_debit) - planned) > _AMOUNT_TOLERANCE:
    raise RpcError(f"Planned depreciation {planned:f} does not match the draft voucher total {draft_debit}", "23514")

  schedule = (
    await session.execute(
      text("""
        SELECT id, journal_entry_id FROM depreciation_schedules
         WHERE asset_id = CAST(:a AS uuid) AND fiscal_period_id = CAST(:fp AS uuid)
         FOR UPDATE
      """),
      {"a": asset_id, "fp": fiscal_period_id},
    )
  ).one_or_none()
  # unique_violation on purpose: it IS the (asset_id, fiscal_period_id) invariant, met one step earlier than the
  # constraint would meet it.
  if schedule is not None and schedule[1] is not None:
    raise RpcError(f"Depreciation is already posted for asset {asset_id} in this fiscal period", "23505")

  # An unposted proposal adopted below (a fresh one, or one released by the storno of its voucher) drops the split it
  # carried while still unposted.
  if schedule is not None:
    await session.execute(text("DELETE FROM depreciation_schedule_components WHERE schedule_id = :id"), {"id": schedule[0]})

  # Voucher first, link second, inside one transaction: a failure at the link step takes the voucher commit (and its
  # sequence increment) down with it.
  committed = await journal_rpc.commit_journal_entry(session, company_id, entry_id)

  if schedule is not None:
    schedule_id = schedule[0]
    await session.execute(
      text("UPDATE depreciation_schedules SET planned_depreciation = :p, journal_entry_id = CAST(:e AS uuid), posted_at = now() WHERE id = :id"),
      {"p": planned, "e": entry_id, "id": schedule_id},
    )
  else:
    schedule_id = (
      await session.execute(
        text("""
          INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at)
          VALUES (:u, :c, CAST(:a AS uuid), CAST(:fp AS uuid), :p, CAST(:e AS uuid), now())
          RETURNING id
        """),
        {"u": entry_user_id[0] or asset["user_id"], "c": company_id, "a": asset_id, "fp": fiscal_period_id, "p": planned, "e": entry_id},
      )
    ).scalar_one()

  if split:
    await session.execute(
      text("""
        INSERT INTO depreciation_schedule_components (schedule_id, component_id, company_id, amount)
        VALUES (:s, CAST(:component AS uuid), :c, :amount)
      """),
      [{"s": schedule_id, "component": component_id, "c": company_id, "amount": amount} for component_id, amount in split],
    )

  return [{"voucher_number": committed["voucher_number"], "schedule_id": schedule_id}]


async def delete_never_posted_asset(session: AsyncSession, company_id: UUID | str, asset_id: UUID | str) -> DeleteNeverPostedOutcome:
  """The `delete_never_posted_asset(p_company_id, p_asset_id)` RPC: delete an asset that never reached the books,
  together with its unposted depreciation_schedules drafts, deciding under the asset row lock so it serialises with
  commit_asset_depreciation and commit_asset_disposal. Returns 'deleted', 'not_found', 'disposed' or
  'depreciation_posted'.

  The SQL ran as the caller (SECURITY INVOKER, RLS on): a signed-in user who is not a member of the company sees no
  asset, so the answer is 'not_found'; a member's DELETEs still meet the kept writer-role and posted-row triggers."""
  c = str(company_id)
  user_id = _context_user(session)
  if user_id is not None and not await is_company_member(session, UUID(c), user_id):
    return "not_found"
  try:
    async with session.begin_nested():
      return await _delete_never_posted_asset(session, c, str(asset_id))
  except DBAPIError as e:
    raise RpcError(pg_error_message(e), pg_error_code(e) or "P0001") from e


async def _delete_never_posted_asset(session: AsyncSession, company_id: str, asset_id: str) -> DeleteNeverPostedOutcome:
  asset = (
    await session.execute(
      text("SELECT disposed_at, disposal_journal_entry_id FROM assets WHERE id = CAST(:a AS uuid) AND company_id = :c FOR UPDATE"),
      {"a": asset_id, "c": company_id},
    )
  ).one_or_none()
  if asset is None:
    return "not_found"
  if asset[0] is not None or asset[1] is not None:
    return "disposed"

  # Read AFTER the lock is held. A posting that was in flight has committed by now and its link is visible; one that
  # starts later waits on the lock.
  # A component replacement (K3 17.21A) and a nedskrivning posted a voucher too.
  posted = (
    await session.execute(
      text("""
        SELECT EXISTS (
          SELECT 1 FROM depreciation_schedules
           WHERE company_id = :c AND asset_id = CAST(:a AS uuid) AND journal_entry_id IS NOT NULL
        ) OR EXISTS (
          SELECT 1 FROM asset_components
           WHERE company_id = :c AND asset_id = CAST(:a AS uuid) AND derecognition_journal_entry_id IS NOT NULL
        ) OR EXISTS (
          SELECT 1 FROM asset_value_adjustments WHERE company_id = :c AND asset_id = CAST(:a AS uuid)
        )
      """),
      {"a": asset_id, "c": company_id},
    )
  ).scalar_one()
  if posted:
    return "depreciation_posted"

  await session.execute(
    text("DELETE FROM depreciation_schedules WHERE company_id = :c AND asset_id = CAST(:a AS uuid) AND journal_entry_id IS NULL"),
    {"a": asset_id, "c": company_id},
  )
  await session.execute(text("DELETE FROM assets WHERE id = CAST(:a AS uuid) AND company_id = :c"), {"a": asset_id, "c": company_id})
  return "deleted"


async def split_asset_at_k3_transition(session: AsyncSession, company_id: UUID | str, asset_id: UUID | str, components: list[dict[str, Any]]) -> None:
  """The `split_asset_at_k3_transition(p_company_id, p_asset_id, p_components)` RPC (20261031201101_k3_transition):
  divide a plain asset into components at the started K3 transition (BFNAR 2012:1 35.18), or undo the split with an
  empty list. Refusals as RpcError PT409 with the code as the message (K3_TRANSITION_NOT_STARTED,
  K3_TRANSITION_COMMITTED, ASSET_NOT_SPLITTABLE, ASSET_ACQUIRED_UNDER_K3, LATER_DEPRECIATION_POSTED,
  ASSET_COMPONENTS_CHANGED). Stub (PLAN 4.10), needed by platform.tests.08 (tests/pg/k3-transition)."""
  raise PortStub("function:split_asset_at_k3_transition")
