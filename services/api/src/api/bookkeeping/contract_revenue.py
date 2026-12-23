"""The pågående-arbeten booking (K3 kapitel 23): the commit_contract_revenue and contract_revenue_register_balances
RPCs (migrations 20261027180109_contract_revenue.sql and 20261108174501_contract_revenue_bookings.sql; db_objects:
bookkeeping, python_service). The commit is called only by api.bookkeeping.engine.commit_contract_revenue; the balances
also by src/lib/bokslut/pagaende-arbeten/posting.ts (closing)."""

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError, as_rpc_error, commit_journal_entry
from api.bookkeeping.posting_rpc import (
  TOLERANCE,
  fiscal_period,
  json_parameter,
  lock_company,
  lock_draft,
  refuse_locked_date,
  refuse_locked_period,
  require_writer,
  year_is_k3,
)


async def _check_booking(session: AsyncSession, payload: str) -> list[str]:
  """The booking's shape; answers the accounts it names. Read by Postgres, as the SQL read its jsonb."""
  params = {"b": payload}
  shaped = await session.execute(
    text("""
      SELECT jsonb_typeof(b.v) = 'object'
         AND coalesce(b.v ->> 'method', '') IN ('successiv', 'fardigstallande')
         AND jsonb_typeof(b.v -> 'accounts') IS NOT DISTINCT FROM 'object'
         AND jsonb_typeof(b.v -> 'contracts') IS NOT DISTINCT FROM 'array'
         AND jsonb_typeof(b.v -> 'positions') IS NOT DISTINCT FROM 'array'
         AND jsonb_typeof(b.v -> 'targets') IS NOT DISTINCT FROM 'object'
        FROM (SELECT CAST(:b AS jsonb) AS v) AS b
    """),
    params,
  )
  if not shaped.scalar_one():
    raise RpcError("Invalid contract revenue booking", "22023")
  invalid = await session.execute(
    text("""
      SELECT EXISTS (SELECT 1 FROM jsonb_each(b.v -> 'accounts') a WHERE jsonb_typeof(a.value) <> 'string' OR (a.value #>> '{}') !~ '^[0-9]{4}$')
          OR EXISTS (SELECT 1 FROM jsonb_each(b.v -> 'targets') t WHERE jsonb_typeof(t.value) <> 'number')
          OR NOT EXISTS (SELECT 1 FROM jsonb_object_keys(b.v -> 'targets'))
          OR coalesce(b.v -> 'accounts' ->> 'revenueAdjustment', '') = ''
        FROM (SELECT CAST(:b AS jsonb) AS v) AS b
    """),
    params,
  )
  if invalid.scalar_one():
    raise RpcError("Invalid contract revenue booking accounts", "22023")
  accounts = list((await session.execute(text("SELECT a.value FROM jsonb_each_text(CAST(:b AS jsonb) -> 'accounts') a"), params)).scalars())
  targets = (await session.execute(text("SELECT jsonb_object_keys(CAST(:b AS jsonb) -> 'targets')"), params)).scalars()
  if any(target not in accounts for target in targets):
    raise RpcError("A contract revenue target names an account outside the booking's accounts", "22023")
  return accounts


