"""Port of src/lib/dimensions/__tests__/retag-lock.test.ts (15 cases) against api.dimensions.retag_lock: the lock
check a retag asks before the write, read from the same period verdict every other door reads (period_lock_verdict).
The preview and the commit both call retag_block_of, so what this pins is what both answer.

- retag_block_of reads period_lock_verdict, bookkeeping's PortStub (api.bookkeeping.period_status): its seven cases
  are needs_stub until bookkeeping ports period-status.ts.
- fetch_retag_lock_facts runs on real rows: the TS's queued answers are the company's settings and fiscal periods.
  Its read failures are driver errors raised by the session.
- Of "what a door says about the lines left untagged", the sentence and warning cases are in test_retag_service.py
  (ledger.delta.02); the two grouping cases are here.
"""

from collections.abc import Callable
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.period_status import period_lock_verdict
from api.dimensions.retag_lock import RetagLockFacts, fetch_retag_lock_facts, retag_block_of
from api.dimensions.retag_service import group_retag_failures
from api.models.user import User
from api.tests.ledger.conftest import insert_period
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

NEEDS_VERDICT = pytest.mark.needs_stub("api.bookkeeping.period_status.period_lock_verdict")

OPEN: dict[str, Any] = {"id": "period-open", "is_closed": False, "locked_at": None}
LOCKED: dict[str, Any] = {"id": "period-locked", "is_closed": False, "locked_at": "2026-02-01T00:00:00Z"}
CLOSED: dict[str, Any] = {"id": "period-closed", "is_closed": True, "locked_at": "2026-02-01T00:00:00Z"}


def facts(lock_through: str | None = None) -> RetagLockFacts:
  return RetagLockFacts(lock_through=lock_through, periods={p["id"]: p for p in (OPEN, LOCKED, CLOSED)})  # type: ignore[misc]


@NEEDS_VERDICT
class TestRetagBlockOf:
  def test_lets_a_line_in_an_open_period_after_the_lock_date_through(self) -> None:
    assert retag_block_of(facts("2026-01-31"), {"entry_date": "2026-02-01", "fiscal_period_id": "period-open"}) is None
    assert retag_block_of(facts(), {"entry_date": "2026-02-01", "fiscal_period_id": "period-open"}) is None

  def test_refuses_a_line_in_a_closed_period_with_the_sentence_the_rpc_raises(self) -> None:
    assert retag_block_of(facts(), {"entry_date": "2025-12-20", "fiscal_period_id": "period-closed"}) == {
      "reason": "period_closed",
      "message": "Perioden är stängd: använd rättelseverifikat (storno) för att ändra dimensioner.",
    }

  def test_refuses_a_line_in_a_locked_period(self) -> None:
    assert retag_block_of(facts(), {"entry_date": "2026-01-10", "fiscal_period_id": "period-locked"}) == {
      "reason": "period_locked",
      "message": "Perioden är låst: använd rättelseverifikat (storno) för att ändra dimensioner.",
    }

  def test_refuses_a_line_on_or_before_the_company_lock_date_the_day_itself_included(self) -> None:
    lock = facts("2026-01-31")
    assert retag_block_of(lock, {"entry_date": "2026-01-31", "fiscal_period_id": "period-open"}) == {
      "reason": "company_lock_date",
      "message": "Bokföringen är låst t.o.m. 2026-01-31: använd rättelseverifikat (storno).",
    }
    assert (retag_block_of(lock, {"entry_date": "2026-01-30", "fiscal_period_id": "period-open"}) or {}).get("reason") == "company_lock_date"

  def test_gives_the_period_s_own_state_before_the_lock_date(self) -> None:
    # A closed period stays closed wherever the date moves.
    lock = facts("2026-12-31")
    assert (retag_block_of(lock, {"entry_date": "2025-12-20", "fiscal_period_id": "period-closed"}) or {}).get("reason") == "period_closed"
    assert (retag_block_of(lock, {"entry_date": "2026-01-10", "fiscal_period_id": "period-locked"}) or {}).get("reason") == "period_locked"

  def test_judges_a_verifikat_whose_period_is_unknown_on_the_lock_date_alone_as_the_rpc_does(self) -> None:
    assert retag_block_of(facts(), {"entry_date": "2026-03-01", "fiscal_period_id": "period-gone"}) is None
    assert retag_block_of(facts(), {"entry_date": "2026-03-01", "fiscal_period_id": None}) is None
    assert (retag_block_of(facts("2026-03-31"), {"entry_date": "2026-03-01", "fiscal_period_id": None}) or {}).get("reason") == "company_lock_date"

  def test_agrees_with_the_period_verdict_the_other_doors_read_for_every_state(self) -> None:
    for period in (OPEN, LOCKED, CLOSED):
      for lock_through in (None, "2026-01-31"):
        for day in ("2026-01-15", "2026-03-01"):
          verdict = period_lock_verdict(day, lock_through, period).status.status  # type: ignore[arg-type]
          block = retag_block_of(facts(lock_through), {"entry_date": day, "fiscal_period_id": period["id"]})
          assert (block is None) == (verdict == "open"), f"{period['id']} {lock_through} {day}"


