"""Asset register services: the asset-row-locked RPCs assets owns (db_objects assets, python_service):

- `commit_asset_depreciation` posts a planenlig avskrivning voucher and writes its depreciation_schedules link in one
  transaction, under the asset row lock. Only api.bookkeeping.engine.create_asset_depreciation_entry calls it (PLAN
  4.3); voucher numbering is api.bookkeeping.journal_rpc.commit_journal_entry's, as the SQL delegated it.
- `delete_never_posted_asset` deletes an asset that never reached the books, deciding under the same row lock, so the
  two serialise against each other (and against commit_asset_disposal).
- `split_asset_at_k3_transition` divides a plain asset into components at the K3 transition, or undoes that split.
- `set_asset_own_development` marks an asset on 101x as the company's own development (K3 18.7).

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
from api.bookkeeping.journal_rpc import RpcError, as_rpc_error
from api.bookkeeping.posting_rpc import json_parameter, require_writer
from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.common.db import ActorType, DBContext, current_db_context, sanctioned, set_session_context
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


_INVALID_SPLIT_COMPONENT = text("""
  SELECT EXISTS (
    SELECT 1 FROM jsonb_array_elements(CAST(:components AS jsonb)) AS e(v)
     WHERE jsonb_typeof(e.v) <> 'object'
        OR length(btrim(coalesce(e.v ->> 'name', ''))) = 0
        OR length(e.v ->> 'name') > 200
        OR jsonb_typeof(e.v -> 'cost') <> 'number'
        OR jsonb_typeof(e.v -> 'salvage_value') <> 'number'
        OR jsonb_typeof(e.v -> 'opening_accumulated_depreciation') <> 'number'
        OR coalesce(jsonb_typeof(e.v -> 'useful_life_months'), 'null') NOT IN ('number', 'null')
  )
""")

_SPLIT_ASSET = text("""
  SELECT id, user_id, category, acquisition_date, disposed_at, acquisition_cost, salvage_value, depreciation_start_date,
         coalesce(opening_accumulated_depreciation, 0) AS opening_accumulated_depreciation, opening_depreciation_date
    FROM assets WHERE id = CAST(:a AS uuid) AND company_id = CAST(:c AS uuid)
     FOR UPDATE
""")

# The figures the components must hold: the asset's cost, and its opening plus what is posted on it.
_SPLIT_TOTALS = text("""
  SELECT coalesce(sum((e.v ->> 'cost')::numeric), 0) AS cost,
         coalesce(sum((e.v ->> 'opening_accumulated_depreciation')::numeric), 0) AS opening,
         round(CAST(:opening AS numeric) + (
           SELECT coalesce(sum(planned_depreciation), 0) FROM depreciation_schedules
            WHERE asset_id = CAST(:a AS uuid) AND journal_entry_id IS NOT NULL
         ), 2) AS carried
    FROM jsonb_array_elements(CAST(:components AS jsonb)) AS e(v)
