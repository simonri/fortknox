"""How deep a verifikat sits in a rättelse chain, and which verifikat of it stands (port of
lib/core/bookkeeping/correction-chain.ts, at f55bc8614 since bookkeeping.delta.26)."""

from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_series_resolver import format_voucher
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


@dataclass(frozen=True, slots=True)
class _ChainWalk:
  depth: int
  root: dict[str, Any]
  # Only a node with no backward link is the genuine chain root; an early stop (broken link, cycle, MAX_CHAIN_WALK)
  # leaves the last node reached.
  reached_root: bool
  # The failed read that ended the walk, other than a parent not found.
  read_error: DBAPIError | None = None


async def _walk_to_chain_root(
  session: AsyncSession, company_id: UUID | str, entry: dict[str, Any], links: Literal["both", "correction"] = "both"
) -> _ChainWalk:
  """Walk correction_of_id / reverses_id backwards from `entry` (a journal_entries row), one query per hop, capped at
  MAX_CHAIN_WALK; an entry with no links costs none. `links` "correction" follows correction_of_id alone, so the walk
  ends at a storno instead of passing it."""

  def back_link(row: dict[str, Any]) -> Any:
    correction_of = row.get("correction_of_id")
    return correction_of if correction_of is not None or links == "correction" else row.get("reverses_id")

  visited = {str(entry["id"])}
  depth = 0
  root = entry
  parent_id = back_link(entry)
  read_error: DBAPIError | None = None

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
      read_error = e
      break
    if parent is None:
      break
    depth += 1
    root = dict(parent)
    parent_id = back_link(root)

  return _ChainWalk(depth, root, back_link(root) is None, read_error)


async def correction_chain_depth(session: AsyncSession, company_id: UUID | str, entry: dict[str, Any]) -> CorrectionChainInfo:
  """How many backward hops `entry` sits from its chain root, and the root's voucher ref."""
  walk = await _walk_to_chain_root(session, company_id, entry)
  root = walk.root
  # Presenting a node short of the root as the root would mislead.
  named = walk.depth > 0 and walk.reached_root and root.get("voucher_series") and root.get("voucher_number") is not None
  return CorrectionChainInfo(depth=walk.depth, root_voucher=format_voucher(root) if named else None)


def _root_with_source(walk: _ChainWalk) -> dict[str, Any] | None:
  """CorrectionChainRoot: {id, source_type, source_id}, or None when the walk stopped before the root."""
  if not walk.reached_root:
    return None
  return {"id": str(walk.root["id"]), "source_type": walk.root.get("source_type"), "source_id": walk.root.get("source_id")}


async def correction_chain_root(session: AsyncSession, company_id: UUID | str, entry: dict[str, Any]) -> dict[str, Any] | None:
  """correctionChainRoot: the original a storno or correction descends from, with its own source columns: a storno is
  booked as 'storno' and a correction as 'correction', so what the chain books (an invoice, a periodisering) is read off
  its root. An entry outside any chain is its own root. None when the walk stopped before the root (broken link, cycle,
  MAX_CHAIN_WALK)."""
  return _root_with_source(await _walk_to_chain_root(session, company_id, entry))


async def corrected_original_of(session: AsyncSession, company_id: UUID | str, entry: dict[str, Any]) -> dict[str, Any] | None:
  """correctedOriginalOf: the verifikat a correction corrects, followed back over correction_of_id alone, through
  corrections of corrections, to the first one that corrects nothing. Unlike correction_chain_root it does not continue
  over a storno's reverses_id: a correction of a storno corrects that storno. None when the walk stopped before the root
  (parent not found, cycle, MAX_CHAIN_WALK); raises when a read fails."""
  walk = await _walk_to_chain_root(session, company_id, entry, "correction")
  if walk.read_error is not None:
    raise db_error(walk.read_error, "correction chain: corrected original") from walk.read_error
  return _root_with_source(walk)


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
