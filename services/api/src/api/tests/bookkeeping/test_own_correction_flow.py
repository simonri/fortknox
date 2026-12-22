"""Port of src/lib/core/bookkeeping/__tests__/own-correction-flow.test.ts (25 cases): a rättelse of a verifikat a
register names goes through the register's own flow while that flow can act; moved out of a locked year, and in every
state the flow itself refuses, the generic rättelse stays allowed.

The registers are real rows (the ids the TS wrote by hand are the rows' own); a failed read is the session refusing the
statement. The two cases that read the RPCs' SQL ask the ported functions instead, and wait for bookkeeping.delta.29.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine
from api.bookkeeping.own_correction_flow import SALARY_RUN_OWN_FLOW_HINT, assert_no_own_correction_flow, salary_run_own_flow_refusal
from api.bookkeeping.service import (
  BookkeepingDatabaseError,
  DepreciationCorrectionOwnFlowError,
  OpeningBalanceCorrectionOwnFlowError,
  SalaryRunCorrectionOwnFlowError,
)
from api.bookkeeping.storno_target import StornoTarget
from api.common.error_messages import get_error_message
from api.common.errors import classify_error
from api.common.structured_errors import get_error_entry
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_posted_journal_entry, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

OPEN = StornoTarget("2026-03-25", str(UUID(int=1)), moved=False)
MOVED = StornoTarget("2026-11-24", str(UUID(int=1)), moved=True)


@contextmanager
def reads(session: AsyncSession, *, refuse: str | None = None) -> Iterator[list[str]]:
  """The tables read, in order; a read of `refuse` fails."""
  seen: list[str] = []
  real = session.execute

  async def execute(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
    sql = str(statement)
    if sql.startswith("SELECT"):
      table = sql.split("FROM ", 1)[1].split()[0]
      seen.append(table)
      if table == refuse:
        raise DBAPIError(sql, {}, Exception("boom"))
    return await real(statement, params, *args, **kwargs)

  session.execute = execute  # type: ignore[method-assign]
  try:
    yield seen
  finally:
    del session.execute


async def bare(session: AsyncSession, sql: str, params: dict[str, Any]) -> None:
  """A row written past the triggers: the check only reads it."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text(sql), params)
  await session.execute(text("SET LOCAL session_replication_role = origin"))


async def lock_through(session: AsyncSession, s: Seeded, day: str) -> None:
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, CAST(CAST(:d AS text) AS date))"),
    {"c": s.company_id, "u": s.user_id, "d": day},
  )


@pytest.mark.asyncio
@pytest.mark.parametrize("source_type", ["manual", "bank_transaction", "invoice_cash_payment", "correction", None])
async def test_a_verifikat_no_register_names_passes_with_no_read(session: AsyncSession, source_type: str | None) -> None:
  with reads(session) as tables:
    await assert_no_own_correction_flow(session, uuid4(), {"id": str(uuid4()), "entry_date": "2026-03-10", "source_type": source_type}, OPEN)
  assert tables == []