@as_rpc_error
async def commit_contract_revenue(session: AsyncSession, company_id: UUID | str, entry_id: UUID | str, fiscal_period_id: UUID | str, booking: Any) -> int:
  """Post the year's adjustment draft on balansdagen and record what it was computed from in contract_revenue_bookings,
  in one transaction; answers the voucher number. Refuses a malformed booking or a target outside its accounts (22023),
  a draft not on balansdagen (22023), a locked or closed year or a date behind the lock date (23514), a year not
  reported under K3 (PT409 CONTRACT_REVENUE_NOT_K3), a later year's standing booking (PT409
  CONTRACT_REVENUE_LATER_YEAR_BOOKED), a register that changed since, another method or account than the settings (PT409
  CONTRACT_REVENUE_STALE) and a draft line outside the booking's accounts (23514)."""
  c, entry, period_id = str(company_id), str(entry_id), str(fiscal_period_id)
  payload = json_parameter(booking)

  await require_writer(session, c, "contract revenue posting")
  accounts = await _check_booking(session, payload)
  assert isinstance(booking, Mapping)

  await lock_company(session, c)
  period = await fiscal_period(session, c, period_id)
  period_end = period["period_end"]
  refuse_locked_period(period, "Cannot post contract revenue in a locked or closed fiscal period")
  await refuse_locked_date(session, c, period_end)
  if not await year_is_k3(session, c, period_id):
    raise RpcError("CONTRACT_REVENUE_NOT_K3", "PT409")

  # A later year booked from the register stands on this year's balance, so that verifikat is reversed first. Any of the
  # register's verifikat counts except a storno, which only nets out what it reverses.
  later = await session.execute(
    text("""
      SELECT 1 FROM journal_entries je
       WHERE je.id IN (SELECT r.id FROM public.contract_revenue_entry_ids(CAST(:c AS uuid)) AS r(id))
         AND je.company_id = CAST(:c AS uuid) AND je.status = 'posted' AND je.reverses_id IS NULL AND je.entry_date > :d
       LIMIT 1
    """),
    {"c": c, "d": period_end},
  )
  if later.first() is not None:
    raise RpcError("CONTRACT_REVENUE_LATER_YEAR_BOOKED", "PT409")

  settings = (
    (await session.execute(text("SELECT method, revenue_account FROM contract_revenue_settings WHERE company_id = :c FOR SHARE"), {"c": c}))
    .mappings()
    .one_or_none()
  )
  if settings is None or settings["method"] != booking["method"] or settings["revenue_account"] != booking["accounts"]["revenueAdjustment"]:
    raise RpcError("CONTRACT_REVENUE_STALE", "PT409")

  await lock_draft(session, c, entry, period_id, period_end, "year_end", "Valid contract revenue draft not found")
  drafted: dict[str, Decimal] = {
    row.account_number: row.balance
    for row in await session.execute(
      text("""
        SELECT account_number, sum(debit_amount - credit_amount) AS balance FROM journal_entry_lines
         WHERE journal_entry_id = CAST(:e AS uuid) GROUP BY account_number
      """),
      {"e": entry},
    )
  }
  if any(account not in accounts for account in drafted):
    raise RpcError("The contract revenue draft books an account outside the booking's accounts", "23514")

  # What the register held before this draft, per target account: the draft must move it to the target.
  register = await contract_revenue_register_balances(session, c, period_end)
  held = {account: register.get(account, Decimal(0)) for account in booking["targets"]}
  if any(abs(held[a] + drafted.get(a, Decimal(0)) - Decimal(str(target))) > TOLERANCE for a, target in booking["targets"].items()):
    raise RpcError("CONTRACT_REVENUE_STALE", "PT409")

  committed = await commit_journal_entry(session, c, entry, "user_accept")
  await session.execute(
    text("""
      INSERT INTO contract_revenue_bookings (company_id, fiscal_period_id, journal_entry_id, balansdag, method, revenue_account, accounts,
                                             contracts, positions, targets, held_before)
      SELECT CAST(:c AS uuid), CAST(:fp AS uuid), CAST(:e AS uuid), :d, :method, :account, b.v -> 'accounts', b.v -> 'contracts',
             b.v -> 'positions', b.v -> 'targets', CAST(:held AS jsonb)
        FROM (SELECT CAST(:b AS jsonb) AS v) AS b
    """),
    {
      "c": c,
      "fp": period_id,
      "e": entry,
      "d": period_end,
      "method": settings["method"],
      "account": settings["revenue_account"],
      "b": payload,
      "held": json_parameter(held),
    },
  )
  return committed["voucher_number"]


async def contract_revenue_register_balances(session: AsyncSession, company_id: UUID | str, as_of: date) -> dict[str, Decimal]:
  """What the register's own verifikat (contract_revenue_entry_ids) hold per account on `as_of`, debit positive: the
  base the next adjustment is computed from, never a balance the register did not book."""
  rows = await session.execute(
    text("""
      SELECT l.account_number, sum(l.debit_amount - l.credit_amount) AS balance
        FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
       WHERE e.id IN (SELECT r.id FROM public.contract_revenue_entry_ids(CAST(:c AS uuid)) AS r(id))
         AND e.company_id = CAST(:c AS uuid) AND e.status IN ('posted', 'reversed') AND e.entry_date <= :as_of
       GROUP BY l.account_number
    """),
    {"c": str(company_id), "as_of": as_of},
  )
  return {row.account_number: row.balance for row in rows}
