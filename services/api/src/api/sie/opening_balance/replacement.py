"""The database half of replacing a year's ingående balans: ports of the commit_opening_balance_replacement RPC (called
only by api.bookkeeping.engine.replace_opening_balance_entry) and of replace_period_opening_balance_link."""

import json
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError, as_rpc_error, commit_journal_entry, context_user
from api.bookkeeping.posting_rpc import lock_company
from api.common.business_event_links import link_business_events_to_draft

_CHANGED = "40001"
_UNAUTHORIZED = "42501"

# jsonb_to_recordset over p_lines, as the SQL read them.
_LINES = """jsonb_to_recordset(CAST(:lines AS jsonb)) AS line(
  account_number text, account_id uuid, debit_amount numeric, credit_amount numeric, currency text, amount_in_currency numeric,
  exchange_rate numeric, line_description text, tax_code text, dimensions jsonb, sort_order integer)"""
_LINE_COLUMNS = """journal_entry_id, account_number, account_id, debit_amount, credit_amount, currency, amount_in_currency, exchange_rate,
  line_description, tax_code, dimensions, sort_order"""

_TOTALS = text(f"""
  SELECT round(COALESCE(sum(line.debit_amount), 0), 2) AS debit, round(COALESCE(sum(line.credit_amount), 0), 2) AS credit,
         COALESCE(bool_or(account.id IS NULL OR line.account_number IS NULL OR line.debit_amount IS NULL OR line.credit_amount IS NULL
           OR line.debit_amount < 0 OR line.credit_amount < 0
           OR (line.debit_amount > 0 AND line.credit_amount > 0) OR (line.debit_amount = 0 AND line.credit_amount = 0)), false) AS invalid
    FROM {_LINES}
    LEFT JOIN chart_of_accounts account ON account.id = line.account_id AND account.company_id = CAST(:c AS uuid)
     AND account.account_number = line.account_number AND account.is_active
""")
_INSERT_ENTRY = text("""
  INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                               source_type, source_id, reverses_id, status)
  VALUES (:id, CAST(:u AS uuid), CAST(:c AS uuid), CAST(:p AS uuid), 0, :series, :day, :description, :source_type, :source_id, :reverses, 'draft')
""")
_INSERT_NEW_LINES = text(f"""
  INSERT INTO journal_entry_lines ({_LINE_COLUMNS})
  SELECT :entry, line.account_number, line.account_id, round(line.debit_amount, 2), round(line.credit_amount, 2),
         COALESCE(NULLIF(line.currency, ''), 'SEK'), round(line.amount_in_currency, 2), line.exchange_rate, line.line_description,
         line.tax_code, COALESCE(line.dimensions, '{{}}'::jsonb), COALESCE(line.sort_order, 0)
    FROM {_LINES}
""")
_INSERT_STORNO_LINES = text(f"""
  INSERT INTO journal_entry_lines ({_LINE_COLUMNS})
  SELECT :entry, line.account_number, line.account_id, line.credit_amount, line.debit_amount, line.currency,
         -NULLIF(line.amount_in_currency, 0), line.exchange_rate, 'Reversal: ' || COALESCE(line.line_description, ''),
         line.tax_code, line.dimensions, line.sort_order
    FROM journal_entry_lines line WHERE line.journal_entry_id = :old
""")


