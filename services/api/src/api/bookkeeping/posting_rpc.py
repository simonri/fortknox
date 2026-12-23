"""The SQL posting functions behind the engine's year-end doors, ported to Python (db_objects: bookkeeping,
python_service): commit_asset_component_replacement, commit_asset_value_adjustment, commit_deferred_tax,
commit_k3_transition; commit_contract_revenue is in api.bookkeeping.contract_revenue.

Each numbers and posts a prepared draft through journal_rpc.commit_journal_entry ('user_accept') together with its own
register rows, atomically (journal_rpc.as_rpc_error's savepoint), and refuses with journal_rpc.RpcError carrying the
SQL's message and SQLSTATE. Only api.bookkeeping.engine calls them (PLAN 4.3).

The SQL's JWT guard (an end user must be a member who may write) is the session's acting user here: with a user in the DB
context the company must be one they may write to; a backend session without one is trusted. The jsonb parameters are
read by Postgres itself, so what they accept is the SQL's.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError, as_rpc_error, commit_journal_entry, context_user, numeric
from api.common.db import sanctioned

TOLERANCE = Decimal("0.005")


def json_parameter(value: Any) -> str:
  """A jsonb parameter as PostgREST sent it: money goes in as a JSON number."""
  return json.dumps(value, default=lambda v: float(v) if isinstance(v, Decimal) else str(v))


def sql_numeric(value: Decimal | None) -> str:
  """A numeric in a RAISE's `%`."""
  return "<NULL>" if value is None else format(value, "f")


def _date(value: Any) -> date:
  return value if isinstance(value, date) else date.fromisoformat(str(value))


def _blank(value: str | None) -> bool:
  """`length(btrim(value)) = 0`, or NULL."""
  return value is None or value.strip(" ") == ""


async def require_writer(session: AsyncSession, company_id: str, what: str) -> None:
  from api.companies.permissions import caller_can_write_company

  if await context_user(session) is not None and not await caller_can_write_company(session, UUID(company_id)):
    raise RpcError(f"unauthorized {what} for company {company_id}", "42501")


async def lock_company(session: AsyncSession, company_id: str) -> None:
  """commit_journal_entry's first lock, taken before the function's own rows: serialises the company's postings."""
  await session.execute(text("SELECT public.lock_cash_account_company(CAST(:c AS uuid))"), {"c": company_id})


