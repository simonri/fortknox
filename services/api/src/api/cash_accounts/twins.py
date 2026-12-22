"""Reconnect duplicates: one bank account on two cash_accounts rows (port of supersededTwins from
src/lib/cash-accounts/twins.ts; ledgersWithPostedLines and pickKeeper are api.cash_accounts.psd2's)."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.cash_accounts.psd2 import ledgers_with_posted_lines, pick_keeper
from api.cash_accounts.service import physical_account_key
from api.common.logger import create_logger

log = create_logger("cash-accounts")


async def superseded_twins(session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]]) -> dict[str, str]:
  """supersededTwins: row id -> the row that stands for the account going forward (pick_keeper), so every list counts
  and signs the account on one row; a caller folds the ids away, it never drops them from the books. An account split
  over two ledgers has no keeper, and a failed read has no answer: their rows are not folded."""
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
  except Exception as err:
    log.warn("twin ledger read failed; no row is folded", {"companyId": str(company_id), "error": str(err)})
    return {}
  superseded: dict[str, str] = {}
  for group in groups:
    keeper = pick_keeper(group, posted)
    if keeper is None:
      continue
    superseded.update({str(row["id"]): str(keeper["id"]) for row in group if row["id"] != keeper["id"]})
  return superseded
