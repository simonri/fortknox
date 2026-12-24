"""Ports of the bank-sync lib suites whose subjects were ported early:

- src/lib/bank-sync/__tests__/books-start.test.ts (11 cases): the books' start and the clamp of a first import;
- src/lib/bank-sync/__tests__/card-hold.test.ts (2 cases): isNordeaCardHold;
- src/lib/bank-sync/__tests__/post-sync-sweep.test.ts (4 cases): sweepAfterOverlappingSync;
- src/lib/bank-feed/__tests__/unended-consents.test.ts (2 cases): unendedBatch.

The books-start reads and the sweep's stamp run against the database; the sweep itself is replaced as in the TS."""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.logger import create_test_logger
from api.models.user import User
from api.reconciliation import service as reconciliation
from api.reconciliation.unattended_sweep import UnattendedSweepResult
from api.tests.banking.conftest import refuse, replica
from api.transactions import post_sync_sweep
from api.transactions.bank_card_hold import is_nordea_card_hold
from api.transactions.bank_feed_unended_consents import unended_batch
from api.transactions.books_start import books_start_from, clamp_to_books_start, resolve_books_start
from api.transactions.post_sync_sweep import sweep_after_overlapping_sync
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TODAY = "2026-11-04"
NOW = datetime(2026, 11, 4, 10, tzinfo=UTC).timestamp() * 1000


class Log:
  def __init__(self) -> None:
    self.warnings: list[tuple[str, dict[str, Any]]] = []

  def warn(self, message: str, meta: dict[str, Any]) -> None:
    self.warnings.append((message, meta))

  def info(self, *_: Any) -> None: ...


class TestBooksStartFrom:
  def start(self, first_period: str | None, imported: str | None, own: str | None) -> str | None:
    return books_start_from(first_period_start=first_period, last_imported_date=imported, first_own_entry_date=own, today=TODAY)

  def test_starts_the_day_after_the_last_imported_verifikat_else_at_the_first_fiscal_period(self) -> None:
    assert self.start("2024-01-01", "2025-12-31", None) == "2026-01-01"
    assert self.start("2026-01-01", None, None) == "2026-01-01"

  def test_takes_a_migration_cutoff_inside_the_open_year_as_it_is_not_the_year_start(self) -> None:
    assert self.start("2025-01-01", "2026-09-15", "2026-09-20") == "2026-09-16"

  def test_never_starts_later_than_the_first_own_verifikat(self) -> None:
    assert self.start("2025-01-01", "2026-09-30", "2026-07-01") == "2026-07-01"

  def test_stays_inside_the_first_fiscal_period_and_never_past_today(self) -> None:
    assert self.start("2026-01-01", "2024-06-30", None) == "2026-01-01"
    assert self.start("2026-01-01", TODAY, None) == TODAY

  def test_has_no_start_for_a_company_without_a_fiscal_period(self) -> None:
    assert self.start(None, "2025-12-31", "2026-01-02") is None


class TestClampToBooksStart:
  FLOOR = "2026-08-07"

  def test_moves_a_first_import_that_asks_for_years_back_up_to_the_books_start(self) -> None:
    assert clamp_to_books_start("2024-10-06", "2026-01-01", self.FLOOR) == "2026-01-01"

  def test_never_cuts_the_ordinary_window(self) -> None:
    assert clamp_to_books_start("2024-10-06", "2026-10-16", self.FLOOR) == self.FLOOR
    assert clamp_to_books_start(self.FLOOR, "2026-10-16", self.FLOOR) == self.FLOOR

  def test_leaves_a_window_that_already_starts_after_the_books_start_and_a_company_without_a_start_alone(self) -> None:
    assert clamp_to_books_start("2026-09-24", "2026-01-01", self.FLOOR) == "2026-09-24"
    assert clamp_to_books_start("2024-10-06", None, self.FLOOR) == "2024-10-06"


async def add_period(session: AsyncSession, company: UUID, user: User, year: int) -> None:
  await session.execute(
    text("INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end) VALUES (:u, :c, :n, :s, :e)"),
    {"u": user.id, "c": company, "n": str(year), "s": date(year, 1, 1), "e": date(year, 12, 31)},
  )