async def refuse_locked_date(session: AsyncSession, company_id: str, on: date) -> None:
  lock_date = (
    await session.execute(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = :c"), {"c": company_id})
  ).scalar_one_or_none()
  if lock_date is not None and on <= lock_date:
    raise RpcError(f"Bookkeeping is locked through {lock_date.isoformat()}", "23514")


async def fiscal_period(session: AsyncSession, company_id: str, fiscal_period_id: str) -> Mapping[str, Any]:
  period = (
    (
      await session.execute(
        text("SELECT period_start, period_end, is_closed, locked_at FROM fiscal_periods WHERE id = CAST(:fp AS uuid) AND company_id = :c"),
        {"fp": fiscal_period_id, "c": company_id},
      )
    )
    .mappings()
    .one_or_none()
  )
  if period is None:
    raise RpcError(f"Fiscal period not found: {fiscal_period_id}", "P0002")
  return dict(period)


def refuse_locked_period(period: Mapping[str, Any], message: str) -> None:
  if period["is_closed"] or period["locked_at"] is not None:
    raise RpcError(message, "23514")


async def year_is_k3(session: AsyncSession, company_id: str, fiscal_period_id: str) -> bool:
  """The year decides, not the company's latest framework."""
  framework = await session.execute(text("SELECT public.fiscal_year_framework(CAST(:c AS uuid), CAST(:fp AS uuid))"), {"c": company_id, "fp": fiscal_period_id})
  return framework.scalar_one_or_none() == "k3"


async def lock_draft(session: AsyncSession, company_id: str, entry_id: str, fiscal_period_id: str, entry_date: date, source_type: str, missing: str) -> UUID:
  """Pin what the function can post: a draft of this company, period, day and source type. Answers its user."""
  user_id = (
    await session.execute(
      text("""
        SELECT user_id FROM journal_entries
         WHERE id = CAST(:e AS uuid) AND company_id = :c AND fiscal_period_id = CAST(:fp AS uuid) AND entry_date = :d
           AND status = 'draft' AND source_type = :source_type
         FOR UPDATE
      """),
      {"e": entry_id, "c": company_id, "fp": fiscal_period_id, "d": entry_date, "source_type": source_type},
    )
  ).scalar_one_or_none()
  if user_id is None:
    raise RpcError(f"{missing}: {entry_id}", "22023")
  return user_id


async def _later_depreciation_posted(session: AsyncSession, company_id: str, asset_id: str, period_start: date) -> bool:
  return (
    await session.execute(
      text("""
        SELECT EXISTS (
          SELECT 1 FROM depreciation_schedules ds JOIN fiscal_periods fp ON fp.id = ds.fiscal_period_id
           WHERE ds.company_id = :c AND ds.asset_id = CAST(:a AS uuid) AND ds.journal_entry_id IS NOT NULL AND fp.period_start > :start
        )
      """),
      {"c": company_id, "a": asset_id, "start": period_start},
    )
  ).scalar_one()


@as_rpc_error
async def commit_asset_component_replacement(
  session: AsyncSession, company_id: UUID | str, entry_id: UUID | str, fiscal_period_id: UUID | str, input_: Mapping[str, Any]
) -> dict[str, Any]:
  """`commit_asset_component_replacement(...)` (K3 17.5, 17.21A): the voucher that takes a component off the books, its
  derecognition, and the component that replaces it. `input_` is AssetComponentReplacementInput. Returns
  {voucher_number, new_component_id}."""
  c, entry, period_id = str(company_id), str(entry_id), str(fiscal_period_id)
  asset_id, component_id = str(input_["asset_id"]), str(input_["component_id"])
  derecognised_at = _date(input_["derecognised_at"])
  to_date = numeric(input_.get("depreciation_to_date"))
  cleared = numeric(input_.get("accumulated_cleared"))
  new_component = input_.get("new_component")
  replaces = isinstance(new_component, Mapping)

  await require_writer(session, c, "component replacement")
  if to_date is None or to_date < 0 or cleared is None or cleared < 0:
    raise RpcError("Depreciation amounts must be non-negative", "23514")

  await lock_company(session, c)
  asset = (
    (
      await session.execute(
        text("""
          SELECT user_id, bas_asset_account, bas_expense_account, bas_accumulated_account FROM assets
           WHERE id = CAST(:a AS uuid) AND company_id = :c AND disposed_at IS NULL FOR UPDATE
        """),
        {"a": asset_id, "c": c},
      )
    )
    .mappings()
    .one_or_none()
  )
  if asset is None:
    raise RpcError(f"Asset not found or already disposed: {asset_id}", "P0002")
  component = (
    (
      await session.execute(
        text("""
          SELECT cost, acquisition_date, derecognised_at, opening_accumulated_depreciation, sort_order FROM asset_components
           WHERE id = CAST(:k AS uuid) AND asset_id = CAST(:a AS uuid) FOR UPDATE
        """),
        {"k": component_id, "a": asset_id},
      )
    )
    .mappings()
    .one_or_none()
  )
  if component is None:
    raise RpcError(f"Component not found: {component_id}", "P0002")
  if component["derecognised_at"] is not None:
    raise RpcError("ASSET_COMPONENT_NOT_ACTIVE", "PT409")
  if derecognised_at < component["acquisition_date"]:
    raise RpcError("A component cannot be derecognised before it was acquired", "23514")

  # The last active component going without a replacement is the whole asset going: a disposal, which also settles
  # proceeds and VAT.
  if not replaces:
    others = await session.execute(
      text("SELECT 1 FROM asset_components WHERE asset_id = CAST(:a AS uuid) AND id <> CAST(:k AS uuid) AND derecognised_at IS NULL LIMIT 1"),
      {"a": asset_id, "k": component_id},
    )
    if others.first() is None:
      raise RpcError("ASSET_LAST_COMPONENT", "PT409")

  period = (
    (
      await session.execute(
        text("""
          SELECT period_start, period_end, is_closed, locked_at FROM fiscal_periods
           WHERE id = CAST(:fp AS uuid) AND company_id = :c AND :d BETWEEN period_start AND period_end
        """),
        {"fp": period_id, "c": c, "d": derecognised_at},
      )
    )
    .mappings()
    .one_or_none()
  )
  if period is None:
    raise RpcError("Fiscal period does not contain the derecognition date", "22007")
  refuse_locked_period(dict(period), "Cannot derecognise a component in a locked or closed fiscal period")
  await refuse_locked_date(session, c, derecognised_at)

  # A later year's posted depreciation planned the component through that year.
  if await _later_depreciation_posted(session, c, asset_id, period["period_start"]):
    raise RpcError(f"Later depreciation is already posted for asset {asset_id}", "23514")

  # This year's posted depreciation charged the component through the year end: only a derecognition on the balance
  # sheet date, with no further charge, agrees with it.
  period_posted = (
    await session.execute(
      text("""
        SELECT EXISTS (
          SELECT 1 FROM depreciation_schedules
           WHERE asset_id = CAST(:a AS uuid) AND fiscal_period_id = CAST(:fp AS uuid) AND journal_entry_id IS NOT NULL
        )
      """),
      {"a": asset_id, "fp": period_id},
    )
  ).scalar_one()
  if period_posted and (derecognised_at != period["period_end"] or to_date > TOLERANCE):
    raise RpcError(f"Depreciation for this fiscal year is already posted for asset {asset_id}", "23514")

  # What the voucher clears is what the register holds for the component: its opening, its posted split, the charge.
  posted = (
    await session.execute(
      text("""
        SELECT coalesce(sum(dsc.amount), 0) FROM depreciation_schedule_components dsc
          JOIN depreciation_schedules ds ON ds.id = dsc.schedule_id
         WHERE dsc.component_id = CAST(:k AS uuid) AND ds.journal_entry_id IS NOT NULL
      """),
      {"k": component_id},
    )
  ).scalar_one()
  if abs(component["opening_accumulated_depreciation"] + posted + to_date - cleared) > TOLERANCE:
    raise RpcError("ASSET_COMPONENT_STATE_CHANGED", "PT409")

  entry_user_id = await lock_draft(session, c, entry, period_id, derecognised_at, "system", "Valid replacement draft not found")
  booked = (
    (
      await session.execute(
        text("""
          SELECT coalesce(sum(credit_amount) FILTER (WHERE account_number = :asset), 0) AS cost,
                 coalesce(sum(debit_amount) FILTER (WHERE account_number = :expense), 0) AS charge,
                 coalesce(sum(debit_amount) FILTER (WHERE account_number = :accumulated), 0) AS accumulated
            FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid)
        """),
        {"e": entry, "asset": asset["bas_asset_account"], "expense": asset["bas_expense_account"], "accumulated": asset["bas_accumulated_account"]},
      )
    )
    .mappings()
    .one()
  )
  if abs(booked["cost"] - component["cost"]) > TOLERANCE or abs(booked["charge"] - to_date) > TOLERANCE or abs(booked["accumulated"] - cleared) > TOLERANCE:
    raise RpcError(
      f"The replacement voucher does not match the component (cost {sql_numeric(component['cost'])}, charge {sql_numeric(to_date)},"
      + f" accumulated {sql_numeric(cleared)})",
      "23514",
    )

  committed = await commit_journal_entry(session, c, entry, "user_accept")

  async with sanctioned(session, "gnubok.asset_component_derecognition"):
    await session.execute(
      text("""
        UPDATE asset_components
           SET derecognised_at = :d, derecognition_journal_entry_id = CAST(:e AS uuid), derecognition_depreciation = :to_date
         WHERE id = CAST(:k AS uuid)
      """),
      {"d": derecognised_at, "e": entry, "to_date": to_date, "k": component_id},
    )

  new_id = None
  if replaces:
    new_id = (
      await session.execute(
        text("""
          INSERT INTO asset_components (user_id, company_id, asset_id, name, cost, useful_life_months, salvage_value, acquisition_date,
                                        depreciation_start_date, replaces_component_id, sort_order)
          SELECT CAST(:u AS uuid), CAST(:c AS uuid), CAST(:a AS uuid), n.v ->> 'name', (n.v ->> 'cost')::numeric,
                 (n.v ->> 'useful_life_months')::integer, coalesce((n.v ->> 'salvage_value')::numeric, 0),
                 coalesce((n.v ->> 'acquisition_date')::date, :d), (n.v ->> 'depreciation_start_date')::date,
                 CAST(:k AS uuid), :sort_order
            FROM (SELECT CAST(:new AS jsonb) AS v) AS n
          RETURNING id
        """),
        {
          "u": str(entry_user_id or asset["user_id"]),
          "c": c,
          "a": asset_id,
          "d": derecognised_at,
          "k": component_id,
          "sort_order": component["sort_order"],
          "new": json_parameter(new_component),
        },
      )
    ).scalar_one()
  return {"voucher_number": committed["voucher_number"], "new_component_id": new_id}


_INVALID_ALLOCATION = text("""
  SELECT EXISTS (
    SELECT 1 FROM jsonb_array_elements(CAST(:components AS jsonb)) AS e(v)
     WHERE jsonb_typeof(e.v) <> 'object'
        OR coalesce(e.v ->> 'component_id', '') !~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
        OR CASE
             WHEN jsonb_typeof(e.v -> 'amount') = 'number'
               THEN (e.v ->> 'amount')::numeric <= 0 OR (e.v ->> 'amount')::numeric <> round((e.v ->> 'amount')::numeric, 2)
             ELSE true
           END
  )
""")

_ALLOCATION_TOTALS = text("""
  SELECT count(*) AS given, count(DISTINCT (e.v ->> 'component_id')::uuid) AS distinct_ids,
         coalesce(sum((e.v ->> 'amount')::numeric), 0) AS total,
         coalesce(bool_or(NOT EXISTS (
           SELECT 1 FROM asset_components c
            WHERE c.id = (e.v ->> 'component_id')::uuid AND c.asset_id = CAST(:a AS uuid) AND c.derecognised_at IS NULL
         )), false) AS unknown
    FROM jsonb_array_elements(CAST(:components AS jsonb)) AS e(v)
""")

# Per component: the carrying amount (cost less opening, posted depreciation splits and the net write-down) caps a
# write-down; the write-down outstanding caps a reversal.
_ALLOCATION_EXCEEDS = text("""
  SELECT EXISTS (
    SELECT 1 FROM jsonb_array_elements(CAST(:components AS jsonb)) AS e(v)
      JOIN asset_components c ON c.id = (e.v ->> 'component_id')::uuid
     WHERE (e.v ->> 'amount')::numeric > CASE
             WHEN :kind = 'impairment' THEN
               c.cost - c.opening_accumulated_depreciation
               - coalesce((
                   SELECT sum(dsc.amount) FROM depreciation_schedule_components dsc
                     JOIN depreciation_schedules ds ON ds.id = dsc.schedule_id
                    WHERE dsc.component_id = c.id AND ds.journal_entry_id IS NOT NULL
                 ), 0)
               - public.asset_net_impairment(CAST(:a AS uuid), c.id)
             ELSE public.asset_net_impairment(CAST(:a AS uuid), c.id)
           END + 0.005
  )
""")


async def _check_allocation(session: AsyncSession, asset: Mapping[str, Any], kind: str, amount: Decimal, components: Any) -> bool:
  """The amount against what the asset (or each component of it) can bear. Answers whether the asset has active
  components, in which case `components` must allocate the amount over them."""
  asset_id = str(asset["id"])
  exceeds = "EXCEEDS_CARRYING_AMOUNT" if kind == "impairment" else "EXCEEDS_WRITE_DOWN"
  has_components = (
    await session.execute(text("SELECT EXISTS (SELECT 1 FROM asset_components WHERE asset_id = CAST(:a AS uuid) AND derecognised_at IS NULL)"), {"a": asset_id})
  ).scalar_one()
  allocated = isinstance(components, Sequence) and not isinstance(components, str) and len(components) > 0
  if has_components != allocated:
    raise RpcError("ASSET_COMPONENTS_CHANGED", "PT409")

  if has_components:
    params = {"components": json_parameter(components)}
    if (await session.execute(_INVALID_ALLOCATION, params)).scalar_one():
      raise RpcError("Invalid component allocation", "22023")
    totals = (await session.execute(_ALLOCATION_TOTALS, {**params, "a": asset_id})).mappings().one()
    if totals["given"] != totals["distinct_ids"] or totals["unknown"]:
      raise RpcError("ASSET_COMPONENTS_CHANGED", "PT409")
    if abs(totals["total"] - amount) > TOLERANCE:
      raise RpcError(f"Component allocation {sql_numeric(totals['total'])} does not match the adjustment {sql_numeric(amount)}", "23514")
    if (await session.execute(_ALLOCATION_EXCEEDS, {**params, "a": asset_id, "kind": kind})).scalar_one():
      raise RpcError(exceeds, "PT409")
    return True

  outstanding = (await session.execute(text("SELECT public.asset_net_impairment(CAST(:a AS uuid), NULL)"), {"a": asset_id})).scalar_one()
  if kind == "impairment":
    depreciated = (
      await session.execute(
        text("SELECT coalesce(sum(planned_depreciation), 0) FROM depreciation_schedules WHERE asset_id = CAST(:a AS uuid) AND journal_entry_id IS NOT NULL"),
        {"a": asset_id},
      )
    ).scalar_one()
    cap = asset["acquisition_cost"] - asset["opening_accumulated_depreciation"] - depreciated - outstanding
  else:
    cap = outstanding
  if amount > cap + TOLERANCE:
    raise RpcError(exceeds, "PT409")
  return False


@as_rpc_error
async def commit_asset_value_adjustment(
  session: AsyncSession, company_id: UUID | str, entry_id: UUID | str, fiscal_period_id: UUID | str, input_: Mapping[str, Any]
) -> dict[str, Any]:
  """`commit_asset_value_adjustment(...)` (ÅRL 4:5, K3 27): a nedskrivning or its reversal on the balansdag, the voucher
  and the asset_value_adjustments rows (one per component of a component asset). `input_` is AssetValueAdjustmentInput.
  Returns {voucher_number}."""
  c, entry, period_id, asset_id = str(company_id), str(entry_id), str(fiscal_period_id), str(input_["asset_id"])
  kind, reason = input_.get("kind"), input_.get("reason")
  adjustment_date = _date(input_["adjustment_date"])
  amount, recoverable = numeric(input_.get("amount")), numeric(input_.get("recoverable_amount"))
  expense, accumulated = input_.get("expense_account"), input_.get("accumulated_account")

  await require_writer(session, c, "asset value adjustment")
  if kind not in ("impairment", "impairment_reversal"):
    raise RpcError(f"Unknown value adjustment kind {'<NULL>' if kind is None else kind}", "22023")
  if amount is None or amount <= 0 or amount != round(amount, 2):
    raise RpcError("The adjustment amount must be positive, in öre", "23514")
  if reason is None or _blank(reason):
    raise RpcError("A write-down needs its reason (K3 27.3)", "23514")
  if expense is None or not "7700" <= expense <= "7799" or accumulated is None or not "1000" <= accumulated <= "1299":
    raise RpcError(f"Invalid write-down accounts {expense or '<NULL>'} / {accumulated or '<NULL>'}", "22023")

  await lock_company(session, c)
  asset = (
    (
      await session.execute(
        text("""
          SELECT id, user_id, disposed_at, acquisition_date, acquisition_cost, opening_accumulated_depreciation, bas_asset_account FROM assets
           WHERE id = CAST(:a AS uuid) AND company_id = :c FOR UPDATE
        """),
        {"a": asset_id, "c": c},
      )
    )
    .mappings()
    .one_or_none()
  )
  if asset is None:
    raise RpcError(f"Asset not found: {asset_id}", "P0002")
  if asset["disposed_at"] is not None:
    raise RpcError("ASSET_DISPOSED", "PT409")
  if kind == "impairment_reversal" and "1070" <= (asset["bas_asset_account"] or "") <= "1079":
    raise RpcError("GOODWILL_REVERSAL_FORBIDDEN", "PT409")

  period = await fiscal_period(session, c, period_id)
  if adjustment_date != period["period_end"]:
    raise RpcError("NOT_AT_BALANCE_SHEET_DATE", "PT409")
  if adjustment_date < asset["acquisition_date"]:
    raise RpcError("A value adjustment cannot predate the acquisition", "23514")
  refuse_locked_period(period, "Cannot adjust an asset in a locked or closed fiscal period")
  await refuse_locked_date(session, c, adjustment_date)

  # A later year's depreciation was planned from the carrying amount without this adjustment; a later adjustment was
  # assessed after it.
  if await _later_depreciation_posted(session, c, asset_id, period["period_start"]):
    raise RpcError("LATER_DEPRECIATION_POSTED", "PT409")
  later_adjustment = await session.execute(
    text("""
      SELECT 1 FROM asset_value_adjustments v JOIN journal_entries je ON je.id = v.journal_entry_id AND je.status = 'posted'
       WHERE v.asset_id = CAST(:a AS uuid) AND v.adjustment_date > :d LIMIT 1
    """),
    {"a": asset_id, "d": adjustment_date},
  )
  if later_adjustment.first() is not None:
    raise RpcError("LATER_ADJUSTMENT_POSTED", "PT409")

  components = input_.get("components")
  has_components = await _check_allocation(session, asset, kind, amount, components)

  entry_user_id = await lock_draft(session, c, entry, period_id, adjustment_date, "system", "Valid value adjustment draft not found")
  booked = (
    (
      await session.execute(
        text("""
          SELECT coalesce(sum(debit_amount), 0) AS total,
                 coalesce(sum(debit_amount) FILTER (WHERE account_number = :expense), 0) AS expense_debit,
                 coalesce(sum(credit_amount) FILTER (WHERE account_number = :expense), 0) AS expense_credit,
                 coalesce(sum(debit_amount) FILTER (WHERE account_number = :accumulated), 0) AS accumulated_debit,
                 coalesce(sum(credit_amount) FILTER (WHERE account_number = :accumulated), 0) AS accumulated_credit
            FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid)
        """),
        {"e": entry, "expense": expense, "accumulated": accumulated},
      )
    )
    .mappings()
    .one()
  )
  sides = ("total", "expense_debit", "accumulated_credit") if kind == "impairment" else ("total", "accumulated_debit", "expense_credit")
  if any(abs(booked[side] - amount) > TOLERANCE for side in sides):
    raise RpcError(f"The draft voucher does not book the adjustment {sql_numeric(amount)} on {expense} / {accumulated}", "23514")

  committed = await commit_journal_entry(session, c, entry, "user_accept")

  await session.execute(
    text("""
      INSERT INTO asset_value_adjustments (user_id, company_id, asset_id, component_id, kind, adjustment_date, fiscal_period_id, amount,
                                           recoverable_amount, reason, expense_account, accumulated_account, journal_entry_id)
      SELECT CAST(:u AS uuid), CAST(:c AS uuid), CAST(:a AS uuid), (e.v ->> 'component_id')::uuid, :kind, :d, CAST(:fp AS uuid),
             (e.v ->> 'amount')::numeric, :recoverable, btrim(:reason), :expense, :accumulated, CAST(:e AS uuid)
        FROM jsonb_array_elements(CAST(:rows AS jsonb)) AS e(v)
    """),
    {
      "u": str(entry_user_id or asset["user_id"]),
      "c": c,
      "a": asset_id,
      "kind": kind,
      "d": adjustment_date,
      "fp": period_id,
      "recoverable": recoverable,
      "reason": reason,
      "expense": expense,
      "accumulated": accumulated,
      "e": entry,
      "rows": json_parameter(components if has_components else [{"component_id": None, "amount": amount}]),
    },
  )
  return committed


async def _check_deferred_tax_items(session: AsyncSession, items: Any) -> tuple[str, Decimal]:
  """The temporary differences a deferred tax was computed from, as the jsonb parameter and their summed deferred tax."""
  if not isinstance(items, Sequence) or isinstance(items, str):
    raise RpcError("Deferred tax items must be an array", "22023")
  payload = json_parameter(items)
  invalid = await session.execute(
    text("""
      SELECT EXISTS (
        SELECT 1 FROM jsonb_array_elements(CAST(:items AS jsonb)) AS e(v)
         WHERE jsonb_typeof(e.v) <> 'object'
            OR coalesce(e.v ->> 'kind', '') NOT IN ('loss_carryforward', 'building', 'manual')
            OR length(btrim(coalesce(e.v ->> 'label', ''))) = 0
            OR jsonb_typeof(e.v -> 'carrying_amount') <> 'number'
            OR jsonb_typeof(e.v -> 'tax_value') <> 'number'
            OR jsonb_typeof(e.v -> 'temporary_difference') <> 'number'
            OR jsonb_typeof(e.v -> 'tax_rate') <> 'number'
            OR jsonb_typeof(e.v -> 'deferred_tax') <> 'number'
            OR (e.v ? 'reason' AND jsonb_typeof(e.v -> 'reason') NOT IN ('string', 'null'))
      )
    """),
    {"items": payload},
  )
  if invalid.scalar_one():
    raise RpcError("Invalid deferred tax item", "22023")
  if any(item["kind"] == "loss_carryforward" and _blank(item.get("reason")) for item in items):
    raise RpcError("A recognised loss carried forward needs its reason (K3 29.29)", "22023")
  total = (
    await session.execute(
      text("SELECT coalesce(sum((e.v ->> 'deferred_tax')::numeric), 0) FROM jsonb_array_elements(CAST(:items AS jsonb)) AS e(v)"), {"items": payload}
    )
  ).scalar_one()
  return payload, total


_NET_DEFERRED_TAX = """
  coalesce(sum(credit_amount - debit_amount) FILTER (WHERE account_number = '2240'), 0)
    - coalesce(sum(debit_amount - credit_amount) FILTER (WHERE account_number = '1370'), 0)
"""


@as_rpc_error
async def commit_deferred_tax(
  session: AsyncSession, company_id: UUID | str, entry_id: UUID | str, fiscal_period_id: UUID | str, input_: Mapping[str, Any]
) -> dict[str, Any]:
  """`commit_deferred_tax(...)` (K3 kap. 29): the year's change in uppskjuten skatt (8940 against 2240/1370) on the
  balansdag, and the temporary differences it was computed from in deferred_tax_items. `input_` is
  DeferredTaxPostingInput {closing, change, items}. Returns {voucher_number}."""
  c, entry, period_id = str(company_id), str(entry_id), str(fiscal_period_id)
  closing, change = numeric(input_.get("closing")), numeric(input_.get("change"))

  await require_writer(session, c, "deferred tax posting")
  payload, items_sum = await _check_deferred_tax_items(session, input_.get("items"))

  await lock_company(session, c)
  period = await fiscal_period(session, c, period_id)
  refuse_locked_period(period, "Cannot post deferred tax in a locked or closed fiscal period")
  if not await year_is_k3(session, c, period_id):
    raise RpcError("DEFERRED_TAX_NOT_APPLICABLE", "PT409")
  await refuse_locked_date(session, c, period["period_end"])

  # A posted deferred tax voucher of the year is a year_end voucher that books only 8940, 2240 and 1370. Read off the
  # voucher, not the items: a posting whose closing deferred tax is zero has none.
  already = await session.execute(
    text("""
      SELECT 1 FROM journal_entries je
       WHERE je.company_id = :c AND je.fiscal_period_id = CAST(:fp AS uuid) AND je.status = 'posted' AND je.source_type = 'year_end'
         AND EXISTS (SELECT 1 FROM journal_entry_lines l WHERE l.journal_entry_id = je.id)
         AND NOT EXISTS (SELECT 1 FROM journal_entry_lines l WHERE l.journal_entry_id = je.id AND l.account_number NOT IN ('8940', '2240', '1370'))
       LIMIT 1
    """),
    {"c": c, "fp": period_id},
  )
  if already.first() is not None:
    raise RpcError("DEFERRED_TAX_ALREADY_POSTED", "PT409")

  await lock_draft(session, c, entry, period_id, period["period_end"], "year_end", "Valid deferred tax draft not found")
  booked = (
    (
      await session.execute(
        text(f"""
          SELECT count(*) FILTER (WHERE account_number NOT IN ('8940', '2240', '1370')) AS others, {_NET_DEFERRED_TAX} AS net_change
            FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid)
        """),
        {"e": entry},
      )
    )
    .mappings()
    .one()
  )
  if booked["others"] > 0 or abs(booked["net_change"] - (change or 0)) > TOLERANCE:
    raise RpcError(f"The draft voucher does not book the deferred tax change {sql_numeric(change)} on 8940, 2240 and 1370", "23514")
  if abs(items_sum - (closing or 0)) > TOLERANCE:
    raise RpcError(f"Deferred tax items {sql_numeric(items_sum)} do not sum to the closing deferred tax {sql_numeric(closing)}", "23514")

  committed = await commit_journal_entry(session, c, entry, "user_accept")
  await session.execute(
    text("""
      INSERT INTO deferred_tax_items (company_id, fiscal_period_id, journal_entry_id, kind, label, carrying_amount, tax_value,
                                      temporary_difference, tax_rate, deferred_tax, reason, sort_order)
      SELECT CAST(:c AS uuid), CAST(:fp AS uuid), CAST(:e AS uuid), e.v ->> 'kind', btrim(e.v ->> 'label'), (e.v ->> 'carrying_amount')::numeric,
             (e.v ->> 'tax_value')::numeric, (e.v ->> 'temporary_difference')::numeric, (e.v ->> 'tax_rate')::numeric,
             (e.v ->> 'deferred_tax')::numeric, nullif(btrim(e.v ->> 'reason'), ''), (e.ord - 1)::integer
        FROM jsonb_array_elements(CAST(:items AS jsonb)) WITH ORDINALITY AS e(v, ord)
    """),
    {"c": c, "fp": period_id, "e": entry, "items": payload},
  )
  return committed


async def _check_k3_transition_draft(session: AsyncSession, company_id: str, entry_id: str, period_id: str, on: date, equity: str, change: Decimal) -> None:
  await lock_draft(session, company_id, entry_id, period_id, on, "system", "Valid K3 transition draft not found")
  # Balance sheet lines against the equity account only (35.11): no result account, and no other equity account.
  booked = (
    (
      await session.execute(
        text(f"""
          SELECT count(*) FILTER (
                   WHERE account_number !~ '^[12][0-9]{{3}}$' OR (account_number ~ '^20' AND account_number <> :equity)
                 ) AS bad_lines,
                 coalesce(bool_or(account_number ~ '^101[0-9]$'), false) AS development,
                 {_NET_DEFERRED_TAX} AS net_change
            FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid)
        """),
        {"e": entry_id, "equity": equity},
      )
    )
    .mappings()
    .one()
  )
  if booked["bad_lines"] > 0:
    raise RpcError(f"The transition voucher books balance sheet accounts against {equity} only", "23514")
  # K3 35.16: development expensed in earlier financial reports is never capitalised at the transition, and a K2
  # company has nothing on 101x (BFNAR 2016:10 punkt 10.4) to adjust.
  if booked["development"]:
    raise RpcError("K3 35.16: expensed development cannot be capitalised at the transition", "23514")
  if abs(booked["net_change"] - change) > TOLERANCE:
    raise RpcError(f"The draft voucher does not book the deferred tax change {sql_numeric(change)} on 2240 and 1370", "23514")


@as_rpc_error
async def commit_k3_transition(
  session: AsyncSession,
  company_id: UUID | str,
  entry_id: UUID | str | None,
  equity_account: str,
  opening_deferred_tax: Any,
  deferred_tax_change: Any,
  deferred_tax_items: Any,
) -> dict[str, Any]:
  """`commit_k3_transition(...)` (BFNAR 2012:1 kap. 35): balance sheet adjustments and the opening deferred tax against
  equity, dated the first day of the first K3 year, and the transition marked committed. Without a draft (nothing to
  adjust) only the transition is marked. Returns {voucher_number}."""
  c = str(company_id)
  opening, change = numeric(opening_deferred_tax) or Decimal(0), numeric(deferred_tax_change) or Decimal(0)

  await require_writer(session, c, "K3 transition")
  payload, items_sum = await _check_deferred_tax_items(session, deferred_tax_items)
  equity_ok = await session.execute(text("SELECT coalesce(CAST(:account AS text) ~ '^20[0-9]{2}$', false)"), {"account": equity_account})
  if not equity_ok.scalar_one():
    raise RpcError(f"Invalid equity account {'<NULL>' if equity_account is None else equity_account}", "22023")

  await lock_company(session, c)
  transition = (
    (
      await session.execute(
        text("""
          SELECT id, fiscal_period_id, deferred_tax_relief, public.k3_transition_is_committed(journal_entry_id, committed_at) AS committed
            FROM k3_transitions WHERE company_id = :c FOR UPDATE
        """),
        {"c": c},
      )
    )
    .mappings()
    .one_or_none()
  )
  if transition is None:
    raise RpcError("K3_TRANSITION_NOT_STARTED", "PT409")
  if transition["committed"]:
    raise RpcError("K3_TRANSITION_COMMITTED", "PT409")

  period_id = str(transition["fiscal_period_id"])
  period = await fiscal_period(session, c, period_id)
  refuse_locked_period(period, "Cannot book the K3 transition in a locked or closed fiscal period")
  if not await year_is_k3(session, c, period_id):
    raise RpcError("K3_TRANSITION_NOT_K3", "PT409")
  await refuse_locked_date(session, c, period["period_start"])

  if abs(items_sum - opening) > TOLERANCE:
    raise RpcError(f"Deferred tax items {sql_numeric(items_sum)} do not sum to the opening deferred tax {sql_numeric(opening)}", "23514")
  if transition["deferred_tax_relief"] and (opening != 0 or len(deferred_tax_items) > 0):
    raise RpcError("The 35.27 relief books no opening deferred tax", "23514")

  voucher_number = None
  if entry_id is None:
    if abs(change) > TOLERANCE:
      raise RpcError("A deferred tax change needs a voucher", "23514")
  else:
    await _check_k3_transition_draft(session, c, str(entry_id), period_id, period["period_start"], equity_account, change)
    voucher_number = (await commit_journal_entry(session, c, entry_id, "user_accept"))["voucher_number"]

  async with sanctioned(session, "gnubok.k3_transition_commit"):
    await session.execute(
      text("""
        UPDATE k3_transitions
           SET journal_entry_id = CAST(:e AS uuid), committed_at = now(), opening_deferred_tax = round(CAST(:opening AS numeric), 2),
               deferred_tax_items = CAST(:items AS jsonb)
         WHERE id = :id
      """),
      {"e": str(entry_id) if entry_id is not None else None, "opening": opening, "items": payload, "id": transition["id"]},
    )
  return {"voucher_number": voucher_number}
