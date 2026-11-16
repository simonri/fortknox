"""How deep a verifikat sits in a rättelse chain (port of lib/core/bookkeeping/correction-chain.ts, ported early by
bookkeeping.api.01 for reverseEntry's chain-depth guard)."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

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
