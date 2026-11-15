"""Port of src/app/api/bookkeeping/journal-entries/__tests__/list-filters.pg.test.ts.

The p_exclude_draft / p_collapse_corrections / p_series parameters of list_fiscal_period_entries_with_related
(migrations 20260621130500, 20260629160000, 20260927201017) and its same-date tiebreak (#972):

- exclude_draft keeps drafts off the committed list; an explicit status='draft' still returns them.
- collapse_corrections renders a correction group as one row, the live correction; a pure storno (no correction)
  stays visible with its original (#3149).
- series filters inside the query, so total_count is the filtered count and pagination holds (#798).

needs_stub: the RPC is bookkeeping's python_service, so every case calls
api.bookkeeping.service.list_fiscal_period_entries_with_related with the expected values kept. The headers are
inserted directly with their final status and balanced lines in the same transaction, as Accounted's helper did.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.service import list_fiscal_period_entries_with_related
from api.tests.fixtures.pg import Seeded, commit_checks, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.bookkeeping.service.list_fiscal_period_entries_with_related")]


async def _insert_entry(
  session: AsyncSession,
  seeded: Seeded,
  *,
  status: str,
  source_type: str,
  voucher_number: int,
  description: str,
  voucher_series: str = "A",
  entry_date: date = date(2026, 6, 1),
  reverses_id: UUID | None = None,
  correction_of_id: UUID | None = None,
  with_lines: bool = False,
) -> UUID:
  entry_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO journal_entries
        (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type,
         status, reverses_id, correction_of_id)
      VALUES (:id, :u, :c, :fp, :n, :series, :d, :description, :source_type, :status, :reverses_id, :correction_of_id)
    """),
    {
      "id": entry_id,
      "u": seeded.user_id,
      "c": seeded.company_id,
      "fp": seeded.fiscal_period_id,
      "n": voucher_number,
      "series": voucher_series,
      "d": entry_date,
      "description": description,
      "source_type": source_type,
      "status": status,
      "reverses_id": reverses_id,
      "correction_of_id": correction_of_id,
    },
  )
  if with_lines:
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount)
        VALUES (:je, '1930', 1000, 0), (:je, '3001', 0, 1000)
      """),
      {"je": entry_id},
    )
  await commit_checks(session)
  return entry_id


async def _list(
  session: AsyncSession,
  seeded: Seeded,
  *,
  status: str | None = None,
  exclude_draft: bool = False,
  collapse: bool = False,
  series: str | None = None,
  limit: int = 100,
  sort_date: Any = "desc",
) -> list[tuple[dict[str, Any], int]]:
  return await list_fiscal_period_entries_with_related(
    session,
    seeded.company_id,
    seeded.fiscal_period_id,
    include_related=True,
    status=status,
    sort_date=sort_date,
    limit=limit,
    offset=0,
    exclude_draft=exclude_draft,
    collapse_corrections=collapse,
    series=series,
  )


def _ids(rows: list[tuple[dict[str, Any], int]]) -> list[str]:
  return [entry["id"] for entry, _ in rows]


async def test_excludes_drafts_and_collapses_a_correction_group_to_the_live_correction(session: AsyncSession) -> None:
  s = await seed_company(session)
  posted = await _insert_entry(session, s, status="posted", source_type="manual", voucher_number=10, with_lines=True, description="Plain posted")
  draft = await _insert_entry(session, s, status="draft", source_type="manual", voucher_number=0, description="Draft")
  # Correction group: the original is reversed, the storno reverses it, the correction replaces it.
  original = await _insert_entry(session, s, status="reversed", source_type="manual", voucher_number=11, with_lines=True, description="Original")
  storno = await _insert_entry(
    session, s, status="posted", source_type="storno", voucher_number=12, reverses_id=original, with_lines=True, description="Storno"
  )
  correction = await _insert_entry(
    session, s, status="posted", source_type="correction", voucher_number=13, correction_of_id=original, with_lines=True, description="Correction"
  )

  # Default (no filters): every row shows.
  every = await _list(session, s)
  assert {str(i) for i in (posted, draft, original, storno, correction)} <= set(_ids(every))
  assert int(every[0][1]) == 5

  # Committed list: drafts, stornos and reversed-corrected originals hidden.
  filtered = await _list(session, s, exclude_draft=True, collapse=True)
  ids = _ids(filtered)
  assert {str(posted), str(correction)} <= set(ids)
  assert str(draft) not in ids
  assert str(storno) not in ids
  assert str(original) not in ids
  assert int(filtered[0][1]) == 2


async def test_keeps_a_pure_storno_visible_under_collapse_corrections(session: AsyncSession) -> None:
  s = await seed_company(session)
  # Two-row group: a duplicate reversed and never replaced. The storno is the only row carrying its voucher number.
  duplicate = await _insert_entry(session, s, status="reversed", source_type="manual", voucher_number=43, with_lines=True, description="Duplicate")
  pure_storno = await _insert_entry(
    session, s, status="posted", source_type="storno", voucher_number=44, reverses_id=duplicate, with_lines=True, description="Storno of duplicate"
  )
  # Three-row group beside it: still folds to the live correction.
  original = await _insert_entry(session, s, status="reversed", source_type="manual", voucher_number=45, with_lines=True, description="Original")
  storno = await _insert_entry(
    session, s, status="posted", source_type="storno", voucher_number=46, reverses_id=original, with_lines=True, description="Storno"
  )
  correction = await _insert_entry(
    session, s, status="posted", source_type="correction", voucher_number=47, correction_of_id=original, with_lines=True, description="Correction"
  )

  collapsed = await _list(session, s, collapse=True, sort_date="asc")
  ids = _ids(collapsed)
  assert ids == [str(duplicate), str(pure_storno), str(correction)]
  assert str(original) not in ids
  assert str(storno) not in ids
  # The series reads 43, 44, 47: no hole where the pure storno sits.
  assert [entry["voucher_number"] for entry, _ in collapsed] == [43, 44, 47]
  assert int(collapsed[0][1]) == 3


async def test_still_returns_drafts_when_status_draft_is_requested_explicitly(session: AsyncSession) -> None:
  s = await seed_company(session)
  await _insert_entry(session, s, status="posted", source_type="manual", voucher_number=10, with_lines=True, description="Posted")
  draft = await _insert_entry(session, s, status="draft", source_type="manual", voucher_number=0, description="Draft")
  # exclude_draft must not cancel the explicit ask.
  assert _ids(await _list(session, s, status="draft", exclude_draft=True)) == [str(draft)]


async def test_filters_by_voucher_series_with_a_total_count_over_the_filtered_set(session: AsyncSession) -> None:
  s = await seed_company(session)
  for n in (1, 2):
    await _insert_entry(session, s, status="posted", source_type="manual", voucher_number=n, voucher_series="A", with_lines=True, description=f"A{n}")
  for n in (1, 2, 3):
    await _insert_entry(session, s, status="posted", source_type="manual", voucher_number=n, voucher_series="B", with_lines=True, description=f"B{n}")

  assert int((await _list(session, s))[0][1]) == 5

  series_b = await _list(session, s, series="B")
  assert len(series_b) == 3
  assert all(entry["voucher_series"] == "B" for entry, _ in series_b)
  assert int(series_b[0][1]) == 3

  # #798: a page smaller than the filtered set truncates, but total_count still reports the full filtered count.
  first_page = await _list(session, s, series="B", limit=2)
  assert len(first_page) == 2
  assert int(first_page[0][1]) == 3


async def test_tiebreaks_same_date_vouchers_in_the_date_sort_direction(session: AsyncSession) -> None:
  s = await seed_company(session)
  spec = [(4, "06-01"), (5, "06-07"), (6, "06-07"), (7, "06-07"), (8, "06-08"), (9, "06-09"), (10, "06-10"), (11, "06-10"), (12, "06-10"), (13, "06-11")]
  for n, day in spec:
    await _insert_entry(
      session, s, status="posted", source_type="manual", voucher_number=n, entry_date=date.fromisoformat(f"2026-{day}"), with_lines=True, description=f"A{n}"
    )

  desc = await _list(session, s, sort_date="desc")
  assert [entry["voucher_number"] for entry, _ in desc] == [13, 12, 11, 10, 9, 8, 7, 6, 5, 4]
  asc = await _list(session, s, sort_date="asc")
  assert [entry["voucher_number"] for entry, _ in asc] == [4, 5, 6, 7, 8, 9, 10, 11, 12, 13]