@pytest.mark.asyncio
class TestTheYearsOpeningBalance:
  async def _ib(self, session: AsyncSession, *, linked: bool = True, is_set: bool = True) -> tuple[Seeded, dict[str, Any]]:
    s = await seed_company(session)
    ib = await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 1, 1), source_type="opening_balance")
    await bare(
      session,
      "UPDATE fiscal_periods SET opening_balance_entry_id = :e, opening_balances_set = :s WHERE id = :p",
      {"e": ib if linked else None, "s": is_set, "p": s.fiscal_period_id},
    )
    return s, {"id": str(ib), "entry_date": "2026-01-01", "source_type": "opening_balance", "source_id": None}

  async def _bokslut(self, session: AsyncSession, s: Seeded, status: str) -> None:
    close = await insert_draft_journal_entry(session, s, source_type="year_end")
    await bare(session, "UPDATE journal_entries SET status = :s WHERE id = :id", {"s": status, "id": close})

  async def test_is_refused_in_an_open_year_naming_the_year(self, session: AsyncSession) -> None:
    s, ib = await self._ib(session)
    with pytest.raises(OpeningBalanceCorrectionOwnFlowError) as refused:
      await assert_no_own_correction_flow(session, s.company_id, ib, OPEN)
    error: Any = refused.value
    assert (error.code, error.fiscalPeriodId) == ("OPENING_BALANCE_CORRECTION_OWN_FLOW", str(s.fiscal_period_id))

  async def test_is_allowed_when_the_correction_would_be_moved(self, session: AsyncSession) -> None:
    s, ib = await self._ib(session)
    with reads(session) as tables:
      await assert_no_own_correction_flow(session, s.company_id, ib, MOVED)
    assert tables == []

  async def test_is_allowed_once_a_bokslut_is_posted_in_the_year(self, session: AsyncSession) -> None:
    s, ib = await self._ib(session)
    await self._bokslut(session, s, "posted")
    await assert_no_own_correction_flow(session, s.company_id, ib, OPEN)

  async def test_is_refused_when_the_years_only_year_end_verifikat_is_reversed(self, session: AsyncSession) -> None:
    s, ib = await self._ib(session)
    await self._bokslut(session, s, "reversed")
    with pytest.raises(OpeningBalanceCorrectionOwnFlowError):
      await assert_no_own_correction_flow(session, s.company_id, ib, OPEN)

  async def test_is_allowed_when_no_year_names_it(self, session: AsyncSession) -> None:
    s, unlinked = await self._ib(session, linked=False)
    await assert_no_own_correction_flow(session, s.company_id, unlinked, OPEN)
    t, not_set = await self._ib(session, is_set=False)
    await assert_no_own_correction_flow(session, t.company_id, not_set, OPEN)

  async def test_is_allowed_when_the_years_first_day_is_behind_the_company_lock_date_though_the_verifikats_own_day_is_not(self, session: AsyncSession) -> None:
    s, ib = await self._ib(session)
    await lock_through(session, s, "2026-01-01")
    await assert_no_own_correction_flow(session, s.company_id, {**ib, "entry_date": "2026-01-02"}, OPEN)

  async def test_reads_company_scoped_by_the_pointer(self, session: AsyncSession) -> None:
    _, ib = await self._ib(session)
    other = await seed_company(session)
    await assert_no_own_correction_flow(session, other.company_id, ib, OPEN)

  @pytest.mark.parametrize("table", ["fiscal_periods", "journal_entries"])
  async def test_raises_on_a_failed_read_unknown_is_never_let_through(self, session: AsyncSession, table: str) -> None:
    s, ib = await self._ib(session)
    with reads(session, refuse=table), pytest.raises(BookkeepingDatabaseError):
      await assert_no_own_correction_flow(session, s.company_id, ib, OPEN)

  async def test_raises_when_the_lock_of_the_years_first_day_cannot_be_read(self, session: AsyncSession) -> None:
    """Extra: a first day whose lock is unknown."""
    s, ib = await self._ib(session)
    with reads(session, refuse="company_settings"), pytest.raises(BookkeepingDatabaseError):
      await assert_no_own_correction_flow(session, s.company_id, {**ib, "entry_date": "2026-01-02"}, OPEN)


class Run:
  """A booked salary run with its löne- and avgiftsverifikat; `voucher` is one of them as correct_entry reads it."""

  def __init__(self, seeded: Seeded, run_id: UUID, salary: UUID, avgifter: UUID) -> None:
    self.seeded, self.id, self.salary, self.avgifter = seeded, str(run_id), str(salary), str(avgifter)

  def voucher(self, entry_id: str | None = None, *, source_id: str | None = "own") -> dict[str, Any]:
    return {
      "id": entry_id or self.salary,
      "entry_date": "2026-03-25",
      "source_type": "salary_payment",
      "source_id": self.id if source_id == "own" else source_id,
    }


async def salary_run(session: AsyncSession, *, status: str = "booked", avgifter_date: date = date(2026, 3, 25)) -> Run:
  s, run_id = await seed_company(session), uuid4()
  salary = await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 3, 25), source_type="salary_payment", source_id=run_id)
  avgifter = await insert_posted_journal_entry(session, s, voucher_number=2, entry_date=avgifter_date, source_type="salary_payment", source_id=run_id)
  await bare(
    session,
    "INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date, status, salary_entry_id, avgifter_entry_id)"
    + " VALUES (:id, :c, :u, 2026, 3, DATE '2026-03-25', :st, :s, :a)",
    {"id": run_id, "c": s.company_id, "u": s.user_id, "st": status, "s": salary, "a": avgifter},
  )
  return Run(s, run_id, salary, avgifter)


