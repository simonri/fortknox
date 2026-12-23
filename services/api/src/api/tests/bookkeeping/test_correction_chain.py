"""Port of src/lib/core/bookkeeping/__tests__/correction-chain.test.ts (17 cases): api.bookkeeping.correction_chain.

Accounted queued parent rows on a Supabase mock. Here the chains are real journal_entries rows (drafts, whose
correction_of_id / reverses_id may still be set) in the test's transaction, and the walk's reads are counted by
wrapping the session's execute. A broken link is a parent in another company (the walk filters on company_id, as the
mock's `{ data: null, error }` stood for); a cycle is two drafts pointing at each other.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.correction_chain import (
  CORRECTION_CHAIN_GUARD_DEPTH,
  MAX_CHAIN_WALK,
  CorrectionChainInfo,
  HopBudget,
  LiveEntry,
  corrected_original_of,
  correction_chain_depth,
  correction_chain_root,
  live_entry_of,
)
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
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
    if isinstance(params, dict) and "reverses_id" in str(statement) and str(statement).startswith("SELECT id"):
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


async def _source(session: AsyncSession, entry_id: UUID, source_type: str, source_id: UUID | None = None, *, status: str = "draft") -> None:
  """The source columns and status of a chain's row, past the immutability triggers (the chain is only read)."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(
    text("UPDATE journal_entries SET source_type = :t, source_id = :s, status = :st WHERE id = :id"),
    {"t": source_type, "s": source_id, "st": status, "id": entry_id},
  )
  await session.execute(text("SET LOCAL session_replication_role = origin"))


class TestCorrectionChainRoot:
  """Extra: upstream covers correctionChainRoot through voucher-owner.test.ts (bookkeeping.api.17)."""

  async def test_follows_a_storno_and_a_correction_to_the_original_with_its_source_columns(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    orig, correction, invoice = await _entry(session, s, number=1), await _entry(session, s, number=2), uuid4()
    await _source(session, orig, "invoice_created", invoice)
    await _source(session, correction, "correction")
    await _link(session, correction, correction_of=orig)
    root = await correction_chain_root(session, s.company_id, _row(uuid4(), reverses=correction))
    assert root == {"id": str(orig), "source_type": "invoice_created", "source_id": str(invoice)}

  async def test_answers_none_when_the_walk_stopped_before_the_root(self, session: AsyncSession) -> None:
    s, other = await seed_company(session), await seed_company(session)
    foreign = await _entry(session, other, number=1)
    assert await correction_chain_root(session, s.company_id, _row(uuid4(), reverses=foreign)) is None

  async def test_an_entry_outside_any_chain_is_its_own_root_with_no_read(self) -> None:
    entry = {**_row("e-1"), "source_type": "manual", "source_id": None}  # type: ignore[arg-type]
    root = await correction_chain_root(_NoQueries(), "company-1", entry)  # type: ignore[arg-type]
    assert root == {"id": "e-1", "source_type": "manual", "source_id": None}


class TestCorrectedOriginalOf:
  async def test_answers_the_verifikat_a_correction_corrects_with_its_source_columns_in_one_read(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    orig, invoice = await _entry(session, s, number=1), uuid4()
    await _source(session, orig, "supplier_invoice_registered", invoice)
    with _fetched_ids(session) as fetched:
      root = await corrected_original_of(session, s.company_id, _row(uuid4(), correction_of=orig))
    assert root == {"id": str(orig), "source_type": "supplier_invoice_registered", "source_id": str(invoice)}
    assert fetched == [str(orig)]

  async def test_follows_a_correction_of_a_correction_back_to_the_first_verifikat_that_corrects_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    orig, c1, invoice = await _entry(session, s, number=1), await _entry(session, s, number=2), uuid4()
    await _link(session, c1, correction_of=orig)
    await _source(session, c1, "correction")
    await _source(session, orig, "invoice_paid", invoice)
    with _fetched_ids(session) as fetched:
      root = await corrected_original_of(session, s.company_id, _row(uuid4(), correction_of=c1))
    assert root == {"id": str(orig), "source_type": "invoice_paid", "source_id": str(invoice)}
    assert fetched == [str(c1), str(orig)]

  async def test_ends_at_a_storno_a_correction_corrects_without_following_its_reverses_id(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    orig, storno, invoice = await _entry(session, s, number=1), await _entry(session, s, number=2), uuid4()
    await _link(session, storno, reverses=orig)
    await _source(session, storno, "storno", invoice)
    with _fetched_ids(session) as fetched:
      root = await corrected_original_of(session, s.company_id, _row(uuid4(), correction_of=storno))
    assert root == {"id": str(storno), "source_type": "storno", "source_id": str(invoice)}
    assert fetched == [str(storno)]

  async def test_answers_none_when_the_parent_is_not_found(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await corrected_original_of(session, s.company_id, _row(uuid4(), correction_of=uuid4())) is None

  async def test_raises_when_a_read_fails_so_a_refusal_is_not_skipped_on_a_guess(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seed_company(session)

    async def execute(*args: Any, **kwargs: Any) -> Any:
      raise OperationalError("SELECT", {}, Exception("timeout"))

    monkeypatch.setattr(session, "execute", execute)
    with pytest.raises(Exception, match="timeout"):
      await corrected_original_of(session, s.company_id, _row(uuid4(), correction_of=uuid4()))

  async def test_answers_none_when_the_walk_is_capped_before_the_root(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    ids = [await _entry(session, s, number=i + 1) for i in range(MAX_CHAIN_WALK + 5)]
    for i in range(len(ids) - 1):
      await _link(session, ids[i], correction_of=ids[i + 1])
    with _fetched_ids(session) as fetched:
      assert await corrected_original_of(session, s.company_id, _row(uuid4(), correction_of=ids[0])) is None
    assert len(fetched) == MAX_CHAIN_WALK


class TestLiveEntryOf:
  async def test_answers_a_posted_verifikat_with_itself_in_one_read(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    e1 = await _entry(session, s, number=1)
    await _source(session, e1, "manual", status="posted")
    budget = HopBudget()
    assert await live_entry_of(session, s.company_id, str(e1), budget) == LiveEntry(id=str(e1))
    assert budget.hops == HopBudget().hops - 1

  async def test_follows_a_rattelse_of_a_rattelse_to_the_posted_correction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    e1, c1, c2 = [await _entry(session, s, number=n) for n in (1, 2, 3)]
    await _link(session, c1, correction_of=e1)
    await _link(session, c2, correction_of=c1)
    await _source(session, e1, "manual", status="reversed")
    await _source(session, c1, "correction", status="reversed")
    await _source(session, c2, "correction", status="posted")
    assert await live_entry_of(session, s.company_id, str(e1)) == LiveEntry(id=str(c2))

  async def test_answers_none_for_a_storno_without_a_correction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    e1 = await _entry(session, s, number=1)
    await _source(session, e1, "manual", status="reversed")
    assert await live_entry_of(session, s.company_id, str(e1)) == LiveEntry()

  async def test_answers_exhausted_when_the_shared_hop_budget_runs_out(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    e1, c1 = await _entry(session, s, number=1), await _entry(session, s, number=2)
    await _link(session, c1, correction_of=e1)
    await _source(session, e1, "manual", status="reversed")
    await _source(session, c1, "correction", status="posted")
    assert await live_entry_of(session, s.company_id, str(e1), HopBudget(hops=1)) == LiveEntry(exhausted=True)