""")


@as_rpc_error
async def split_asset_at_k3_transition(session: AsyncSession, company_id: UUID | str, asset_id: UUID | str, components: list[dict[str, Any]]) -> None:
  """The `split_asset_at_k3_transition(p_company_id, p_asset_id, p_components)` RPC (20261031201101_k3_transition):
  divide a plain asset into components at the started K3 transition (BFNAR 2012:1 35.18), or undo the split with an
  empty list. Each component is {name, cost, useful_life_months, salvage_value, opening_accumulated_depreciation}; the
  accumulated depreciation at the transition is carried into their openings, stated the day before.

  Refusals as RpcError: 42501 the caller may not write to the company, 22023 an invalid component list, 23514 a closed
  or locked transition year, P0002 the asset is gone, and PT409 with the code as the message
  (K3_TRANSITION_NOT_STARTED, K3_TRANSITION_COMMITTED, ASSET_DISPOSED, ASSET_NOT_SPLITTABLE, ASSET_ACQUIRED_UNDER_K3,
  LATER_DEPRECIATION_POSTED, ASSET_IMPAIRED, TRANSITION_SPLIT_IN_USE, ASSET_HAS_COMPONENTS, ASSET_COMPONENTS_CHANGED)."""
  c, a = str(company_id), str(asset_id)
  await require_writer(session, c, "K3 transition split")

  if not isinstance(components, list):
    raise RpcError("Components must be an array", "22023")
  payload = json_parameter(components)
  if (await session.execute(_INVALID_SPLIT_COMPONENT, {"components": payload})).scalar_one():
    raise RpcError("Invalid component", "22023")

  transition = (
    await session.execute(
      text("""
        SELECT id, fiscal_period_id, public.k3_transition_is_committed(journal_entry_id, committed_at) AS committed
          FROM k3_transitions WHERE company_id = CAST(:c AS uuid) FOR UPDATE
      """),
      {"c": c},
    )
  ).one_or_none()
  if transition is None:
    raise RpcError("K3_TRANSITION_NOT_STARTED", "PT409")
  if transition.committed:
    raise RpcError("K3_TRANSITION_COMMITTED", "PT409")

  period = (
    await session.execute(text("SELECT period_start, is_closed, locked_at FROM fiscal_periods WHERE id = :fp"), {"fp": transition.fiscal_period_id})
  ).one()
  if period.is_closed or period.locked_at is not None:
    raise RpcError("Cannot split at the K3 transition in a locked or closed fiscal period", "23514")
  lock_date = (
    await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": c})
  ).scalar_one_or_none()
  if lock_date is not None and period.period_start <= lock_date:
    raise RpcError(f"Bookkeeping is locked through {lock_date.isoformat()}", "23514")

  asset = (await session.execute(_SPLIT_ASSET, {"a": a, "c": c})).one_or_none()
  if asset is None:
    raise RpcError(f"Asset not found: {a}", "P0002")
  if asset.disposed_at is not None:
    raise RpcError("ASSET_DISPOSED", "PT409")
  # 17.4 is about materiella anläggningstillgångar, and mark is never depreciated; an asset acquired in a K3 year is
  # split the ordinary way.
  if asset.category in ("immaterial", "land"):
    raise RpcError("ASSET_NOT_SPLITTABLE", "PT409")
  if asset.acquisition_date >= period.period_start:
    raise RpcError("ASSET_ACQUIRED_UNDER_K3", "PT409")
  # The split is at the transition date: nothing may be posted on the asset from that day on.
  later_posted = await session.execute(
    text("""
      SELECT EXISTS (
        SELECT 1 FROM depreciation_schedules ds JOIN fiscal_periods fp ON fp.id = ds.fiscal_period_id
         WHERE ds.asset_id = CAST(:a AS uuid) AND ds.journal_entry_id IS NOT NULL AND fp.period_end >= :start
      )
    """),
    {"a": a, "start": period.period_start},
  )
  if later_posted.scalar_one():
    raise RpcError("LATER_DEPRECIATION_POSTED", "PT409")
  if (await session.execute(text("SELECT public.asset_net_impairment(CAST(:a AS uuid), NULL)"), {"a": a})).scalar_one() != 0:
    raise RpcError("ASSET_IMPAIRED", "PT409")

  if await _undo_transition_split(session, a):
    asset = (await session.execute(_SPLIT_ASSET, {"a": a, "c": c})).one()
  elif (await session.execute(text("SELECT EXISTS (SELECT 1 FROM asset_components WHERE asset_id = CAST(:a AS uuid))"), {"a": a})).scalar_one():
    raise RpcError("ASSET_HAS_COMPONENTS", "PT409")

  if not components:
    return

  # The service computes the split from the same figures: a mismatch means the asset changed under it.
  totals = (await session.execute(_SPLIT_TOTALS, {"a": a, "components": payload, "opening": asset.opening_accumulated_depreciation})).one()
  if abs(totals.cost - asset.acquisition_cost) > _AMOUNT_TOLERANCE or abs(totals.opening - totals.carried) > _AMOUNT_TOLERANCE:
    raise RpcError(
      "ASSET_COMPONENTS_CHANGED",
      "PT409",
      details=f"cost {totals.cost:f} of {asset.acquisition_cost:f}, opening {totals.opening:f} of {totals.carried:f}",
    )

  await session.execute(
    text("""
      INSERT INTO asset_transition_splits (asset_id, company_id, transition_id, split_date, carried_accumulated, original_cost,
                                           original_salvage, original_opening, original_opening_date)
      VALUES (CAST(:a AS uuid), CAST(:c AS uuid), :transition, :split_date, :carried, :cost, :salvage, :opening, :opening_date)
    """),
    {
      "a": a,
      "c": c,
      "transition": transition.id,
      "split_date": period.period_start,
      "carried": totals.carried,
      "cost": asset.acquisition_cost,
      "salvage": asset.salvage_value,
      "opening": asset.opening_accumulated_depreciation,
      "opening_date": asset.opening_depreciation_date,
    },
  )
  async with sanctioned(session, "gnubok.asset_component_split"):
    await session.execute(
      text("""
        INSERT INTO asset_components (user_id, company_id, asset_id, name, cost, useful_life_months, salvage_value, acquisition_date,
                                      depreciation_start_date, opening_accumulated_depreciation, opening_depreciation_date, sort_order)
        SELECT coalesce(app.current_user_id(), CAST(:owner AS uuid)), CAST(:c AS uuid), CAST(:a AS uuid), btrim(e.v ->> 'name'),
               (e.v ->> 'cost')::numeric, (e.v ->> 'useful_life_months')::integer, (e.v ->> 'salvage_value')::numeric,
               CAST(:acquired AS date), CAST(:depreciation_start AS date), (e.v ->> 'opening_accumulated_depreciation')::numeric,
               CASE WHEN (e.v ->> 'opening_accumulated_depreciation')::numeric > 0 THEN CAST(:split_date AS date) - 1 END,
               (e.ord - 1)::integer
          FROM jsonb_array_elements(CAST(:components AS jsonb)) WITH ORDINALITY AS e(v, ord)
      """),
      {
        "owner": asset.user_id,
        "c": c,
        "a": a,
        "acquired": asset.acquisition_date,
        "depreciation_start": asset.depreciation_start_date,
        "split_date": period.period_start,
        "components": payload,
      },
    )


async def _undo_transition_split(session: AsyncSession, asset_id: str) -> bool:
  """Take back the asset's transition split, if it has one: only while nothing has reached the books per component and
  the components are still the split's own."""
  split = (
    await session.execute(
      text("""
        SELECT split_date, original_cost, original_salvage, original_opening, original_opening_date
          FROM asset_transition_splits WHERE asset_id = CAST(:a AS uuid) FOR UPDATE
      """),
      {"a": asset_id},
    )
  ).one_or_none()
  if split is None:
    return False
  in_use = await session.execute(
    text("""
      SELECT EXISTS (
        SELECT 1 FROM asset_components c
         WHERE c.asset_id = CAST(:a AS uuid)
           AND (c.derecognised_at IS NOT NULL OR c.acquisition_date >= :split_date OR public.asset_component_has_posted_depreciation(c.id))
      )
    """),
    {"a": asset_id, "split_date": split.split_date},
  )
  if in_use.scalar_one():
    raise RpcError("TRANSITION_SPLIT_IN_USE", "PT409")
  async with sanctioned(session, "gnubok.asset_component_split"):
    await session.execute(text("DELETE FROM asset_components WHERE asset_id = CAST(:a AS uuid)"), {"a": asset_id})
  async with sanctioned(session, "gnubok.asset_components_sync"):
    await session.execute(
      text("""
        UPDATE assets
           SET acquisition_cost = :cost, salvage_value = :salvage, opening_accumulated_depreciation = :opening, opening_depreciation_date = :opening_date
         WHERE id = CAST(:a AS uuid)
      """),
      {
        "a": asset_id,
        "cost": split.original_cost,
        "salvage": split.original_salvage,
        "opening": split.original_opening,
        "opening_date": split.original_opening_date,
      },
    )
  await session.execute(text("DELETE FROM asset_transition_splits WHERE asset_id = CAST(:a AS uuid)"), {"a": asset_id})
  return True