@pytest.mark.asyncio
class TestABookedSalaryRunsVerifikat:
  @pytest.mark.parametrize("which", ["salary", "avgifter"])
  async def test_is_refused_in_an_open_year_naming_the_run(self, session: AsyncSession, which: str) -> None:
    run = await salary_run(session)
    with reads(session) as tables, pytest.raises(SalaryRunCorrectionOwnFlowError) as refused:
      await assert_no_own_correction_flow(session, run.seeded.company_id, run.voucher(getattr(run, which)), OPEN)
    error: Any = refused.value
    assert (error.code, error.salaryRunId) == ("SALARY_RUN_CORRECTION_OWN_FLOW", run.id)
    # Every verifikat of the run is on the payment date, which is open: no lock read.
    assert tables == ["salary_runs", "journal_entries"]

  async def test_is_allowed_when_the_correction_is_moved_out_of_a_locked_year(self, session: AsyncSession) -> None:
    run = await salary_run(session)
    with reads(session) as tables:
      await assert_no_own_correction_flow(session, run.seeded.company_id, run.voucher(), MOVED)
    assert tables == []

  @pytest.mark.parametrize("status", ["paid", "approved", "corrected"])
  async def test_is_allowed_for_a_run_korrigera_lonekorning_does_not_correct(self, session: AsyncSession, status: str) -> None:
    run = await salary_run(session, status=status)
    await assert_no_own_correction_flow(session, run.seeded.company_id, run.voucher(), OPEN)

  async def test_is_allowed_for_a_verifikat_the_run_does_not_name_or_one_that_names_no_run(self, session: AsyncSession) -> None:
    run = await salary_run(session)
    company = run.seeded.company_id
    await assert_no_own_correction_flow(session, company, run.voucher(str(uuid4())), OPEN)
    await assert_no_own_correction_flow(session, company, run.voucher(source_id=str(uuid4())), OPEN)
    await assert_no_own_correction_flow(session, company, run.voucher(source_id=None), OPEN)

  async def test_is_allowed_when_another_verifikat_of_the_run_is_behind_a_lock(self, session: AsyncSession) -> None:
    run = await salary_run(session, avgifter_date=date(2026, 2, 28))
    await lock_through(session, run.seeded, "2026-02-28")
    await assert_no_own_correction_flow(session, run.seeded.company_id, run.voucher(), OPEN)

  async def test_is_refused_when_the_runs_other_verifikat_lie_on_another_open_day(self, session: AsyncSession) -> None:
    run = await salary_run(session, avgifter_date=date(2026, 3, 31))
    await lock_through(session, run.seeded, "2026-02-28")
    with pytest.raises(SalaryRunCorrectionOwnFlowError):
      await assert_no_own_correction_flow(session, run.seeded.company_id, run.voucher(), OPEN)

  async def test_reads_company_scoped_by_the_run_id_the_verifikat_names(self, session: AsyncSession) -> None:
    run = await salary_run(session)
    other = await seed_company(session)
    await assert_no_own_correction_flow(session, other.company_id, run.voucher(), OPEN)

  @pytest.mark.parametrize("table", ["salary_runs", "journal_entries", "company_settings"])
  async def test_raises_on_a_failed_read_unknown_is_never_let_through(self, session: AsyncSession, table: str) -> None:
    run = await salary_run(session, avgifter_date=date(2026, 3, 31))
    with reads(session, refuse=table), pytest.raises(BookkeepingDatabaseError):
      await assert_no_own_correction_flow(session, run.seeded.company_id, run.voucher(), OPEN)


class TestTheInlineRattelseRefusal:
  """correct_entry_lines_inline's and correct_entry_metadata's refusal of a booked salary run's verifikat."""

  def test_is_the_error_correct_entry_raises_for_it_naming_the_run_the_detail_carries(self) -> None:
    refusal: Any = salary_run_own_flow_refusal(SALARY_RUN_OWN_FLOW_HINT, "run-1")
    assert isinstance(refusal, SalaryRunCorrectionOwnFlowError)
    assert (refusal.code, refusal.salaryRunId) == ("SALARY_RUN_CORRECTION_OWN_FLOW", "run-1")
    classified = classify_error(refusal)
    assert (classified.code, classified.details) == ("SALARY_RUN_CORRECTION_OWN_FLOW", {"salaryRunId": "run-1"})

  @pytest.mark.parametrize(
    ("hint", "details"),
    [("salary_run_in_bank_payment", "run-1"), (None, "run-1"), (SALARY_RUN_OWN_FLOW_HINT, ""), (None, None)],
    ids=["another hint", "no hint", "no run id", "a null hint and detail"],
  )
  def test_is_none_for_any_other_error(self, hint: str | None, details: str | None) -> None:
    assert salary_run_own_flow_refusal(hint, details) is None

  @pytest.mark.asyncio
  @pytest.mark.needs_stub("correct_entry_lines_inline's booked salary run branch (migration 20261128150000, bookkeeping.delta.29)")
  async def test_is_raised_by_correct_entry_lines_inline_with_this_hint_and_the_registrys_swedish_sentence(self, session: AsyncSession) -> None:
    run = await salary_run(session)
    line = (await session.execute(text("SELECT id::text FROM journal_entry_lines WHERE journal_entry_id = :e LIMIT 1"), {"e": UUID(run.salary)})).scalar_one()
    with pytest.raises(Exception) as refused:
      await engine.correct_entry_lines_inline(session, run.seeded.company_id, run.salary, [line], [], run.seeded.user_id)
    self._is_the_refusal(refused.value, run)

  @pytest.mark.asyncio
  @pytest.mark.needs_stub("correct_entry_metadata's booked salary run branch (migration 20261128170000, bookkeeping.delta.29)")
  async def test_is_raised_by_correct_entry_metadata_for_a_date_change_only_with_this_hint_and_the_same_sentence(self, session: AsyncSession) -> None:
    run = await salary_run(session)
    args = (session, run.seeded.company_id, run.salary)
    await engine.correct_entry_metadata(*args, "Ny text", None, run.seeded.user_id)
    with pytest.raises(Exception) as refused:
      await engine.correct_entry_metadata(*args, None, "2026-03-24", run.seeded.user_id)
    self._is_the_refusal(refused.value, run)

  @staticmethod
  def _is_the_refusal(error: Any, run: Run) -> None:
    entry = get_error_entry("SALARY_RUN_CORRECTION_OWN_FLOW")
    assert entry is not None
    assert (error.hint, error.details, error.message) == (SALARY_RUN_OWN_FLOW_HINT, run.id, entry.message_sv)