@as_rpc_error
async def commit_opening_balance_replacement(
  session: AsyncSession,
  company_id: UUID | str,
  period_id: str,
  expected_old_entry_id: str,
  user_id: UUID | str,
  entry_date: str,
  description: str,
  voucher_series: str,
  lines: list[dict[str, Any]],
  *,
  event_ids: list[str | None] | None = None,
  event_mode: str | None = None,
) -> list[dict[str, Any]]:
  """Post the new IB and a storno of the old one, mark the old one reversed and move the year's pointer, all or nothing.
  Refused when the year no longer names `expected_old_entry_id`."""
  company, period_ref, old_ref, user = str(company_id), str(period_id), str(expected_old_entry_id), str(user_id)
  caller = await context_user(session)
  if caller is not None and str(caller) != user:
    raise RpcError("unauthorized: user attribution does not match caller", _UNAUTHORIZED)
  writer = await session.execute(
    text("""
      SELECT 1 FROM company_members cm JOIN companies c ON c.id = cm.company_id AND c.archived_at IS NULL
       WHERE cm.company_id = CAST(:c AS uuid) AND cm.user_id = CAST(:u AS uuid) AND cm.role IN ('owner', 'admin', 'member')
    """),
    {"c": company, "u": user},
  )
  if writer.first() is None:
    raise RpcError(f"unauthorized: caller cannot write to company {company}", _UNAUTHORIZED)

  await lock_company(session, company)
  year = {"p": period_ref, "c": company}
  period = (
    (
      await session.execute(
        text("""
          SELECT name, period_start, period_start = CAST(CAST(:day AS text) AS date) AS dated_on_start, is_closed, locked_at,
                 opening_balances_set, opening_balance_entry_id
            FROM fiscal_periods WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE
        """),
        {**year, "day": str(entry_date)},
      )
    )
    .mappings()
    .one_or_none()
  )
  if period is None:
    raise RpcError(f"Fiscal period not found: {period_ref}")
  if period["is_closed"] or period["locked_at"] is not None:
    raise RpcError(f'Cannot replace opening balance in locked/closed fiscal period "{period["name"]}"')
  if period["opening_balances_set"] is not True or str(period["opening_balance_entry_id"]) != old_ref:
    raise RpcError(f"Opening balance changed concurrently for fiscal period {period_ref}", _CHANGED)
  day = period["period_start"]
  if not period["dated_on_start"]:
    raise RpcError(f"Replacement opening balance date must equal fiscal period start {day}")
  lock_date = await session.scalar(text("SELECT bookkeeping_locked_through FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": company})
  if lock_date is not None and day <= lock_date:
    raise RpcError(f"Bookkeeping is locked through {lock_date}")

  old = (
    (
      await session.execute(
        text("""
          SELECT id, status, source_type, source_id, voucher_series, description FROM journal_entries
           WHERE id = CAST(:old AS uuid) AND company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid) FOR UPDATE
        """),
        {**year, "old": old_ref},
      )
    )
    .mappings()
    .one_or_none()
  )
  if old is None or old["status"] != "posted" or old["source_type"] != "opening_balance":
    raise RpcError(f"Expected opening balance is not a posted entry in period {period_ref}")

  if not lines:
    raise RpcError("Replacement opening balance requires at least one line")
  given = json.dumps(lines, default=str)
  totals = (await session.execute(_TOTALS, {"lines": given, "c": company})).one()
  if totals.debit <= 0 or totals.debit != totals.credit:
    raise RpcError(f"Replacement opening balance is not balanced (debit {totals.debit}, credit {totals.credit})")
  if totals.invalid:
    raise RpcError("Replacement opening balance contains an invalid line")

  # The posting port's events, by position, linked to each draft before its number is drawn.
  new_event, storno_event = [*(event_ids or []), None, None][:2]
  draft = {"u": user, **year, "day": day}
  new_id, storno_id = uuid4(), uuid4()
  await session.execute(
    _INSERT_ENTRY,
    {
      **draft,
      "id": new_id,
      "series": voucher_series or "A",
      "description": description,
      "source_type": "opening_balance",
      "source_id": None,
      "reverses": None,
    },
  )
  await link_business_events_to_draft(session, company, new_id, [new_event], "produced", event_mode)
  await session.execute(_INSERT_NEW_LINES, {"entry": new_id, "lines": given})

  await session.execute(
    _INSERT_ENTRY,
    {
      **draft,
      "id": storno_id,
      "series": old["voucher_series"] or "A",
      "description": f"Makulering: {old['description']}",
      "source_type": "storno",
      "source_id": old["source_id"],
      "reverses": old["id"],
    },
  )
  await link_business_events_to_draft(session, company, storno_id, [storno_event], "reversal", event_mode)
  mirrored = await session.execute(_INSERT_STORNO_LINES, {"entry": storno_id, "old": old["id"]})
  if not mirrored.rowcount:  # type: ignore[attr-defined]
    raise RpcError(f"Expected opening balance has no lines: {old['id']}")

  new_number = (await commit_journal_entry(session, company, new_id))["voucher_number"]
  storno_number = (await commit_journal_entry(session, company, storno_id))["voucher_number"]

  # The year's and the old entry's rows are locked above, so these cannot miss.
  await session.execute(
    text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :storno WHERE id = :old"), {"storno": storno_id, "old": old["id"]}
  )
  await _move_pointer(session, year, new_id)
  return [{"new_entry_id": new_id, "storno_entry_id": storno_id, "new_voucher_number": new_number, "storno_voucher_number": storno_number}]


async def _move_pointer(session: AsyncSession, year: dict[str, str], entry_id: UUID | str) -> None:
  """Two steps: enforce_opening_balance_immutability refuses a new entry while the year is flagged as having one."""
  where = "WHERE id = CAST(:p AS uuid) AND company_id = CAST(:c AS uuid)"
  await session.execute(text(f"UPDATE fiscal_periods SET opening_balances_set = false {where}"), year)
  await session.execute(
    text(f"UPDATE fiscal_periods SET opening_balance_entry_id = CAST(CAST(:entry AS text) AS uuid), opening_balances_set = true {where}"),
    {**year, "entry": str(entry_id)},
  )


@as_rpc_error
async def replace_period_opening_balance_link(
  session: AsyncSession, company_id: UUID | str, period_id: UUID | str, new_entry_id: UUID | str, user_id: UUID | str | None = None
) -> None:
  """Point the year at another posted verifikat of the same year. Owner or admin only; `user_id` names the actor only for
  a backend caller, a signed-in one acts as themself."""
  actor = await context_user(session) or user_id
  year = {"p": str(period_id), "c": str(company_id)}
  role = await session.scalar(
    text("SELECT role FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(CAST(:u AS text) AS uuid)"),
    {"c": year["c"], "u": None if actor is None else str(actor)},
  )
  if role not in ("owner", "admin"):
    raise RpcError("Insufficient role to relink opening balance", _UNAUTHORIZED)
  posted = await session.execute(
    text("""
      SELECT 1 FROM journal_entries
       WHERE id = CAST(:e AS uuid) AND company_id = CAST(:c AS uuid) AND fiscal_period_id = CAST(:p AS uuid) AND status = 'posted'
    """),
    {**year, "e": str(new_entry_id)},
  )
  if posted.first() is None:
    raise RpcError(f"New opening balance entry {new_entry_id} is not a posted entry in period {period_id}")
  await _move_pointer(session, year, new_entry_id)
