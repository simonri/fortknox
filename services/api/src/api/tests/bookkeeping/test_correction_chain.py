"""Port of src/lib/core/bookkeeping/__tests__/correction-chain.test.ts (7 cases): api.bookkeeping.correction_chain.

Accounted queued parent rows on a Supabase mock. Here the chains are real journal_entries rows (drafts, whose
correction_of_id / reverses_id may still be set) in the test's transaction, and the walk's reads are counted by
wrapping the session's execute. A broken link is a parent in another company (the walk filters on company_id, as the
mock's `{ data: null, error }` stood for); a cycle is two drafts pointing at each other.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.correction_chain import CORRECTION_CHAIN_GUARD_DEPTH, MAX_CHAIN_WALK, CorrectionChainInfo, correction_chain_depth
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _entry(session: AsyncSession, s: Seeded, *, series: str = "A", number: int = 0) -> UUID:
  return await insert_draft_journal_entry(session, s, voucher_series=series, voucher_number=number)


async def _link(session: AsyncSession, entry_id: UUID, *, correction_of: UUID | None = None, reverses: UUID | None = None) -> None:
  await session.execute(
    text("UPDATE journal_entries SET correction_of_id = :c, reverses_id = :r WHERE id = :id"),
    {"c": correction_of, "r": reverses, "id": entry_id},
  )


def _row(entry_id: UUID, *, correction_of: UUID | str | None = None, reverses: UUID | str | None = None) -> dict[str, Any]:
  return {"id": entry_id, "correction_of_id": correction_of, "reverses_id": reverses}


@contextmanager
def _fetched_ids(session: AsyncSession) -> Iterator[list[str]]:
  """The parent ids the walk read, in order (the mock's fetchedIds)."""
  fetched: list[str] = []
  original = session.execute

  async def execute(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
    if isinstance(params, dict) and "SELECT id, correction_of_id" in str(statement):
      fetched.append(params["id"])
    return await original(statement, params, *args, **kwargs)

  session.execute = execute  # type: ignore[method-assign]
  try:
    yield fetched
  finally:
    del session.execute


class _NoQueries:
  """A session that fails the test on any read."""

  def __getattr__(self, name: str) -> Any:
    raise AssertionError(f"the walk touched the database ({name})")


async def test_returns_depth_0_with_zero_queries_for_an_unchained_entry() -> None:
  info = await correction_chain_depth(_NoQueries(), "company-1", _row(UUID(int=1)))  # type: ignore[arg-type]
  assert info == CorrectionChainInfo(depth=0, root_voucher=None)


async def test_walks_correction_of_id_links_to_the_root_and_reports_its_voucher(session: AsyncSession) -> None:
  # target(c3) -> c2 -> c1 -> orig (root, voucher A7)
  s = await seed_company(session)
  orig = await _entry(session, s, number=7)
  c1 = await _entry(session, s, number=3)
  c2 = await _entry(session, s, number=4)
  await _link(session, c1, correction_of=orig)
  await _link(session, c2, correction_of=c1)
  with _fetched_ids(session) as fetched:
    info = await correction_chain_depth(session, s.company_id, _row(UUID(int=99), correction_of=c2))
  assert info == CorrectionChainInfo(depth=3, root_voucher="A7")
  assert fetched == [str(c2), str(c1), str(orig)]


async def test_follows_reverses_id_when_correction_of_id_is_absent(session: AsyncSession) -> None:
  s = await seed_company(session)
  orig = await _entry(session, s, series="B", number=12)
  info = await correction_chain_depth(session, s.company_id, _row(UUID(int=98), reverses=orig))
  assert info == CorrectionChainInfo(depth=1, root_voucher="B12")


async def test_stops_on_a_broken_link(session: AsyncSession) -> None:
  s = await seed_company(session)
  other = await seed_company(session)
  gone = await _entry(session, other, number=1)  # not in this company: the read finds nothing
  c1 = await _entry(session, s, number=1)
  await _link(session, c1, correction_of=gone)
  info = await correction_chain_depth(session, s.company_id, _row(UUID(int=97), correction_of=c1))
  assert info.depth == 1
  # The walk never reached a parentless node, so no voucher may be presented as the chain root.
  assert info.root_voucher is None


async def test_terminates_on_a_cyclic_chain_instead_of_looping(session: AsyncSession) -> None:
  s = await seed_company(session)
  a = await _entry(session, s, number=1)
  b = await _entry(session, s, number=2)
  await _link(session, b, correction_of=a)
  await _link(session, a, correction_of=b)
  info = await correction_chain_depth(session, s.company_id, _row(a, correction_of=b))
  assert info.depth <= 2


async def test_caps_the_walk_at_max_chain_walk_hops(session: AsyncSession) -> None:
  s = await seed_company(session)
  ids = [await _entry(session, s, number=i + 1) for i in range(MAX_CHAIN_WALK + 5)]
  for i in range(len(ids) - 1):
    await _link(session, ids[i], correction_of=ids[i + 1])
  with _fetched_ids(session) as fetched:
    info = await correction_chain_depth(session, s.company_id, _row(UUID(int=96), correction_of=ids[0]))
  assert info.depth == MAX_CHAIN_WALK
  assert len(fetched) == MAX_CHAIN_WALK
  # Capped before reaching the root: the last node still has a parent.
  assert info.root_voucher is None


async def test_guard_threshold_is_3() -> None:
  # Depth 2 targets (fixing the fix) pass the guard, depth 3+ requires the explicit override.
  assert CORRECTION_CHAIN_GUARD_DEPTH == 3