@pytest.mark.asyncio
class TestAPlanenligAvskrivningInTheAssetRegister:
  async def _depreciation(self, session: AsyncSession) -> tuple[Seeded, str, dict[str, Any]]:
    s, asset = await seed_company(session), uuid4()
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, entry_date=date(2026, 12, 31), source_type="year_end")
    await session.execute(
      text("""
        INSERT INTO assets (id, user_id, company_id, name, category, acquisition_date, acquisition_cost, useful_life_months, bas_asset_account,
                            bas_accumulated_account, bas_expense_account)
        VALUES (:id, :u, :c, 'Dator', 'computer', DATE '2026-01-01', 12000, 36, '1220', '1229', '7832')
      """),
      {"id": asset, "u": s.user_id, "c": s.company_id},
    )
    await session.execute(
      text("""
        INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at)
        VALUES (:u, :c, :a, :fp, 4000, :e, now())
      """),
      {"u": s.user_id, "c": s.company_id, "a": asset, "fp": s.fiscal_period_id, "e": entry},
    )
    return s, str(asset), {"id": str(entry), "entry_date": "2026-12-31", "source_type": "year_end", "source_id": None}

  async def test_is_refused_in_an_open_year_naming_the_asset(self, session: AsyncSession) -> None:
    s, asset, depreciation = await self._depreciation(session)
    with pytest.raises(DepreciationCorrectionOwnFlowError) as refused:
      await assert_no_own_correction_flow(session, s.company_id, depreciation, OPEN)
    error: Any = refused.value
    assert (error.code, error.assetId) == ("DEPRECIATION_CORRECTION_OWN_FLOW", asset)

  async def test_is_allowed_when_the_correction_would_be_moved(self, session: AsyncSession) -> None:
    s, _, depreciation = await self._depreciation(session)
    with reads(session) as tables:
      await assert_no_own_correction_flow(session, s.company_id, depreciation, MOVED)
    assert tables == []

  async def test_is_allowed_for_a_year_end_verifikat_the_register_does_not_name(self, session: AsyncSession) -> None:
    s, _, depreciation = await self._depreciation(session)
    await assert_no_own_correction_flow(session, s.company_id, {**depreciation, "id": str(uuid4())}, OPEN)

  async def test_raises_on_a_failed_read_unknown_is_never_let_through(self, session: AsyncSession) -> None:
    s, _, depreciation = await self._depreciation(session)
    with reads(session, refuse="depreciation_schedules"), pytest.raises(BookkeepingDatabaseError):
      await assert_no_own_correction_flow(session, s.company_id, depreciation, OPEN)


@pytest.mark.parametrize(
  ("error", "details", "sv", "en"),
  [
    (OpeningBalanceCorrectionOwnFlowError("fp-2026"), {"fiscalPeriodId": "fp-2026"}, ["Korrigera ingående balanser"], ["Correct opening balances"]),
    (SalaryRunCorrectionOwnFlowError("run-1"), {"salaryRunId": "run-1"}, ["Korrigera lönekörning"], ["Correct payroll run"]),
    (DepreciationCorrectionOwnFlowError("asset-1"), {"assetId": "asset-1"}, ["Återför det", "Bokslut"], ["Reverse it", "Year-end"]),
  ],
  ids=["opening balance", "salary run", "depreciation"],
)
def test_every_door_answers_its_own_code_details_a_409_and_the_step_that_works(error: Any, details: dict[str, str], sv: list[str], en: list[str]) -> None:
  classified = classify_error(error)
  assert (classified.code, classified.details) == (error.code, details)
  entry = get_error_entry(error.code)
  assert entry is not None
  assert entry.http_status == 409
  assert all(part in get_error_message(error) for part in sv)
  assert all(part in get_error_message(error, locale="en") for part in en)
