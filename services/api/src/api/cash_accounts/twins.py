"""Reconnect duplicates: one bank account on two cash_accounts rows (port of src/lib/cash-accounts/twins.ts). Which rows
those are and which one stands for the account going forward."""

from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.ledger_slots import physical_account_key

log = structlog.get_logger("cash-accounts")


async def read_physical_keys(session: AsyncSession, company_id: UUID | str, ids: Iterable[UUID | str | None]) -> dict[str, str]:
  """The physical_key_by_id same_cash_account needs for these row ids. Read only when they name a second account, which
  few rows do. A failed read answers no keys: the rows then read as two accounts, the guard's fail-open answer."""
  distinct = list(dict.fromkeys(str(i) for i in ids if i))
  if len(distinct) < 2:
    return {}
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("SELECT id, iban, currency FROM cash_accounts WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[]))"), {"c": company_id, "ids": distinct}
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    log.warning("physical account keys read failed; rows read as two accounts", companyId=str(company_id), error=str(e.orig))
    return {}
  return {str(row["id"]): key for row in rows if (key := physical_account_key(row))}


async def ledgers_with_posted_lines(session: AsyncSession, company_id: UUID | str, ledgers: Sequence[str]) -> set[str]:
  """The subset of `ledgers` with at least one line on a posted or reversed verifikat."""
  if not ledgers:
    return set()
  rows = await session.execute(
    text("""SELECT DISTINCT l.account_number FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
        WHERE e.company_id = :c AND e.status IN ('posted', 'reversed') AND l.account_number = ANY(:ledgers)"""),
    {"c": company_id, "ledgers": list(ledgers)},
  )
  return {r.account_number for r in rows}


def pick_keeper[T: Mapping[str, Any]](rows: Sequence[T], posted_ledgers: AbstractSet[str]) -> T | None:
  """Which of several rows for ONE physical account is the account going forward: the one whose ledger carries
  posted lines, then the primary, then the oldest. None when more than one ledger carries posted lines."""
  with_history = [r for r in rows if r["ledger_account"] in posted_ledgers]
  if len(with_history) > 1:
    return None
  if len(with_history) == 1:
    return with_history[0]
  primary = next((r for r in rows if r.get("is_primary")), None)
  if primary is not None:
    return primary
  ordered = sorted(rows, key=lambda r: (str(r["created_at"]), str(r["id"])))
  return ordered[0] if ordered else None


async def superseded_twins(session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
  """Reconnect duplicates among `rows`: row id -> the row that stands for the account going forward (pick_keeper), so
  every list counts and signs the account on one row; a caller folds the ids away, it never drops them from the books. An
  account split over two ledgers has no keeper, and a failed read has no answer: their rows are not folded."""
  by_account: dict[str, list[Mapping[str, Any]]] = {}
  for row in rows:
    key = physical_account_key(row)
    if key:
      by_account.setdefault(key, []).append(row)
  groups = [group for group in by_account.values() if len(group) > 1]
  if not groups:
    return {}
  try:
    async with session.begin_nested():
      posted = await ledgers_with_posted_lines(session, company_id, [row["ledger_account"] for group in groups for row in group])
  except DBAPIError as e:
    log.warning("twin ledger read failed; no row is folded", companyId=str(company_id), error=str(e.orig))
    return {}
  superseded: dict[str, str] = {}
  for group in groups:
    keeper = pick_keeper(group, posted)
    if keeper is None:
      continue
    for row in group:
      if str(row["id"]) != str(keeper["id"]):
        superseded[str(row["id"])] = str(keeper["id"])
  return superseded
