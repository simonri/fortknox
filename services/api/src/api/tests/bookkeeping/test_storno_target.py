"""Port of src/lib/core/bookkeeping/__tests__/storno-target.test.ts (27 cases): where a storno lands (BFL 5 kap 5 §,
BFNAR 2013:2 p. 2.17-2.18). Inside the original's fiscal year, which must be open, on the original's date unless a
date inside that year is asked for. Past a close, a lock or the company lock date, the person's correction doors move
it to the first open, unlocked period after the original, naming the original.

The TS queued its supabase reads; here they run against real periods, settings and verifikat. A failed read is the
session refusing the statement.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import storno_target
from api.bookkeeping.service import (
  BookkeepingDatabaseError,
  EntryAlreadyReversedError,
  EntryDateOutsideFiscalPeriodError,
  FiscalPeriodNotFoundError,
  NoOpenPeriodForDateError,
  TargetPeriodClosedError,
  TargetPeriodLockedError,
)
from api.bookkeeping.storno_target import (
  StornoTarget,
  assert_storno_target,
  correction_date_in_first_open_period,
  is_standing_storno,
  moved_correction_description,
  moved_storno_description,
  original_voucher_reference,
)
from api.tests.fixtures.pg import (
  Seeded,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_user,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

type State = Literal["open", "closed", "locked"]
type Refuse = Callable[[str], None]

LOCKED_AT = datetime(2026, 2, 1, tzinfo=UTC)


class Books:
  """A company whose posted original is dated 2025-11-15 in the year 2025."""

  def __init__(self, session: AsyncSession, seeded: Seeded, original: UUID) -> None:
    self.session, self.seeded = session, seeded
    self.fp_2025 = str(seeded.fiscal_period_id)
    self.original: dict[str, Any] = {"id": str(original), "fiscal_period_id": self.fp_2025, "entry_date": "2025-11-15", "source_type": "manual"}

  async def set_2025(self, state: State) -> None:
    await self.session.execute(
      text("UPDATE fiscal_periods SET is_closed = :closed, closed_at = CASE WHEN :closed THEN now() END, locked_at = :at WHERE id = :id"),
      {"closed": state == "closed", "at": None if state == "open" else LOCKED_AT, "id": self.seeded.fiscal_period_id},
    )

  async def open_2026(self) -> str:
    return str(await insert_fiscal_period(self.session, self.seeded.user_id, self.seeded.company_id))

  async def lock_through(self, day: date) -> None:
    await self.session.execute(
      text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, :d)"),
      {"c": self.seeded.company_id, "u": self.seeded.user_id, "d": day},
    )

  async def storno(self, voucher_number: int) -> str:
    return str(
      await insert_posted_journal_entry(
        self.session,
        self.seeded,
        voucher_number=voucher_number,
        entry_date=date(2025, 11, 15),
        source_type="storno",
        reverses_id=UUID(self.original["id"]),
      )
    )

  async def target(self, asked: str | None = None, *, move: bool = False, **original: Any) -> StornoTarget:
    return await assert_storno_target(self.session, self.seeded.company_id, {**self.original, **original}, asked, in_first_open_period_when_locked=move)


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> Books:
  user = await insert_user(session)
  company = await insert_company(session, user)
  await insert_company_member(session, company, user, "owner")
  period = await insert_fiscal_period(session, user, company, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  seeded = Seeded(user, company, period)
  return Books(session, seeded, await insert_posted_journal_entry(session, seeded, voucher_number=1, entry_date=date(2025, 11, 15)))


@pytest.fixture
def refuse(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Refuse:
  """The session refuses the statements whose SQL holds the marker."""

  def install(marker: str) -> None:
    real = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if marker in str(statement):
        raise DBAPIError(str(statement), {}, Exception("connection reset"))
      return await real(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)

  return install


@pytest.fixture
def today(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
  return lambda day: monkeypatch.setattr(storno_target, "today_iso_stockholm", lambda: day)


@pytest.mark.asyncio
class TestAssertStornoTarget:
  async def test_defaults_to_the_originals_date_in_an_open_year(self, session: AsyncSession, books: Books) -> None:
    assert await books.target() == StornoTarget("2025-11-15", books.fp_2025, moved=False)
    # The year is read for the company: another company's request finds none.
    other = await seed_company(session)
    with pytest.raises(FiscalPeriodNotFoundError):
      await assert_storno_target(session, other.company_id, books.original)

  async def test_accepts_another_date_inside_the_originals_year(self, books: Books) -> None:
    assert await books.target("2025-12-31") == StornoTarget("2025-12-31", books.fp_2025, moved=False)

  @pytest.mark.parametrize("asked", ["2026-01-10", "2024-12-31"])
  async def test_refuses_a_date_outside_the_originals_year(self, books: Books, asked: str) -> None:
    await books.open_2026()
    with pytest.raises(EntryDateOutsideFiscalPeriodError) as e:
      await books.target(asked)
    err: Any = e.value
    assert (err.entryDate, err.periodName, err.periodStart, err.periodEnd) == (asked, "2025", "2025-01-01", "2025-12-31")

  async def test_refuses_a_closed_year(self, books: Books) -> None:
    await books.set_2025("closed")
    with pytest.raises(TargetPeriodClosedError):
      await books.target()

  async def test_refuses_a_locked_year(self, books: Books) -> None:
    await books.set_2025("locked")
    with pytest.raises(TargetPeriodLockedError) as e:
      await books.target()
    err: Any = e.value
    assert datetime.fromisoformat(err.lockDate) == LOCKED_AT

  async def test_refuses_a_date_on_or_before_the_company_lock_date(self, books: Books) -> None:
    await books.lock_through(date(2025, 11, 30))
    with pytest.raises(TargetPeriodLockedError) as e:
      await books.target()
    err: Any = e.value
    assert err.lockDate == "2025-11-30"

  async def test_fails_closed_when_the_lock_lookup_fails(self, books: Books, refuse: Refuse) -> None:
    refuse("FROM company_settings")
    with pytest.raises(TargetPeriodLockedError):
      await books.target()

  async def test_refuses_when_the_originals_year_cannot_be_read(self, books: Books, refuse: Refuse) -> None:
    refuse("SELECT name")
    with pytest.raises(FiscalPeriodNotFoundError):
      await books.target()

  async def test_refuses_when_a_posted_storno_already_reverses_the_original_before_reading_its_year(self, books: Books, refuse: Refuse) -> None:
    """A storno moved out of a locked year leaves the original 'posted': the posted storno that points at it is what
    says it is done."""
    # A draft storno does not count: only a posted one stands.
    await insert_draft_journal_entry(books.session, books.seeded, entry_date=date(2025, 11, 15), source_type="storno")
    await books.session.execute(text("UPDATE journal_entries SET reverses_id = :o WHERE status = 'draft'"), {"o": books.original["id"]})
    assert (await books.target()).moved is False

    await books.storno(2)
    refuse("FROM fiscal_periods")
    with pytest.raises(EntryAlreadyReversedError):
      await books.target(move=True)

  async def test_refuses_when_the_posted_stornos_cannot_be_read(self, books: Books, refuse: Refuse) -> None:
    refuse("reverses_id")
    with pytest.raises(BookkeepingDatabaseError):
      await books.target()


@pytest.mark.asyncio
class TestInFirstOpenPeriodWhenLocked:
  async def test_moves_the_storno_of_a_closed_year_to_today_in_the_first_open_year(self, books: Books, today: Callable[[str], None]) -> None:
    today("2026-11-24")
    await books.set_2025("closed")
    fp_2026 = await books.open_2026()
    assert await books.target(move=True) == StornoTarget("2026-11-24", fp_2026, moved=True)

  async def test_moves_the_storno_of_a_date_behind_the_company_lock_date_to_after_it_in_the_same_open_year(
    self, books: Books, today: Callable[[str], None]
  ) -> None:
    today("2025-12-10")
    await books.lock_through(date(2025, 11, 30))
    assert await books.target(move=True) == StornoTarget("2025-12-10", books.fp_2025, moved=True)

  async def test_refuses_when_no_fiscal_year_covers_the_first_open_day(self, books: Books, today: Callable[[str], None]) -> None:
    today("2026-11-24")
    await books.set_2025("closed")
    with pytest.raises(NoOpenPeriodForDateError) as e:
      await books.target(move=True)
    err: Any = e.value
    assert err.date == "2026-01-01"

  async def test_refuses_when_the_open_years_cannot_be_read(self, books: Books, refuse: Refuse) -> None:
    await books.set_2025("locked")
    refuse("period_end >= CAST(:d AS text)::date ORDER BY")
    with pytest.raises(BookkeepingDatabaseError) as e:
      await books.target(move=True)
    assert e.value.operation == "load_open_periods"

  async def test_never_moves_a_storno_for_an_asked_date(self, books: Books) -> None:
    await books.set_2025("locked")
    await books.open_2026()
    with pytest.raises(TargetPeriodLockedError):
      await books.target("2025-12-31", move=True)

  @pytest.mark.parametrize("source_type", ["opening_balance", "year_end", "vat_settlement"])
  async def test_never_moves_the_storno_of_a_date_fixed_verifikat(self, books: Books, source_type: str) -> None:
    await books.set_2025("closed")
    await books.open_2026()
    with pytest.raises(TargetPeriodClosedError):
      await books.target(move=True, source_type=source_type)

  async def test_never_moves_when_the_lock_lookup_failed(self, books: Books, refuse: Refuse) -> None:
    await books.open_2026()
    # Only the status lookup's settings read fails: the one a move itself makes would answer.
    refuse("FROM company_settings")
    with pytest.raises(TargetPeriodLockedError):
      await books.target(move=True)


def fy(year: int, state: State) -> dict[str, Any]:
  return {
    "id": f"fp-{year}",
    "period_start": f"{year}-01-01",
    "period_end": f"{year}-12-31",
    "is_closed": state == "closed",
    "locked_at": "2026-02-01T00:00:00Z" if state == "locked" else None,
  }


class TestCorrectionDateInFirstOpenPeriod:
  def test_is_today_when_today_lies_in_the_first_open_period(self) -> None:
    years = [fy(2025, "closed"), fy(2026, "open")]
    assert correction_date_in_first_open_period("2025-11-15", "2026-11-24", None, years) == ("2026-11-24", "fp-2026")

  def test_is_the_first_open_periods_last_day_when_today_is_past_it(self) -> None:
    years = [fy(2025, "locked"), fy(2026, "open"), fy(2027, "open")]
    assert correction_date_in_first_open_period("2025-11-15", "2027-02-03", None, years) == ("2026-12-31", "fp-2026")

  def test_is_the_first_open_day_when_today_is_before_it(self) -> None:
    assert correction_date_in_first_open_period("2026-03-15", "2026-05-02", "2026-06-30", [fy(2026, "open")]) == ("2026-07-01", "fp-2026")

  def test_steps_past_the_lock_date_and_then_every_closed_or_locked_year(self) -> None:
    years = [fy(2027, "open"), fy(2025, "closed"), fy(2026, "locked")]
    assert correction_date_in_first_open_period("2025-03-15", "2027-06-01", "2025-06-30", years) == ("2027-06-01", "fp-2027")

  def test_names_no_year_when_none_covers_the_first_open_day(self) -> None:
    assert correction_date_in_first_open_period("2025-11-15", "2026-11-24", None, [fy(2025, "closed")]) == ("2026-01-01", None)


class TestTheTextsThatNameTheOriginal:
  ORIGINAL = {"voucher_series": "b", "voucher_number": 12, "entry_date": "2025-03-15", "description": "Kontorsmaterial"}

  def test_names_the_voucher_with_its_date(self) -> None:
    assert original_voucher_reference(self.ORIGINAL) == "B12 (2025-03-15)"

  def test_writes_the_storno_text(self) -> None:
    assert moved_storno_description(self.ORIGINAL) == "Storno av verifikat B12 (2025-03-15): Kontorsmaterial"

  def test_writes_the_corrected_verifikats_text_or_keeps_the_persons_own_with_the_reference_after_it(self) -> None:
    default = "Rättelse av verifikat B12 (2025-03-15): Kontorsmaterial"
    assert moved_correction_description(self.ORIGINAL) == default
    assert moved_correction_description(self.ORIGINAL, "   ") == default
    own = moved_correction_description(self.ORIGINAL, " Kontorsmaterial, konto 6110 ")
    assert own == "Kontorsmaterial, konto 6110 (rättelse av verifikat B12 (2025-03-15))"

  def test_trims_the_persons_own_text_as_js_does(self) -> None:
    default = "Rättelse av verifikat B12 (2025-03-15): Kontorsmaterial"
    reference = "(rättelse av verifikat B12 (2025-03-15))"
    assert moved_correction_description(self.ORIGINAL, "\ufeff") == default
    assert moved_correction_description(self.ORIGINAL, "x\ufeff") == f"x {reference}"
    assert moved_correction_description(self.ORIGINAL, "x\x1f") == f"x\x1f {reference}"


@pytest.mark.asyncio
class TestIsStandingStorno:
  async def test_is_true_for_the_first_posted_storno_of_the_original_false_for_a_later_one(self, session: AsyncSession, books: Books) -> None:
    later = await books.storno(3)
    first = await books.storno(2)
    company, original = books.seeded.company_id, books.original["id"]
    assert await is_standing_storno(session, company, original, first) is True
    assert await is_standing_storno(session, company, original, later) is False

  async def test_throws_when_the_stornos_cannot_be_read(self, session: AsyncSession, books: Books, refuse: Refuse) -> None:
    refuse("reverses_id")
    with pytest.raises(BookkeepingDatabaseError):
      await is_standing_storno(session, books.seeded.company_id, books.original["id"], str(uuid4()))
