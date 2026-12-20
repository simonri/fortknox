"""How deep a verifikat sits in a rättelse chain, and which verifikat of it stands (port of
lib/core/bookkeeping/correction-chain.ts, ported early by bookkeeping.api.01 for reverseEntry's chain-depth guard;
liveEntryOf by bookkeeping.delta.18 for the accrual service)."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error

# A storno/rättelse on an entry this many backward hops deep is refused unless the caller opts in (allowDeepChain).
CORRECTION_CHAIN_GUARD_DEPTH = 3
# The walk never follows more links than this (a cycle or a corrupt chain must not loop).
MAX_CHAIN_WALK = 10


@dataclass(frozen=True, slots=True)
class CorrectionChainInfo:
  # Backward hops from the entry to the chain root (0 = not part of a chain).
  depth: int
  # Voucher ref of the chain root (e.g. "A113"), when it was reached.
  root_voucher: str | None


def _parent(row: dict[str, Any]) -> Any:
  # `correction_of_id ?? reverses_id ?? null`
  return row.get("correction_of_id") if row.get("correction_of_id") is not None else row.get("reverses_id")


async def correction_chain_depth(session: AsyncSession, company_id: UUID | str, entry: dict[str, Any]) -> CorrectionChainInfo:
  """Walk correction_of_id / reverses_id backwards from `entry` (a journal_entries row) to the chain root."""
  visited = {str(entry["id"])}
  depth = 0
  root = entry
  parent_id = _parent(entry)

  while parent_id and depth < MAX_CHAIN_WALK:
    if str(parent_id) in visited:
      break
    visited.add(str(parent_id))
    try:
      async with session.begin_nested():
        parent = (
          (
            await session.execute(
              text(
                "SELECT id, correction_of_id, reverses_id, voucher_series, voucher_number FROM journal_entries"
                + " WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"
              ),
              {"id": str(parent_id), "c": str(company_id)},
            )
          )
          .mappings()
          .one_or_none()
        )
    except DBAPIError:
      break
    if parent is None:
      break
    depth += 1
    root = dict(parent)
    parent_id = _parent(root)

  # Only a node with no backward link is the genuine chain root; an early stop (broken link, cycle, MAX_CHAIN_WALK)
  # leaves the last node reached, which is not presented as the root.
  reached_root = _parent(root) is None
  root_voucher = (
    f"{root['voucher_series']}{root['voucher_number']}"
    if depth > 0 and reached_root and root.get("voucher_series") and root.get("voucher_number") is not None
    else None
  )
  return CorrectionChainInfo(depth=depth, root_voucher=root_voucher)


async def corrected_original_of(session: AsyncSession, company_id: UUID | str, entry: dict[str, Any]) -> dict[str, Any] | None:
  """correctedOriginalOf (ported early by bookkeeping.delta.20, whose reverse_entry reads it): the verifikat a chain of
  rättelser corrects, walking correction_of_id only, as {id, source_type, source_id}; None when the walk stopped
  before the root (parent not found, cycle, MAX_CHAIN_WALK). A failed read raises."""
  visited = {str(entry["id"])}
  depth = 0
  root = entry
  parent_id = root.get("correction_of_id")
  while parent_id and depth < MAX_CHAIN_WALK:
    if str(parent_id) in visited:
      break
    visited.add(str(parent_id))
    try:
      async with session.begin_nested():
        parent = (
          (
            await session.execute(
              text(
                "SELECT id::text AS id, correction_of_id::text AS correction_of_id, reverses_id::text AS reverses_id, voucher_series,"
                + " voucher_number, source_type, source_id::text AS source_id FROM journal_entries"
                + " WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c"
              ),
              {"id": str(parent_id), "c": str(company_id)},
            )
          )
          .mappings()
          .one_or_none()
        )
    except DBAPIError as e:
      raise db_error(e, "correction chain: corrected original") from e
    if parent is None:
      break
    depth += 1
    root = dict(parent)
    parent_id = root.get("correction_of_id")
  if root.get("correction_of_id") is not None:
    return None
  return {"id": str(root["id"]), "source_type": root.get("source_type"), "source_id": root.get("source_id")}


@dataclass(slots=True)
class HopBudget:
  """The hops left, shared by every walk of one resolution."""

  hops: int = MAX_CHAIN_WALK + 1


@dataclass(frozen=True, slots=True)
class LiveEntry:
  """`id` of the verifikat posted now; None when there is no single live one, with `exhausted` when the walk ran out of
  budget instead."""

  id: str | None = None
  exhausted: bool = False


async def live_entry_of(session: AsyncSession, company_id: UUID | str, entry_id: str, budget: HopBudget | None = None) -> LiveEntry:
  """liveEntryOf: follow a verifikat forwards through storno corrections (correct_entry links the replacement by
  correction_of_id) to the one that is posted now. No id when there is no single live one (stornoed without a
  replacement, never posted, or missing).

  A register that stores a voucher id (a supplier payment row, an accrual installment) keeps pointing at the original
  after a rättelse, while the books carry the correction: a caller acting on the register's voucher acts on this one."""
  budget = budget or HopBudget()
  seen: set[str] = set()
  current_id = str(entry_id)
  for _hop in range(MAX_CHAIN_WALK + 1):
    if current_id in seen:
      return LiveEntry()
    seen.add(current_id)
    if budget.hops <= 0:
      return LiveEntry(exhausted=True)
    budget.hops -= 1

    try:
      async with session.begin_nested():
        status = (
          await session.execute(
            text("SELECT status FROM journal_entries WHERE company_id = :c AND id = CAST(CAST(:id AS text) AS uuid)"), {"c": str(company_id), "id": current_id}
          )
        ).scalar_one_or_none()
    except DBAPIError as e:
      raise db_error(e, "correction chain: live voucher") from e
    if status == "posted":
      return LiveEntry(id=current_id)
    if status != "reversed":
      return LiveEntry()

    try:
      async with session.begin_nested():
        corrections = (
          (
            await session.execute(
              text("""
                SELECT id::text FROM journal_entries
                 WHERE company_id = :c AND correction_of_id = CAST(CAST(:id AS text) AS uuid) AND status IN ('posted', 'reversed') LIMIT 2
              """),
              {"c": str(company_id), "id": current_id},
            )
          )
          .scalars()
          .all()
        )
    except DBAPIError as e:
      raise db_error(e, "correction chain: voucher correction") from e
    if len(corrections) != 1:
      return LiveEntry()
    current_id = corrections[0]
  return LiveEntry()