class ExecuteSpy:
  """Counts the session's reads, and fails the n-th (1-based) with a driver error when asked."""

  def __init__(self, session: AsyncSession, fail_on: int | None = None, message: str = "") -> None:
    self.real: Callable[..., Any] = session.execute
    self.calls = 0
    self.fail_on = fail_on
    self.message = message

  async def __call__(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
    self.calls += 1
    if self.calls == self.fail_on:
      raise DBAPIError(str(statement), {}, Exception(self.message))
    return await self.real(statement, *args, **kwargs)


async def lock_through(session: AsyncSession, company: UUID, day: date | None) -> None:
  await session.execute(
    text(
      """
      INSERT INTO company_settings (company_id, bookkeeping_locked_through) VALUES (:c, :d)
      ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """
    ),
    {"c": company, "d": day},
  )


@pytest.mark.asyncio
class TestFetchRetagLockFacts:
  async def test_reads_the_company_lock_date_and_the_named_periods_once_each(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await lock_through(session, company, date(2026, 1, 31))
    open_id = await insert_period(session, company, user.id, start=date(2026, 1, 1), end=date(2026, 12, 31))
    closed_id = await insert_period(session, company, user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, locked_at = now() WHERE id = :id"), {"id": closed_id})
    # Company-scoped: another company's period named by id is not read.
    other = await make_company(session, user)
    foreign_id = await insert_period(session, other, user.id)

    spy = ExecuteSpy(session)
    monkeypatch.setattr(session, "execute", spy)
    read = await fetch_retag_lock_facts(session, company, [open_id, closed_id, open_id, None, foreign_id])

    assert read.lock_through == "2026-01-31"
    assert set(read.periods) == {str(open_id), str(closed_id)}
    assert read.periods[str(closed_id)]["is_closed"] is True
    assert read.periods[str(open_id)]["is_closed"] is False
    assert read.periods[str(open_id)]["locked_at"] is None
    # One settings read and one period read: each period asked for once.
    assert spy.calls == 2

  async def test_reads_no_period_when_no_verifikat_names_one(self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    spy = ExecuteSpy(session)
    monkeypatch.setattr(session, "execute", spy)

    read = await fetch_retag_lock_facts(session, company, [None])

    assert read == RetagLockFacts(lock_through=None, periods={})
    assert spy.calls == 1

  async def test_raises_when_the_lock_date_cannot_be_read(self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    # An unread lock is never open.
    monkeypatch.setattr(session, "execute", ExecuteSpy(session, fail_on=1, message="connection reset"))
    with pytest.raises(DBAPIError, match="connection reset"):
      await fetch_retag_lock_facts(session, company, [str(uuid4())])

  async def test_raises_when_the_periods_cannot_be_read(self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session, "execute", ExecuteSpy(session, fail_on=2, message="canceling statement due to statement timeout"))
    with pytest.raises(DBAPIError, match="statement timeout"):
      await fetch_retag_lock_facts(session, company, [str(uuid4())])


class TestWhatADoorSaysAboutTheLinesLeftUntagged:
  closed = "Perioden är stängd: använd rättelseverifikat (storno) för att ändra dimensioner."

  def test_counts_the_failures_per_reason_with_the_first_and_last_date_where_known(self) -> None:
    failed: list[Any] = [
      {"line_id": "l1", "error": self.closed, "reason": "period_closed", "entry_date": "2025-12-20"},
      {"line_id": "l2", "error": self.closed, "reason": "period_closed", "entry_date": "2025-11-03"},
      {"line_id": "l3", "error": "Verifikationsraden hittades inte.", "reason": "line_not_found"},
    ]
    assert group_retag_failures(failed) == [
      {"reason": "period_closed", "lines": 2, "message": self.closed, "date_from": "2025-11-03", "date_to": "2025-12-20"},
      {"reason": "line_not_found", "lines": 1, "message": "Verifikationsraden hittades inte."},
    ]

  def test_keeps_two_refusals_of_one_reason_apart_when_their_sentences_differ(self) -> None:
    groups = group_retag_failures(
      [
        {"line_id": "l1", "error": 'Värdet "P9" finns inte som aktivt värde för dimension 6.', "reason": "refused"},
        {"line_id": "l2", "error": "Endast rader på bokförda verifikat kan taggas om.", "reason": "refused"},
      ]
    )
    assert [group["lines"] for group in groups] == [1, 1]
