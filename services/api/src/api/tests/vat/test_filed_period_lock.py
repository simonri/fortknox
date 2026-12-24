"""Port of src/lib/vat/__tests__/filed-period-lock.test.ts: what the Moms page says about the books beside a filed period, and
when it offers the lock. The verdict is the ledger's (period_lock_verdict); these cases pin what each becomes on the page."""

from typing import Any

import pytest
from api.tests.vat.conftest import Filer, MakeFiler
from api.vat.filed_period_lock import FiscalYearLockFacts, filed_period_lock, read_filed_period_lock
from api.vat.filing_settings_repository import VatLockFactsRepository
from sqlalchemy import text


def year(start: str, end: str, *, is_closed: bool = False, locked_at: str | None = None) -> FiscalYearLockFacts:
  return {"id": f"fy-{start}", "period_start": start, "period_end": end, "is_closed": is_closed, "locked_at": locked_at}


CLOSED_2025 = year("2025-01-01", "2025-12-31", is_closed=True)
OPEN_2025 = year("2025-01-01", "2025-12-31")
YEAR_2026 = year("2026-01-01", "2026-12-31")
YEARS = [CLOSED_2025, YEAR_2026]
Q3_END = "2026-09-30"


def offer(through: str, open_year_end: str | None = None) -> dict[str, Any]:
  return {"state": "open", "lock_through": through, "open_year_end": open_year_end}


class TestFiledPeriodLock:
  def test_offers_the_lock_through_the_last_day_when_no_lock_date_is_set(self) -> None:
    assert filed_period_lock(Q3_END, None, YEARS) == offer(Q3_END)

  def test_offers_it_when_the_lock_date_stops_short_even_by_one_day(self) -> None:
    assert filed_period_lock(Q3_END, "2026-06-30", YEARS) == offer(Q3_END)
    assert filed_period_lock(Q3_END, "2026-09-29", YEARS) == offer(Q3_END)

  def test_reads_locked_on_the_last_day_itself(self) -> None:
    assert filed_period_lock(Q3_END, Q3_END, YEARS) == {"state": "locked", "through": Q3_END}

  def test_names_the_real_lock_date_past_the_period(self) -> None:
    assert filed_period_lock(Q3_END, "2026-10-31", YEARS) == {"state": "locked", "through": "2026-10-31"}

  def test_offers_nothing_in_a_closed_rakenskapsar(self) -> None:
    assert filed_period_lock("2025-12-31", None, YEARS) == {"state": "year_shut"}
    assert filed_period_lock("2025-12-31", "2025-06-30", YEARS) == {"state": "year_shut"}

  def test_offers_nothing_in_a_locked_rakenskapsar_either(self) -> None:
    assert filed_period_lock(Q3_END, None, [{**YEAR_2026, "locked_at": "2026-10-05T08:00:00Z"}]) == {"state": "year_shut"}

  def test_lets_the_lock_date_speak_first_when_both_cover_the_day(self) -> None:
    assert filed_period_lock("2025-12-31", "2026-03-31", YEARS) == {"state": "locked", "through": "2026-03-31"}

  def test_judges_a_helarsmoms_period_by_the_last_day_of_its_rakenskapsar(self) -> None:
    broken = [year("2025-07-01", "2026-06-30")]
    # The period ends on the last day of a year that is not closed: its bokslut would be held.
    assert filed_period_lock("2026-06-30", "2026-05-31", broken) == offer("2026-06-30", "2026-06-30")
    assert filed_period_lock("2026-06-30", "2026-06-30", broken) == {"state": "locked", "through": "2026-06-30"}

  def test_offers_the_lock_when_no_rakenskapsar_on_record_covers_the_day(self) -> None:
    # 2026 ends before that day and is not closed: named.
    assert filed_period_lock("2027-03-31", None, YEARS) == offer("2027-03-31", "2026-12-31")


class TestAnUnclosedRakenskapsarBehindTheLock:
  """A year that is not closed yet and ends on or before the day to lock through cannot get its bokslut booked behind the
  lock, so the offer carries that year's last day."""

  def test_names_the_year_when_january_is_filed_before_last_year_is_closed(self) -> None:
    assert filed_period_lock("2026-01-31", None, [OPEN_2025, YEAR_2026]) == offer("2026-01-31", "2025-12-31")

  def test_names_it_when_the_period_ends_on_the_last_day_of_its_own_open_year(self) -> None:
    assert filed_period_lock("2026-12-31", "2026-09-30", YEARS) == offer("2026-12-31", "2026-12-31")

  def test_names_the_newest_when_several_are_open(self) -> None:
    years = [year("2024-01-01", "2024-12-31"), OPEN_2025, YEAR_2026]
    assert filed_period_lock("2026-03-31", None, years) == offer("2026-03-31", "2025-12-31")

  def test_names_none_when_every_earlier_year_is_closed(self) -> None:
    assert filed_period_lock(Q3_END, None, YEARS) == offer(Q3_END)

  def test_counts_a_year_that_is_locked_but_not_closed(self) -> None:
    locked: FiscalYearLockFacts = {**OPEN_2025, "locked_at": "2026-01-15T08:00:00Z"}
    assert filed_period_lock("2026-01-31", None, [locked, YEAR_2026]) == offer("2026-01-31", "2025-12-31")


async def lock_through(filer: Filer, day: str | None) -> None:
  await filer.session.execute(
    text("UPDATE company_settings SET bookkeeping_locked_through = CAST(CAST(:d AS text) AS date) WHERE company_id = :c"), {"d": day, "c": filer.company_id}
  )


@pytest.mark.asyncio
class TestReadFiledPeriodLock:
  """The MCP tools hold neither the settings nor the fiscal years: they read the two facts and get the page's verdict."""

  async def test_answers_what_filed_period_lock_answers_for_the_stored_facts(self, filer: Filer) -> None:
    await filer.years(("2025-01-01", "2025-12-31"), ("2026-01-01", "2026-12-31"))
    await lock_through(filer, "2026-06-30")
    assert await read_filed_period_lock(filer.session, filer.company_id, Q3_END) == offer(Q3_END, "2025-12-31")
    await lock_through(filer, "2026-10-31")
    assert await read_filed_period_lock(filer.session, filer.company_id, Q3_END) == {"state": "locked", "through": "2026-10-31"}

  async def test_reads_only_the_company_its_caller_names(self, make_filer: MakeFiler) -> None:
    other = await make_filer()
    await other.years(("2025-01-01", "2025-12-31"))
    await lock_through(other, "2026-10-31")
    filer = await make_filer()
    await filer.years(("2026-01-01", "2026-12-31"))
    assert await read_filed_period_lock(filer.session, filer.company_id, Q3_END) == offer(Q3_END)

  async def test_takes_a_company_with_no_settings_row_or_years_as_not_locked(self, filer: Filer) -> None:
    await filer.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": filer.company_id})
    assert await read_filed_period_lock(filer.session, filer.company_id, Q3_END) == offer(Q3_END)

  @pytest.mark.parametrize("read", ["locked_through", "list_fiscal_years"])
  async def test_answers_none_when_a_fact_could_not_be_read(self, filer: Filer, monkeypatch: pytest.MonkeyPatch, read: str) -> None:
    async def fail(repository: VatLockFactsRepository) -> Any:
      await repository.session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(VatLockFactsRepository, read, fail)
    assert await read_filed_period_lock(filer.session, filer.company_id, Q3_END) is None
    # The caller's transaction survives the failed read.
    assert (await filer.session.execute(text("SELECT 1"))).scalar_one() == 1