# fiscal_framework_on(p_company_id, p_day): the framework of the fiscal year holding the day; for a day outside every
# year, of the current year, else the latest started, else the first.
_FISCAL_FRAMEWORK_ON = text("""
  WITH years AS (
    SELECT id, period_start, period_end, (now() AT TIME ZONE 'Europe/Stockholm')::date AS today
      FROM fiscal_periods WHERE company_id = CAST(:c AS uuid)
  )
  SELECT public.fiscal_year_framework(CAST(:c AS uuid), coalesce(
    (SELECT id FROM years WHERE CAST(:day AS date) BETWEEN period_start AND period_end ORDER BY period_start LIMIT 1),
    (SELECT id FROM years WHERE today BETWEEN period_start AND period_end ORDER BY period_start LIMIT 1),
    (SELECT id FROM years WHERE period_start <= today ORDER BY period_start DESC LIMIT 1),
    (SELECT id FROM years ORDER BY period_start LIMIT 1)
  ))
""")


@as_rpc_error
async def set_asset_own_development(
  session: AsyncSession,
  company_id: UUID | str,
  asset_id: UUID | str,
  own: bool,
  user_id: UUID | None = None,
  actor_type: ActorType | None = None,
  actor_label: str | None = None,
) -> bool:
  """The `set_asset_own_development(p_company_id, p_asset_id, p_own, p_user_id, p_actor_type, p_actor_label)` RPC
  (20261031200701_development_expenditure_model): set assets.own_development (K3 18.7) and answer it. A door without a
  signed-in user names the acting user, actor type and label; the kept audit_asset_own_development trigger records
  them from the database context.

  Refusals as RpcError: 42501 the caller may not write to the company, 22023 no value, P0002 ASSET_NOT_FOUND, 23514
  OWN_DEVELOPMENT_ACCOUNT (an asset off 1010-1019) or OWN_DEVELOPMENT_NOT_CAPITALISED (a mark under the
  kostnadsföringsmodell, or on an asset acquired outside a K3 year)."""
  c, a = str(company_id), str(asset_id)
  await require_writer(session, c, "asset change")
  if own is None:
    raise RpcError("p_own is required", "22023")

  asset = (
    await session.execute(
      text("""
        SELECT acquisition_date, bas_asset_account ~ '^101[0-9]$' AS on_101x FROM assets
         WHERE id = CAST(:a AS uuid) AND company_id = CAST(:c AS uuid)
           FOR UPDATE
      """),
      {"a": a, "c": c},
    )
  ).one_or_none()
  if asset is None:
    raise RpcError("ASSET_NOT_FOUND", "P0002")

  if own:
    if not asset.on_101x:
      raise RpcError("OWN_DEVELOPMENT_ACCOUNT", "23514", hint="Only an asset on 1010-1019 is own development.")
    # K2 forbids own development as an asset (BFNAR 2016:10 10.4): the year the asset was acquired in must be a K3 year.
    framework = (await session.execute(_FISCAL_FRAMEWORK_ON, {"c": c, "day": asset.acquisition_date})).scalar_one()
    model = (await session.execute(text("SELECT development_expenditure_model FROM companies WHERE id = CAST(:c AS uuid)"), {"c": c})).scalar_one_or_none()
    if framework != "k3" or model != "capitalise":
      raise RpcError("OWN_DEVELOPMENT_NOT_CAPITALISED", "23514", hint="Own development is capitalised only under K3 with the aktiveringsmodell (18.7).")

  previous = current_db_context(session) or DBContext()
  await set_session_context(
    session,
    DBContext(user_id=previous.user_id or user_id, company_id=previous.company_id or UUID(c), actor_type=actor_type, actor_label=actor_label),
  )
  try:
    # A savepoint: after a refusal the transaction still takes the previous context back.
    async with session.begin_nested():
      await session.execute(
        text("UPDATE assets SET own_development = :own WHERE id = CAST(:a AS uuid) AND company_id = CAST(:c AS uuid)"), {"own": own, "a": a, "c": c}
      )
  finally:
    await set_session_context(session, previous)
  return own
