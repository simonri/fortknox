"""Port of src/lib/core/bookkeeping/__tests__/recordate-entry.test.ts (7 cases) against
api.bookkeeping.storno_service.recordate_entry, on real rows.

The TS mocked resolvePeriodStatusForDate to choose each target's status; here the status comes from real rows (a
closed fiscal year, the company lock date, no covering period) through the real period_service. The spy on it stays
only where the TS asserted it was, or was not, reached.
"""

from typing import Any

import pytest
from api.bookkeeping import storno_service
from api.bookkeeping.service import CannotCorrectNonPostedError, MeaninglessCorrectionError, NoOpenPeriodForDateError, TargetPeriodClosedError
from api.bookkeeping.storno_service import recordate_entry
from api.tests.bookkeeping.conftest import insert_period
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.journal_fixtures import entry
from api.tests.fixtures.pg import Line, Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ONE_COM = (Line("6230", debit_amount="1008.75"), Line("1930", credit_amount="1008.75"))


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


async def seeded(session: AsyncSession) -> Seeded:
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1930", "6230")
  return s


async def original(session: AsyncSession, s: Seeded, *, status: str = "posted", lines: tuple[Line, ...] = ONE_COM) -> str:
  return str(await entry(session, s, number=1, status=status, description="One.com", entry_date="2026-07-03", lines=lines))


def spy_resolve(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
  calls: list[tuple[Any, ...]] = []
  real = storno_service.resolve_period_status_for_date

  async def spy(*args: Any) -> Any:
    calls.append(args)
    return await real(*args)

  monkeypatch.setattr(storno_service, "resolve_period_status_for_date", spy)
  return calls


async def entries(session: AsyncSession, s: Seeded) -> list[dict[str, Any]]:
  result = await session.execute(
    text(
      "SELECT id::text, source_type, fiscal_period_id::text, entry_date::text FROM journal_entries"
      + " WHERE company_id = :c AND source_type IN ('storno', 'correction')"
    ),
    {"c": s.company_id},
  )
  return sorted((dict(r) for r in result.mappings()), key=lambda r: r["source_type"] != "storno")


class TestRecordateEntry:
  async def test_throws_no_date_change_when_the_new_date_equals_the_current_date(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    orig = await original(session, s)
    calls = spy_resolve(monkeypatch)
    with pytest.raises(MeaninglessCorrectionError) as err:
      await recordate_entry(session, s.company_id, s.user_id, orig, "2026-07-03")
    assert (err.value.code, err.value.reason) == ("MEANINGLESS_CORRECTION", "no_date_change")  # type: ignore[attr-defined]
    # Classification is never reached for a no-op move.
    assert calls == []

  async def test_rejects_a_non_posted_entry(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original(session, s, status="draft")
    with pytest.raises(CannotCorrectNonPostedError):
      await recordate_entry(session, s.company_id, s.user_id, orig, "2025-07-03")

  async def test_refuses_to_move_into_a_closed_fiscal_year(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await insert_period(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", name="2025", is_closed=True)
    orig = await original(session, s)
    with pytest.raises(TargetPeriodClosedError):
      await recordate_entry(session, s.company_id, s.user_id, orig, "2025-07-03")

  async def test_refuses_to_move_into_a_locked_period_and_carries_the_lock_date(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await insert_period(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", name="2025")
    orig = await original(session, s)
    await session.execute(
      text("""
        INSERT INTO company_settings (user_id, company_id, bookkeeping_locked_through) VALUES (:u, :c, '2025-12-31')
        ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """),
      {"u": s.user_id, "c": s.company_id},
    )
    with pytest.raises(Exception) as err:
      await recordate_entry(session, s.company_id, s.user_id, orig, "2025-07-03")
    assert (err.value.code, err.value.lockDate) == ("TARGET_PERIOD_LOCKED", "2025-12-31")  # type: ignore[attr-defined]

  async def test_refuses_when_no_fiscal_period_covers_the_date(self, session: AsyncSession) -> None:
    s = await seeded(session)
    orig = await original(session, s)
    with pytest.raises(NoOpenPeriodForDateError):
      await recordate_entry(session, s.company_id, s.user_id, orig, "2025-07-03")

  async def test_moves_the_entry_storno_in_the_original_period_corrected_in_the_target_period_with_the_new_date(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session)
    p2025 = await insert_period(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", name="2025")
    orig = await original(session, s)
    calls = spy_resolve(monkeypatch)
    result = await recordate_entry(session, s.company_id, s.user_id, orig, "2025-07-03")
    assert result["corrected"]["correction_of_id"] == orig
    assert [(e["source_type"], e["fiscal_period_id"], e["entry_date"]) for e in await entries(session, s)] == [
      ("storno", str(s.fiscal_period_id), "2026-07-03"),
      ("correction", str(p2025), "2025-07-03"),
    ]
    assert [args[1:] for args in calls] == [(s.company_id, "2025-07-03")]

  async def test_the_moved_entry_keeps_every_dimension_of_the_original_lines_custom_dimensions_included(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await insert_period(session, s.company_id, s.user_id, "2025-01-01", "2025-12-31", name="2025")
    bag = {"1": "KS01", "6": "P001", "20": "KUND42"}
    orig = await original(session, s, lines=(Line("6230", debit_amount="1008.75", dimensions=bag), Line("1930", credit_amount="1008.75")))
    await recordate_entry(session, s.company_id, s.user_id, orig, "2025-07-03")
    written = await entries(session, s)
    assert len(written) == 2
    # [0] is the storno, [1] the entry in its new period: both carry the bag.
    for e in written:
      bags = {
        r[0]: r[1]
        for r in await session.execute(
          text("SELECT account_number, dimensions FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid)"), {"e": e["id"]}
        )
      }
      assert bags["6230"] == bag
      assert bags["1930"] == {}