async def add_entry(session: AsyncSession, company: UUID, user: User, entry_date: date, source_type: str, *, created: str = "2026-05-04T09:00:00Z") -> None:
  async with replica(session):
    await session.execute(
      text("""
        INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series,
                                     entry_date, description, source_type, status, created_at)
        VALUES (:id, :u, :c, :id, (SELECT count(*) + 1 FROM journal_entries), 'A', :d, 'Verifikat', :s, 'posted', :at)
      """),
      {"id": uuid4(), "u": user.id, "c": company, "d": entry_date, "s": source_type, "at": datetime.fromisoformat(created)},
    )


@pytest.mark.asyncio
class TestResolveBooksStart:
  async def test_reads_the_first_period_the_last_imported_verifikat_not_dated_ahead_of_its_import_and_the_first_own_verifikat(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await add_period(session, company, user, 2024)
    # An accrual imported in March but dated at year end is passed over, and one dated after today is not read.
    for day in (date(2026, 12, 31), date(2026, 10, 31), date(2026, 2, 27)):
      await add_entry(session, company, user, day, "import", created="2026-03-02T09:00:00Z")
    # An opening balance is no bookkeeping of one's own.
    await add_entry(session, company, user, date(2026, 1, 1), "opening_balance")
    await add_entry(session, company, user, date(2026, 5, 4), "manual")
    assert await resolve_books_start(session, company, now=NOW, log=Log()) == "2026-02-28"

  async def test_answers_the_first_fiscal_period_when_nothing_is_imported_and_nothing_is_booked_yet(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await add_period(session, company, user, 2026)
    assert await resolve_books_start(session, company, now=NOW, log=Log()) == "2026-01-01"

  @pytest.mark.parametrize(("table", "read"), [("fiscal_periods", "fiscal_periods"), ("journal_entries", "imported_vouchers")])
  async def test_answers_none_without_a_fiscal_period_and_on_a_failed_read_logging_the_failure(
    self, session: AsyncSession, company: UUID, user: User, table: str, read: str
  ) -> None:
    log = Log()
    assert await resolve_books_start(session, company, now=NOW, log=log) is None
    assert log.warnings == []
    await add_period(session, company, user, 2026)
    await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_away"))
    assert await resolve_books_start(session, company, now=NOW, log=log) is None
    [(message, meta)] = log.warnings
    assert message == "books start not read: the first import is not clamped"
    assert (meta["companyId"], meta["read"]) == (str(company), read)
    assert "does not exist" in meta["message"]


class TestIsNordeaCardHold:
  """crm#2076."""

  @pytest.mark.parametrize(
    ("bank", "description"),
    [
      ("Nordea", "Reservation Kortköp FACEBK *7K4XZ2PQ9M"),
      (" nordea corporate ", "  Reservation Kortköp SKOAFFAREN"),
      ("Nordea First Card", "Reservation Kortköp TIDNINGSBUTIKEN"),
    ],
  )
  def test_is_a_nordea_row_whose_text_starts_with_reservation(self, bank: str, description: str) -> None:
    assert is_nordea_card_hold(bank, description) is True

  @pytest.mark.parametrize(
    ("bank", "description"),
    [
      ("Nordea", "Kortköp 260824 Hotel Reservation"),
      ("Nordea", "Invoice no: 12 Reservation no: 1000001"),
      ("Nordea", "Reservationsavgift"),
      ("Handelsbanken", "Reservation Kortköp FACEBK *7K4XZ2PQ9M"),
      ("Nordeax Bank", "Reservation Kortköp FACEBK *7K4XZ2PQ9M"),
      (None, "Reservation Kortköp FACEBK *7K4XZ2PQ9M"),
    ],
  )
  def test_is_never_a_settled_purchase_that_carries_the_word_nor_another_bank_nor_an_unknown_one(self, bank: str | None, description: str) -> None:
    assert is_nordea_card_hold(bank, description) is False


class Sweep:
  def __init__(self, session: AsyncSession, company: UUID, connection_id: UUID) -> None:
    self.session, self.company, self.connection_id = session, str(company), str(connection_id)
    self.answer: int | Exception = 0
    self.asked: list[dict[str, Any]] = []
    self.logged: list[dict[str, Any]] = []

  async def run(self, _session: Any, company_id: str, user_id: str, **options: Any) -> UnattendedSweepResult:
    self.asked.append({"company_id": company_id, "user_id": user_id, **options})
    if isinstance(self.answer, Exception):
      raise self.answer
    return UnattendedSweepResult(applied=self.answer)

  async def after_sync(self, *, returned_min: str | None = None) -> int:
    return await sweep_after_overlapping_sync(
      self.session,
      company_id=self.company,
      user_id="user-1",
      connection_id=self.connection_id,
      ledger_accounts=["1930", "1930", None, "1931"],
      from_date="2025-10-01",
      to_date="2026-10-17",
      returned_min=returned_min,
      log=Log(),
    )

  async def stamped(self) -> dict[str, Any] | None:
    return (await self.session.execute(text("SELECT last_sie_sweep FROM bank_connections WHERE id = :id"), {"id": self.connection_id})).scalar_one()


@pytest.fixture
def patched_sweep(session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> Sweep:
  sweep = Sweep(session, company, uuid4())
  monkeypatch.setattr(reconciliation, "run_unattended_reconciliation_sweep", sweep.run)
  monkeypatch.setattr(post_sync_sweep, "error_log", create_test_logger("bank-sync/post-sync-sweep", sweep.logged))
  return sweep


@pytest.mark.asyncio
class TestSweepAfterOverlappingSync:
  async def connected(self, session: AsyncSession, user: User, sweep: Sweep) -> Sweep:
    await session.execute(
      text("INSERT INTO bank_connections (id, company_id, user_id, bank_name, status) VALUES (:id, :c, :u, 'Swedbank', 'active')"),
      {"id": sweep.connection_id, "c": sweep.company, "u": user.id},
    )
    return sweep

  async def test_sweeps_the_fetched_ledger_accounts_once_each_and_stamps_the_summary_on_the_connection(
    self, session: AsyncSession, user: User, patched_sweep: Sweep
  ) -> None:
    sweep = await self.connected(session, user, patched_sweep)
    sweep.answer = 155
    assert await sweep.after_sync() == 155
    assert sweep.asked == [
      {"company_id": sweep.company, "user_id": "user-1", "date_from": "2025-10-01", "date_to": "2026-10-17", "ledger_accounts": ["1930", "1931"]}
    ]
    stamped = await sweep.stamped()
    assert stamped is not None
    assert (stamped["auto_linked"], stamped["date_from"], stamped["date_to"]) == (155, "2025-10-01", "2026-10-17")

  async def test_starts_from_the_oldest_date_the_bank_returned_when_it_over_returned_history(
    self, session: AsyncSession, user: User, patched_sweep: Sweep
  ) -> None:
    sweep = await self.connected(session, user, patched_sweep)
    await sweep.after_sync(returned_min="2024-09-23")
    assert sweep.asked[0]["date_from"] == "2024-09-23"

  async def test_leaves_the_rows_for_review_and_counts_0_when_the_sweep_fails(self, session: AsyncSession, user: User, patched_sweep: Sweep) -> None:
    sweep = await self.connected(session, user, patched_sweep)
    sweep.answer = RuntimeError("boom")
    assert await sweep.after_sync() == 0
    # Never swept again, and the rows sit unhandled next to their verifikat: an error, not a warning.
    [record] = sweep.logged
    assert (record["level"], record["msg"], record["message"]) == ("error", "Post-sync reconciliation sweep failed", "boom")
    assert (record["connectionId"], record["companyId"]) == (sweep.connection_id, sweep.company)

  async def test_reports_a_summary_that_could_not_be_stamped_on_the_connection(self, session: AsyncSession, user: User, patched_sweep: Sweep) -> None:
    sweep = await self.connected(session, user, patched_sweep)
    sweep.answer = 3
    async with refuse(session, "bank_connections", "UPDATE", "denied", "42501"):
      assert await sweep.after_sync() == 3
    [record] = sweep.logged
    assert (record["msg"], record["connectionId"], record["code"]) == ("Post-sync reconciliation summary not stamped", sweep.connection_id, "42501")


class TestUnendedBatch:
  DAY = 24 * 60 * 60 * 1000

  def test_takes_every_held_row_when_they_fit_in_one_run(self) -> None:
    assert unended_batch(["a", "b", "c"], 0, 5) == ["a", "b", "c"]

  def test_takes_at_most_one_run_of_rows_from_a_window_that_moves_every_day_so_every_row_gets_its_turn(self) -> None:
    held = ["a", "b", "c", "d", "e"]
    assert unended_batch(held, 0, 2) == ["a", "b"]
    assert unended_batch(held, self.DAY, 2) == ["c", "d"]
    assert unended_batch(held, 2 * self.DAY, 2) == ["e", "a"]
    # The same day answers the same window, whatever the hour.
    assert unended_batch(held, self.DAY + 5 * 60 * 60 * 1000, 2) == ["c", "d"]
    assert sorted({name for day in range(3) for name in unended_batch(held, day * self.DAY, 2)}) == held
